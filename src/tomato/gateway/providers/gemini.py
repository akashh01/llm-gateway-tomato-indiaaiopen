from collections.abc import AsyncIterator
from contextlib import aclosing

from tomato.gateway.providers.base import Payload, Provider, tool_calls


class GeminiProvider(Provider):
    name = "gemini"

    def prepare(self, payload: Payload) -> None:
        # Gemini signs its tool calls and rejects a history whose signature is missing.
        # OpenAI clients may drop it, and calls made by another provider never had one,
        # so fill gaps with the placeholder Google documents for this case.
        for calls in tool_calls(payload):
            google = calls[0].setdefault("extra_content", {}).setdefault("google", {})
            google.setdefault("thought_signature", "skip_thought_signature_validator")

    async def stream(self, payload: Payload) -> AsyncIterator[dict]:
        """Gemini streams each tool call whole, but without the `index` that tells parallel
        calls apart, and ends with "stop" where OpenAI says "tool_calls"."""
        calls_seen = 0
        async with aclosing(super().stream(payload)) as chunks:
            async for chunk in chunks:
                for choice in chunk.get("choices") or []:
                    for call in (choice.get("delta") or {}).get("tool_calls") or []:
                        call.setdefault("index", calls_seen)
                        calls_seen += 1
                    if calls_seen and choice.get("finish_reason") == "stop":
                        choice["finish_reason"] = "tool_calls"
                yield chunk
