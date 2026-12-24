import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from tomato.gateway import router
from tomato.gateway.errors import ErrorKind, ProviderError, error_body
from tomato.gateway.middleware import RequestLogMiddleware
from tomato.gateway.providers import build_providers
from tomato.gateway.schemas import ChatRequest
from tomato.shared.config import Settings
from tomato.shared.logs import configure_logging

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        timeout = httpx.Timeout(settings.read_timeout_s, connect=settings.connect_timeout_s)
        limits = httpx.Limits(max_connections=500, max_keepalive_connections=100)
        async with httpx.AsyncClient(timeout=timeout, limits=limits) as client:
            app.state.providers = build_providers(settings, client)
            ready = [name for name, p in app.state.providers.items() if p.configured]
            if ready:
                logger.info("gateway started providers=%s", ",".join(ready))
            else:
                logger.warning("gateway started but no provider has an API key")
            yield
            logger.info("gateway stopping")

    app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)
    app.add_middleware(RequestLogMiddleware)

    @app.exception_handler(ProviderError)
    async def provider_error(_: Request, exc: ProviderError) -> JSONResponse:
        _log_failure(exc)
        return JSONResponse(exc.body(), status_code=exc.client_status)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        problem = exc.errors()[0]
        where = ".".join(str(part) for part in problem["loc"][1:])
        message = f"{where}: {problem['msg']}" if where else problem["msg"]
        logger.warning("invalid request field=%r problem=%s", where, problem["type"])
        return JSONResponse(error_body(message, ErrorKind.BAD_REQUEST), status_code=400)

    @app.post("/v1/chat/completions")
    async def chat_completions(body: ChatRequest, request: Request):
        provider, model = router.choose(body.model, request.app.state.providers)
        payload = body.payload() | {"model": model}
        logger.info(
            "routed requested=%r provider=%s model=%s stream=%s tools=%d",
            body.model, provider.name, model, bool(body.stream), len(payload.get("tools") or []),
        )
        headers = {"x-tomato-provider": provider.name, "x-tomato-model": model}

        if not body.stream:
            return JSONResponse(await provider.complete(payload), headers=headers)

        # Wait for the first chunk before answering. Until then a failure is still a
        # normal HTTP error, and later a chance to fall back to another provider.
        chunks = provider.stream(payload)
        try:
            first = await anext(chunks)
        except StopAsyncIteration:
            raise ProviderError(
                ErrorKind.SERVER_ERROR, provider.name, f"{provider.name} sent an empty stream"
            ) from None
        return StreamingResponse(
            _to_sse(first, chunks),
            media_type="text/event-stream",
            headers=headers | {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


async def _to_sse(first: dict, chunks: AsyncIterator[dict]) -> AsyncIterator[str]:
    outcome, count = "caller disconnected", 1
    try:
        yield _event(first)
        async for chunk in chunks:
            count += 1
            yield _event(chunk)
        outcome = "complete"
        yield "data: [DONE]\n\n"
    except ProviderError as exc:
        # The 200 is already sent, so the error travels inside the stream.
        outcome = "provider failed"
        _log_failure(exc)
        yield _event(exc.body())
    finally:
        logger.info("stream ended outcome=%r chunks=%d", outcome, count)
        await chunks.aclose()  # also stops the provider if the caller hangs up


def _log_failure(exc: ProviderError) -> None:
    # Only the kind: the message can quote the caller's request.
    logger.warning("provider failed provider=%s kind=%s", exc.provider, exc.kind)


def _event(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
