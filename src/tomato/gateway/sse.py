"""Converts between a whole reply and the chunks of a streamed one."""

import json
from collections.abc import Iterator


def event(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


DONE = "data: [DONE]\n\n"


def replay(reply: dict, include_usage: bool) -> Iterator[str]:
    """Stream a reply we already have in full."""
    base = {
        "id": reply.get("id"), "object": "chat.completion.chunk",
        "created": reply.get("created"), "model": reply.get("model"),
    }
    choices = reply.get("choices") or []
    for choice in choices:
        delta = {k: v for k, v in (choice.get("message") or {}).items() if v is not None}
        if delta.get("tool_calls"):
            delta["tool_calls"] = [
                {"index": i} | call for i, call in enumerate(delta["tool_calls"])]
        yield event(base | {"choices": [
            {"index": choice.get("index", 0), "delta": delta, "finish_reason": None}]})
    for choice in choices:
        yield event(base | {"choices": [
            {"index": choice.get("index", 0), "delta": {},
             "finish_reason": choice.get("finish_reason")}]})
    if include_usage and reply.get("usage"):
        yield event(base | {"choices": [], "usage": reply["usage"]})
    yield DONE


class Collector:
    """Puts a streamed text answer back together, so that it can be cached."""

    def __init__(self):
        self._first: dict = {}
        self._text: list[str] = []
        self._finish: str | None = None
        self._usage: dict | None = None
        self._only_text = True

    def add(self, chunk: dict) -> None:
        self._first = self._first or chunk
        self._usage = chunk.get("usage") or self._usage
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            self._text.append(delta.get("content") or "")
            self._finish = choice.get("finish_reason") or self._finish
            if delta.get("tool_calls") or delta.get("refusal") or choice.get("index"):
                self._only_text = False

    def reply(self) -> dict | None:
        """None if this was more than a plain text answer."""
        if not self._only_text:
            return None
        return {
            "id": self._first.get("id"), "object": "chat.completion",
            "created": self._first.get("created"), "model": self._first.get("model"),
            "choices": [{
                "index": 0, "finish_reason": self._finish,
                "message": {"role": "assistant", "content": "".join(self._text)},
            }],
            "usage": self._usage,
        }
