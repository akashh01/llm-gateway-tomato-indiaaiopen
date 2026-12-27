"""Works down a plan until one model answers: retry, then fall back."""

import asyncio
import logging
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass

from tomato.gateway.breaker import CircuitBreaker
from tomato.gateway.catalog import Model
from tomato.gateway.errors import AllModelsFailed, ErrorKind, ProviderError
from tomato.gateway.providers import Provider
from tomato.gateway.providers.base import Payload
from tomato.gateway.router import Plan

logger = logging.getLogger(__name__)

# A timeout is not retried: the caller has already waited long enough on this model.
RETRYABLE = {ErrorKind.SERVER_ERROR, ErrorKind.RATE_LIMITED}
# These concern the whole provider, so its other models would only repeat the problem.
PROVIDER_WIDE = {ErrorKind.TIMEOUT, ErrorKind.AUTH}
MAX_RETRY_WAIT_S = 1.0


@dataclass
class Served:
    model: Model
    reply: dict  # the whole reply, or the first chunk of a stream
    rest: AsyncIterator[dict] | None  # the remaining chunks of a stream


class Executor:
    def __init__(self, providers: dict[str, Provider], breaker: CircuitBreaker, backoff_s: float):
        self._providers = providers
        self.breaker = breaker
        self._backoff_s = backoff_s

    async def run(
        self, plan: Plan, payload: Payload, stream: bool, chaos: set[str], attempts: list[dict]
    ) -> Served:
        """`attempts` is filled in as we go, so the trace is complete even on failure."""
        given_up: set[str] = set()
        for model in plan.models:
            if model.provider in given_up:
                continue
            if model.provider in chaos:
                # Not reported to the breaker: a test must not affect other teams.
                self._note(attempts, model, "chaos")
            elif not self.breaker.allow(model.name):
                self._note(attempts, model, "circuit_open")
            elif served := await self._try_model(
                    model, payload, stream, attempts, plan.pinned):
                return served
            elif attempts[-1]["result"] in PROVIDER_WIDE:
                given_up.add(model.provider)
        tried = ", ".join(f"{a['model']} ({a['result']})" for a in attempts)
        raise AllModelsFailed(f"every model failed: {tried}")

    async def _try_model(
        self, model: Model, payload: Payload, stream: bool, attempts: list[dict], pinned: bool
    ) -> Served | None:
        for is_retry in (False, True):
            try:
                served = await self._call(model, payload, stream)
            except ProviderError as exc:
                self._note(attempts, model, str(exc.kind))
                if exc.kind is ErrorKind.BAD_REQUEST:
                    self.breaker.success(model.name)  # it is up, it just disliked the request
                    raise
                if pinned:
                    # Evals send many requests at once. If they reach a rate limit, that must
                    # not take the model away from everybody else.
                    self.breaker.abandon(model.name)
                else:
                    self.breaker.failure(model.name)
                wait = self._retry_wait(exc)
                if is_retry or wait is None or self.breaker.is_open(model.name):
                    return None
                await asyncio.sleep(wait)
            except BaseException:
                self.breaker.abandon(model.name)
                raise
            else:
                self.breaker.success(model.name)
                self._note(attempts, model, "ok")
                return served
        return None

    async def _call(self, model: Model, payload: Payload, stream: bool) -> Served:
        provider = self._providers[model.provider]
        payload = payload | {"model": model.name}
        if not stream:
            return Served(model, await provider.complete(payload), None)
        # Waiting for the first chunk is what makes fallback possible: until it is
        # passed on, the caller has seen nothing and we can still switch.
        chunks = provider.stream(payload)
        try:
            return Served(model, await anext(chunks), chunks)
        except StopAsyncIteration:
            raise ProviderError(
                ErrorKind.SERVER_ERROR, provider.name, f"{provider.name} sent an empty stream"
            ) from None

    def _retry_wait(self, exc: ProviderError) -> float | None:
        """Seconds to wait before retrying, or None to move on."""
        if exc.kind not in RETRYABLE:
            return None
        if exc.retry_after_s is not None:
            return exc.retry_after_s if exc.retry_after_s <= MAX_RETRY_WAIT_S else None
        # Random, so that callers who failed together do not all come back together.
        return self._backoff_s * random.uniform(0.5, 1.5)

    @staticmethod
    def _note(attempts: list[dict], model: Model, result: str) -> None:
        attempts.append({"provider": model.provider, "model": model.name, "result": result})
        if result != "ok":
            logger.warning("attempt failed provider=%s model=%s result=%s",
                           model.provider, model.name, result)
