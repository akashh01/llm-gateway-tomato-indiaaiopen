"""Short yes/no style questions the gateway itself asks a cheap model."""

import time
from collections.abc import Callable, Collection
from dataclasses import dataclass

from tomato.gateway import router
from tomato.gateway.catalog import Model, Usage
from tomato.gateway.executor import Executor

MAX_TOKENS = 500  # room for hidden reasoning; the answer itself is one word


@dataclass(frozen=True)
class Check:
    """One of these questions, for the request's bill and trace."""

    purpose: str
    latency_ms: int
    answer: str  # yes, no, unclear or failed. Never the model's own words, which may quote users.
    model: Model | None = None
    usage: Usage | None = None


Record = Callable[[Check], None]


class SmallModel:
    def __init__(self, executor: Executor, configured: Collection[str]):
        self._executor = executor
        self._configured = configured

    async def ask(
        self, purpose: str, instructions: str, question: str, chaos: set[str], record: Record
    ) -> bool | None:
        """None if the answer was neither yes nor no. Raises GatewayError if no model answered."""
        started = time.perf_counter()

        def elapsed_ms() -> int:
            return round((time.perf_counter() - started) * 1000)

        plan = router.plan("cheapest", "cheapest", self._configured)
        payload = {
            "messages": [{"role": "system", "content": instructions},
                         {"role": "user", "content": question}],
            "temperature": 0,
            "max_tokens": MAX_TOKENS,
        }
        try:
            served = await self._executor.run(plan, payload, False, chaos, attempts=[])
        except BaseException:  # also when the caller ran out of time
            record(Check(purpose, elapsed_ms(), "failed"))
            raise
        word = _content(served.reply).strip().strip(".\"'`*").upper()
        answer = {"YES": True, "NO": False}.get(word)
        usage = Usage.of_reply(served.reply, (len(instructions) + len(question)) // 4)
        record(Check(purpose, elapsed_ms(), {True: "yes", False: "no", None: "unclear"}[answer],
                     served.model, usage))
        return answer


def _content(reply: dict) -> str:
    choices = reply.get("choices") or [{}]
    content = (choices[0].get("message") or {}).get("content")
    return content if isinstance(content, str) else ""
