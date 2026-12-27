import logging
import re
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from tomato.gateway import eval_hooks
from tomato.gateway.auth import Authenticator
from tomato.gateway.breaker import CircuitBreaker
from tomato.gateway.cache import SemanticCache
from tomato.gateway.chat import ChatService
from tomato.gateway.embeddings import Embedder
from tomato.gateway.errors import GatewayError, InvalidRequest
from tomato.gateway.executor import Executor
from tomato.gateway.guardrails import TopicPolicy
from tomato.gateway.limits import Limiter
from tomato.gateway.prompts import PromptStore
from tomato.gateway.providers import build_providers
from tomato.gateway.router import failing_providers
from tomato.gateway.schemas import ChatRequest
from tomato.gateway.small_model import SmallModel
from tomato.gateway.traces import TracePublisher
from tomato.shared import db, streams
from tomato.shared.config import Settings
from tomato.shared.logs import RequestLogMiddleware, configure_logging
from tomato.shared.teams import Identity

logger = logging.getLogger(__name__)


async def _identify(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> Identity:
    return await request.app.state.authenticator.identify(authorization)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        timeout = httpx.Timeout(settings.read_timeout_s, connect=settings.connect_timeout_s)
        limits = httpx.Limits(max_connections=500, max_keepalive_connections=100)
        pool = await db.connect(settings.database_url, settings.db_pool_size)
        redis = streams.connect(settings.redis_url)
        traces = TracePublisher(redis)
        async with httpx.AsyncClient(timeout=timeout, limits=limits) as client:
            providers = build_providers(settings, client)
            configured = [name for name, provider in providers.items() if provider.configured]
            breaker = CircuitBreaker(settings.breaker_failures, settings.breaker_open_s)
            executor = Executor(providers, breaker, settings.retry_backoff_s)
            small_model = SmallModel(executor, configured)
            cache = SemanticCache(
                pool, Embedder(settings, client), small_model, settings.cache_timeout_s)
            app.state.settings = settings
            app.state.pool = pool
            app.state.configured = configured
            app.state.authenticator = Authenticator(pool)
            app.state.prompts = PromptStore(pool)
            app.state.chat = ChatService(
                executor, set(configured), Limiter(redis, pool), TopicPolicy(small_model), cache,
                traces, settings.usd_to_inr)
            traces.start()
            if configured:
                logger.info("gateway started providers=%s eval_hooks=%s",
                            ",".join(configured), settings.eval_hooks_enabled)
            else:
                logger.warning("gateway started but no provider has an API key")
            yield
            logger.info("gateway stopping")
            await app.state.chat.drain()
            await traces.stop()
        await redis.aclose()
        await pool.close()

    app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)
    app.add_middleware(RequestLogMiddleware)
    if settings.eval_hooks_enabled:
        app.include_router(eval_hooks.router)

    @app.exception_handler(GatewayError)
    async def gateway_error(_: Request, exc: GatewayError) -> JSONResponse:
        # Only the code: the message can quote the caller's request.
        logger.warning("request failed status=%d code=%s", exc.status, exc.code)
        return JSONResponse(exc.body(), status_code=exc.status, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        problem = exc.errors()[0]
        where = ".".join(str(part) for part in problem["loc"][1:])
        logger.warning("invalid request field=%r problem=%s", where, problem["type"])
        error = InvalidRequest(f"{where}: {problem['msg']}" if where else problem["msg"])
        return JSONResponse(error.body(), status_code=error.status)

    @app.api_route("/healthz", methods=["GET", "HEAD"])
    async def healthy() -> dict:
        """For the host and uptime monitors. It leaves Postgres and Redis alone on purpose: if
        one is down, restarting this server would not help."""
        return {"status": "ok"}

    @app.post("/v1/chat/completions")
    async def chat_completions(
        body: ChatRequest,
        request: Request,
        who: Annotated[Identity, Depends(_identify)],
        x_tomato_chaos: Annotated[str | None, Header()] = None,
        cache_control: Annotated[str | None, Header()] = None,
        x_tomato_fallback: Annotated[str | None, Header()] = None,
        x_tomato_run_id: Annotated[str | None, Header()] = None,
    ):
        fresh = bool(re.search(r"\bno-(cache|store)\b", cache_control or "", re.IGNORECASE))
        prompt = None
        if body.prompt:
            prompt = await request.app.state.prompts.fill(who.team_id, body.prompt)
        if not re.fullmatch(r"[\w-]{1,64}", x_tomato_run_id or ""):
            x_tomato_run_id = None
        return await request.app.state.chat.handle(
            body, who, failing_providers(x_tomato_chaos), fresh, prompt=prompt,
            fallback=(x_tomato_fallback or "").strip().lower() != "off", run_id=x_tomato_run_id)

    return app
