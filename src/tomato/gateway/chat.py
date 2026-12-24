"""One chat request from start to finish: limits, routing, reply, charge, trace."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi.responses import JSONResponse, Response, StreamingResponse

from tomato.gateway import router
from tomato.gateway.catalog import Model, Usage
from tomato.gateway.errors import GatewayError, ProviderError
from tomato.gateway.executor import Executor, Served
from tomato.gateway.limits import Hold, Limiter, current_month
from tomato.gateway.schemas import ChatRequest
from tomato.gateway.traces import TracePublisher
from tomato.shared.logs import request_id
from tomato.shared.teams import Identity

logger = logging.getLogger(__name__)

DEFAULT_OUTPUT_TOKENS = 1000  # assumed for the hold when the caller sets no maximum


@dataclass
class Call:
    """Everything we learn about one request while it runs."""

    who: Identity
    requested: str
    plan: router.Plan
    stream: bool
    prompt_estimate: int
    id: str = field(default_factory=request_id.get)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started: float = field(default_factory=time.perf_counter)
    hold: Hold | None = None
    attempts: list[dict] = field(default_factory=list)
    model: Model | None = None
    first_token_ms: int | None = None
    usage: Usage | None = None
    finishing: asyncio.Task | None = None

    def elapsed_ms(self) -> int:
        return round((time.perf_counter() - self.started) * 1000)

    @property
    def fallback(self) -> bool:
        return self.model is not None and self.model != self.plan.models[0]


class ChatService:
    def __init__(
        self,
        executor: Executor,
        configured: set[str],
        limiter: Limiter,
        traces: TracePublisher,
        usd_to_inr: float,
    ):
        self._executor = executor
        self._configured = configured
        self._limiter = limiter
        self._traces = traces
        self._usd_to_inr = usd_to_inr
        self._finishing: set[asyncio.Task] = set()

    async def handle(self, body: ChatRequest, who: Identity, chaos: set[str]) -> Response:
        payload = body.payload()
        plan = router.plan(body.model, who.policy, self._configured)
        call = Call(who, body.model, plan, bool(body.stream), _estimate_prompt(payload))
        wants_usage = bool((payload.get("stream_options") or {}).get("include_usage"))
        if call.stream:  # always ask, because we need it for the bill
            payload["stream_options"] = (payload.get("stream_options") or {}) | {
                "include_usage": True}
        try:
            call.hold = await self._hold(call, payload)
            served = await self._executor.run(plan, payload, call.stream, chaos, call.attempts)
        except GatewayError as exc:
            await self._finish(call, exc.status, exc.code)
            raise
        except BaseException:
            self._finish(call, 500, "internal_error")
            raise

        call.model = served.model
        call.first_token_ms = call.elapsed_ms()
        logger.info("served team=%s requested=%r policy=%s provider=%s model=%s fallback=%s",
                    who.team_id, body.model, plan.policy, served.model.provider,
                    served.model.name, call.fallback)
        headers = {
            "x-tomato-provider": served.model.provider,
            "x-tomato-model": served.model.name,
            "x-tomato-fallback": str(call.fallback).lower(),
        }
        if served.rest is None:
            if served.reply.get("usage"):
                call.usage = Usage.from_provider(served.reply["usage"])
            else:
                text = json.dumps(served.reply.get("choices"), ensure_ascii=False)
                call.usage = Usage.estimate(call.prompt_estimate, _estimate_tokens(text))
            await self._finish(call, 200, "ok")
            return JSONResponse(served.reply, headers=headers)
        return _ChatStream(self, call, served, wants_usage, headers)

    async def drain(self) -> None:
        """Let replies that have just ended finish their accounting."""
        if self._finishing:
            await asyncio.wait(self._finishing, timeout=3)

    async def _hold(self, call: Call, payload: dict) -> Hold | None:
        output = (payload.get("max_completion_tokens") or payload.get("max_tokens")
                  or DEFAULT_OUTPUT_TOKENS)
        output = output if isinstance(output, int) and output > 0 else DEFAULT_OUTPUT_TOKENS
        estimate = Usage.estimate(call.prompt_estimate, output)
        cost = call.plan.models[0].cost_micro_inr(estimate, self._usd_to_inr)
        return await self._limiter.admit(call.who, call.id, cost, estimate.total)

    def _finish(self, call: Call, status: int, outcome: str) -> asyncio.Future:
        """Charge the team and record the trace, once.

        Runs as its own task, so it completes even if the caller has gone. Awaiting the
        result waits for it; not awaiting it is fine too.
        """
        if call.finishing is None:
            call.finishing = asyncio.create_task(self._charge_and_trace(call, status, outcome))
            self._finishing.add(call.finishing)
            call.finishing.add_done_callback(self._finishing.discard)
        return asyncio.shield(call.finishing)

    async def _charge_and_trace(self, call: Call, status: int, outcome: str) -> None:
        usage = call.usage or Usage(0, 0, 0)
        cost = call.model.cost_micro_inr(usage, self._usd_to_inr) if call.model else 0
        latency_ms = call.elapsed_ms()
        if call.hold:
            await self._limiter.settle(call.hold, cost, usage.total)
        self._traces.publish({
            "request_id": call.id,
            "created_at": call.created_at.isoformat(),
            "month": call.hold.month if call.hold else current_month(),
            "team_id": str(call.who.team_id),
            "key_id": str(call.who.key_id),
            "requested_model": call.requested[:200],
            "policy": call.plan.policy,
            "provider": call.model.provider if call.model else None,
            "model": call.model.name if call.model else None,
            "stream": call.stream,
            "status": status,
            "outcome": outcome,
            "fallback": call.fallback,
            "attempts": call.attempts,
            "prompt_tokens": usage.prompt,
            "completion_tokens": usage.completion,
            "total_tokens": usage.total,
            "cost_inr": f"{cost / 1_000_000:.6f}",
            "usage_estimated": usage.estimated,
            "first_token_ms": call.first_token_ms,
            "latency_ms": latency_ms,
        })


class _ChatStream(StreamingResponse):
    def __init__(self, service: ChatService, call: Call, served: Served, wants_usage: bool,
                 headers: dict[str, str]):
        self._service = service
        self._call = call
        self._served = served
        self._wants_usage = wants_usage
        self._reported: dict | None = None
        self._output_bytes = 0
        self._chunks = 0
        super().__init__(
            self._events(), media_type="text/event-stream",
            headers=headers | {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Reached however the reply ended. A no-op if it already ended normally.
            self._end("disconnected")

    async def _events(self) -> AsyncIterator[str]:
        rest = self._served.rest
        try:
            if event := self._event(self._served.reply):
                yield event
            async for chunk in rest:
                if event := self._event(chunk):
                    yield event
            # Charge before saying we are done, so the caller's next request sees it.
            await self._end("ok")
            yield "data: [DONE]\n\n"
        except ProviderError as exc:
            # The 200 is already sent, so the error travels inside the stream.
            self._service._executor.breaker.failure(self._call.model.name)
            await self._end(f"stream_{exc.kind}")
            yield _sse(exc.body())
        finally:
            await rest.aclose()  # also stops the provider if the caller hangs up

    def _event(self, chunk: dict) -> str | None:
        self._chunks += 1
        self._reported = chunk.get("usage") or self._reported
        for choice in chunk.get("choices") or []:
            self._output_bytes += len(json.dumps(choice.get("delta"), ensure_ascii=False).encode())
        if not self._wants_usage:
            # The caller did not ask for usage, so hide what we asked for ourselves.
            chunk.pop("usage", None)
            if not chunk.get("choices"):
                return None
        return _sse(chunk)

    def _end(self, outcome: str) -> asyncio.Future:
        call = self._call
        if call.finishing is None:
            if self._reported and outcome == "ok":
                call.usage = Usage.from_provider(self._reported)
            else:
                call.usage = Usage.estimate(call.prompt_estimate, self._output_bytes // 4)
            logger.info("stream ended outcome=%s chunks=%d", outcome, self._chunks)
        return self._service._finish(call, 200, outcome)


def _sse(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def _estimate_tokens(text: str) -> int:
    return len(text.encode()) // 4 + 1


def _estimate_prompt(payload: dict) -> int:
    return _estimate_tokens(
        json.dumps([payload["messages"], payload.get("tools")], ensure_ascii=False))
