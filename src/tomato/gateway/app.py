import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from tomato.gateway import router
from tomato.gateway.errors import ErrorKind, ProviderError, error_body
from tomato.gateway.providers import build_providers
from tomato.gateway.schemas import ChatRequest
from tomato.shared.config import Settings


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        timeout = httpx.Timeout(settings.read_timeout_s, connect=settings.connect_timeout_s)
        limits = httpx.Limits(max_connections=500, max_keepalive_connections=100)
        async with httpx.AsyncClient(timeout=timeout, limits=limits) as client:
            app.state.providers = build_providers(settings, client)
            yield

    app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)

    @app.exception_handler(ProviderError)
    async def provider_error(_: Request, exc: ProviderError) -> JSONResponse:
        return JSONResponse(exc.body(), status_code=exc.client_status)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        problem = exc.errors()[0]
        where = ".".join(str(part) for part in problem["loc"][1:])
        message = f"{where}: {problem['msg']}" if where else problem["msg"]
        return JSONResponse(error_body(message, ErrorKind.BAD_REQUEST), status_code=400)

    @app.post("/v1/chat/completions")
    async def chat_completions(body: ChatRequest, request: Request):
        provider, model = router.choose(body.model, request.app.state.providers)
        payload = body.payload() | {"model": model}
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
    try:
        yield _event(first)
        async for chunk in chunks:
            yield _event(chunk)
        yield "data: [DONE]\n\n"
    except ProviderError as exc:
        # The 200 is already sent, so the error travels inside the stream.
        yield _event(exc.body())
    finally:
        await chunks.aclose()  # also stops the provider if the caller hangs up


def _event(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
