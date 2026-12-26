"""Short yes/no style questions the gateway itself asks a cheap model."""

from collections.abc import Callable, Collection

from tomato.gateway import router
from tomato.gateway.catalog import Model, Usage
from tomato.gateway.executor import Executor

MAX_TOKENS = 500  # room for hidden reasoning; the answer itself is one word

Bill = Callable[[Model, Usage], None]


class SmallModel:
    def __init__(self, executor: Executor, configured: Collection[str]):
        self._executor = executor
        self._configured = configured

    async def ask(self, instructions: str, question: str, chaos: set[str], bill: Bill) -> str:
        """The answer in upper case. Raises GatewayError if no model could answer."""
        plan = router.plan("cheapest", "cheapest", self._configured)
        payload = {
            "messages": [{"role": "system", "content": instructions},
                         {"role": "user", "content": question}],
            "temperature": 0,
            "max_tokens": MAX_TOKENS,
        }
        served = await self._executor.run(plan, payload, False, chaos, attempts=[])
        answer = _content(served.reply)
        bill(served.model, Usage.of_reply(
            served.reply, (len(instructions) + len(question)) // 4))
        return answer.strip().strip(".\"'`*").upper()


def _content(reply: dict) -> str:
    choices = reply.get("choices") or [{}]
    content = (choices[0].get("message") or {}).get("content")
    return content if isinstance(content, str) else ""
