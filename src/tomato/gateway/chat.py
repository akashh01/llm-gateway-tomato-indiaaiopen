"""One chat request from start to finish:

limits -> redaction -> blocked topics -> cache -> providers -> output check -> charge and trace
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi.responses import JSONResponse, Response, StreamingResponse

from tomato.gateway import router, sse
from tomato.gateway.cache import CacheHit, CacheKey, SemanticCache, cache_key, fresh_copy
from tomato.gateway.catalog import Model, Usage
from tomato.gateway.errors import GatewayError, InvalidOutput, ProviderError
from tomato.gateway.executor import Executor, Served
from tomato.gateway.guardrails import OutputSchema, TopicPolicy, repair_request
from tomato.gateway.limits import Hold, Limiter, current_month
from tomato.gateway.prompts import FilledPrompt, with_prompt
from tomato.gateway.schemas import ChatRequest
from tomato.gateway.small_model import Check
from tomato.gateway.sse import Collector
from tomato.gateway.traces import TracePublisher
from tomato.shared.logs import request_id
from tomato.shared.pii import Redactor
from tomato.shared.teams import Identity

logger = logging.getLogger(__name__)

STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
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
    # Every model call made for this request, including the gateway's own small ones.
    bills: list[tuple[Model, Usage]] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    redactions: dict[str, int] = field(default_factory=dict)
    repaired: bool = False
    cache: str = "bypass"
    cache_key: CacheKey | None = None
    cache_similarity: float | None = None
    prompt: FilledPrompt | None = None
    run_id: str | None = None
    finishing: asyncio.Task | None = None

    def bill(self, model: Model, usage: Usage) -> None:
        self.bills.append((model, usage))

    def record(self, check: Check) -> None:
        self.checks.append(check)
        if check.model:
            self.bill(check.model, check.usage)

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
        topics: TopicPolicy,
        cache: SemanticCache,
        traces: TracePublisher,
        usd_to_inr: float,
    ):
        self._executor = executor
        self._configured = configured
        self._limiter = limiter
        self._topics = topics
        self._cache = cache
        self._traces = traces
        self._usd_to_inr = usd_to_inr
        self._finishing: set[asyncio.Task] = set()

    async def handle(
        self, body: ChatRequest, who: Identity, chaos: set[str], fresh: bool,
        prompt: FilledPrompt | None = None, fallback: bool = True, run_id: str | None = None,
    ) -> Response:
        """`fresh` means the caller does not want a cached answer. Without `fallback`, only
        the first model is tried, which evals need: they compare models."""
        redactor = Redactor()
        payload = body.payload()
        payload = redactor.payload(with_prompt(payload, prompt) if prompt else payload)
        # The name is logged and traced, so it is redacted too.
        requested = redactor.text(body.model)
        plan = router.plan(body.model, who.policy, self._configured)
        if not fallback:
            plan = router.Plan(plan.policy, plan.models[:1], pinned=True)
        call = Call(who, requested, plan, bool(body.stream), _estimate_prompt(payload),
                    redactions=redactor.counts, prompt=prompt, run_id=run_id)
        wants_usage = bool((payload.get("stream_options") or {}).get("include_usage"))
        try:
            schema = OutputSchema.of_request(payload)
            call.hold = await self._hold(call, payload)
            await self._topics.check(who.blocked_topics, payload["messages"], chaos, call.record,
                                     also=redactor.text(prompt.values) if prompt else "")
            # A cached answer would hide the failure that a chaos test wants to see. And
            # after redaction, questions about two different people can look the same.
            if who.cache_enabled and not (chaos or fresh or call.redactions):
                call.cache_key = cache_key(
                    payload, plan.policy, (prompt.name, prompt.version) if prompt else None)
            if call.cache_key:
                hit = await self._cache.find(who, call.cache_key, call.record)
                call.cache = "hit" if hit else "miss"
                if hit:
                    return await self._reply_from_cache(call, hit, wants_usage)
            served = await self._serve(call, payload, schema, chaos)
        except GatewayError as exc:
            await self._finish(call, exc.status, exc.code)
            raise
        except BaseException:
            self._finish(call, 500, "internal_error")
            raise

        call.model = served.model
        call.first_token_ms = call.elapsed_ms()
        logger.info("served team=%s requested=%r policy=%s provider=%s model=%s fallback=%s "
                    "cache=%s", who.team_id, requested, plan.policy, served.model.provider,
                    served.model.name, call.fallback, call.cache)
        headers = _headers(call, served.model.provider, served.model.name)
        if served.rest is not None:
            return _ChatStream(self, call, served, wants_usage, headers)
        await self._save(call, served.reply)
        await self._finish(call, 200, "ok")
        return _whole_reply(call, served.reply, wants_usage, headers)

    async def _serve(
        self, call: Call, payload: dict, schema: OutputSchema | None, chaos: set[str]
    ) -> Served:
        """With a schema, the answer is complete and checked, even if a stream was asked for:
        text that has been streamed cannot be taken back."""
        stream = call.stream and schema is None
        if stream:  # always ask for usage, because we need it for the bill
            payload = payload | {"stream_options": (payload.get("stream_options") or {}) | {
                "include_usage": True}}
        else:
            payload = {k: v for k, v in payload.items() if k not in ("stream", "stream_options")}
        served = await self._executor.run(call.plan, payload, stream, chaos, call.attempts)
        if stream:
            return served
        call.bill(served.model, Usage.of_reply(served.reply, call.prompt_estimate))
        if schema is None or not (problem := schema.problem(served.reply)):
            return served

        logger.warning("output does not match the schema, retrying model=%s", served.model.name)
        call.repaired = True
        others = [model for model in call.plan.models if model != served.model]
        plan = router.Plan(call.plan.policy, [served.model, *others], call.plan.pinned)
        first_usage = served.reply.get("usage")
        try:
            served = await self._executor.run(
                plan, repair_request(payload, problem), False, chaos, call.attempts)
        except GatewayError as exc:
            raise InvalidOutput("The model's answer did not match the JSON schema, and asking "
                                "it to correct the answer failed.") from exc
        call.bill(served.model, Usage.of_reply(served.reply, call.prompt_estimate))
        if problem := schema.problem(served.reply):
            raise InvalidOutput("The model's answer did not match the JSON schema, even after "
                                f"one correction: {problem.detail}")
        served.reply["usage"] = _add_usage(first_usage, served.reply.get("usage"))
        return served

    async def _reply_from_cache(self, call: Call, hit: CacheHit, wants_usage: bool) -> Response:
        call.cache_similarity = hit.similarity
        call.first_token_ms = call.elapsed_ms()
        logger.info("served from cache team=%s similarity=%.3f", call.who.team_id, hit.similarity)
        await self._finish(call, 200, "ok")
        return _whole_reply(call, fresh_copy(hit.reply), wants_usage,
                            _headers(call, hit.provider, hit.model))

    async def _save(self, call: Call, reply: dict | None) -> None:
        if call.cache_key and reply:
            await self._cache.save(call.who, call.cache_key, reply, call.model)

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
        usage = Usage.sum(usage for _, usage in call.bills)
        cost = sum(model.cost_micro_inr(usage, self._usd_to_inr) for model, usage in call.bills)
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
            "redactions": call.redactions,
            "output_repaired": call.repaired,
            "cache": call.cache,
            "cache_similarity": call.cache_similarity,
            "prompt": call.prompt.name if call.prompt else None,
            "prompt_version": call.prompt.version if call.prompt else None,
            "run_id": call.run_id,
            "checks": [self._describe(check) for check in call.checks],
        })


    def _describe(self, check: Check) -> dict:
        cost = check.model.cost_micro_inr(check.usage, self._usd_to_inr) if check.model else 0
        return {"purpose": check.purpose, "answer": check.answer, "latency_ms": check.latency_ms,
                "model": check.model.name if check.model else None, "cost_inr": cost / 1_000_000}


class _ChatStream(StreamingResponse):
    def __init__(self, service: ChatService, call: Call, served: Served, wants_usage: bool,
                 headers: dict[str, str]):
        self._service = service
        self._call = call
        self._served = served
        self._wants_usage = wants_usage
        self._reported: dict | None = None
        self._collector = Collector() if call.cache_key else None
        self._output_bytes = 0
        self._chunks = 0
        super().__init__(
            self._events(), media_type="text/event-stream",
            headers=headers | STREAM_HEADERS,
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
            if self._collector:
                await self._service._save(self._call, self._collector.reply())
            await self._end("ok")
            yield sse.DONE
        except ProviderError as exc:
            # The 200 is already sent, so the error travels inside the stream.
            self._service._executor.breaker.failure(self._call.model.name)
            await self._end(f"stream_{exc.kind}")
            yield sse.event(exc.body())
        finally:
            await rest.aclose()  # also stops the provider if the caller hangs up

    def _event(self, chunk: dict) -> str | None:
        self._chunks += 1
        self._reported = chunk.get("usage") or self._reported
        if self._collector:
            self._collector.add(chunk)
        for choice in chunk.get("choices") or []:
            self._output_bytes += len(json.dumps(choice.get("delta"), ensure_ascii=False).encode())
        if not self._wants_usage:
            # The caller did not ask for usage, so hide what we asked for ourselves.
            chunk.pop("usage", None)
            if not chunk.get("choices"):
                return None
        return sse.event(chunk)

    def _end(self, outcome: str) -> asyncio.Future:
        call = self._call
        if call.finishing is None:
            if self._reported and outcome == "ok":
                usage = Usage.from_provider(self._reported)
            else:
                usage = Usage.estimate(call.prompt_estimate, self._output_bytes // 4)
            call.bill(call.model, usage)
            logger.info("stream ended outcome=%s chunks=%d", outcome, self._chunks)
        return self._service._finish(call, 200, outcome)


def _headers(call: Call, provider: str, model: str) -> dict[str, str]:
    prompt = call.prompt
    return {
        "x-tomato-provider": provider,
        "x-tomato-model": model,
        "x-tomato-fallback": str(call.fallback).lower(),
        "x-tomato-cache": call.cache,
        **({"x-tomato-prompt": f"{prompt.name}@{prompt.version}"} if prompt else {}),
    }


def _whole_reply(call: Call, reply: dict, wants_usage: bool, headers: dict[str, str]) -> Response:
    if not call.stream:
        return JSONResponse(reply, headers=headers)
    chunks: Iterator[str] = sse.replay(reply, wants_usage)
    return StreamingResponse(chunks, media_type="text/event-stream",
                             headers=headers | STREAM_HEADERS)


def _add_usage(first: dict | None, second: dict | None) -> dict | None:
    """What the caller is told matches what the team is charged: both tries."""
    if not first or not second:
        return second or first
    total = {key: (first.get(key) or 0) + (second.get(key) or 0)
             for key in ("prompt_tokens", "completion_tokens", "total_tokens")}
    return second | total


def _estimate_tokens(text: str) -> int:
    return len(text.encode()) // 4 + 1


def _estimate_prompt(payload: dict) -> int:
    return _estimate_tokens(
        json.dumps([payload["messages"], payload.get("tools")], ensure_ascii=False))
