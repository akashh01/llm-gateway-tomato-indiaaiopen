"""The whole platform in one process and behind one address, for hosts that offer just that:

    uv run uvicorn --factory tomato.server:create_app

The gateway, control plane and workers stay separate programs that share only Postgres and
Redis. scripts/dev.py runs them apart, as one would with more than one server.
"""

import asyncio
import logging
import os
import signal
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.types import ASGIApp, Receive, Scope, Send

from tomato.control.app import create_app as create_control
from tomato.gateway.app import create_app as create_gateway
from tomato.shared.config import Settings
from tomato.workers import evals, traces

logger = logging.getLogger(__name__)

GATEWAY_PATHS = ("/v1/", "/api/eval/", "/healthz")


def create_app(settings: Settings | None = None) -> ASGIApp:
    settings = settings or Settings()
    if port := os.environ.get("PORT"):  # evals and the refund agent call this same server
        settings = settings.model_copy(update={"gateway_url": f"http://127.0.0.1:{port}"})
    gateway, control = create_gateway(settings), create_control(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        async with (gateway.router.lifespan_context(gateway),
                    control.router.lifespan_context(control)):
            workers = [asyncio.create_task(worker.run(settings)) for worker in (traces, evals)]
            for worker in workers:
                worker.add_done_callback(_stop_server_if_crashed)
            yield
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    main = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await main(scope, receive, send)
        elif scope["path"].startswith(GATEWAY_PATHS):
            await gateway(scope, receive, send)
        else:
            await control(scope, receive, send)

    return app


def _stop_server_if_crashed(worker: asyncio.Task) -> None:
    """Without its workers the server would look healthy but lose traces. The host restarts it."""
    if not worker.cancelled() and worker.exception():
        logger.critical("worker crashed, stopping", exc_info=worker.exception())
        signal.raise_signal(signal.SIGTERM)
