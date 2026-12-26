"""The models we offer, what they cost, and the order each policy tries them in.

Prices are USD per million tokens, from the providers' pricing pages on 2026-12-24.
"""

import json
import math
from collections.abc import Iterable
from dataclasses import dataclass

from tomato.shared.teams import Policy


@dataclass(frozen=True)
class Model:
    name: str
    provider: str
    input_usd: float
    output_usd: float
    cached_input_usd: float | None = None  # None = charged as normal input

    def cost_micro_inr(self, usage: "Usage", usd_to_inr: float) -> int:
        cached_price = self.input_usd if self.cached_input_usd is None else self.cached_input_usd
        # Tokens times USD per million tokens is already millionths of a dollar.
        micro_usd = (
            (usage.prompt - usage.cached) * self.input_usd
            + usage.cached * cached_price
            + usage.output * self.output_usd
        )
        return math.ceil(micro_usd * usd_to_inr)


@dataclass(frozen=True)
class Usage:
    prompt: int
    completion: int
    total: int
    cached: int = 0
    estimated: bool = False

    @property
    def output(self) -> int:
        """Tokens billed as output. Some providers count hidden reasoning only in the total."""
        return max(self.completion, self.total - self.prompt)

    @classmethod
    def from_provider(cls, usage: dict) -> "Usage":
        prompt = usage.get("prompt_tokens") or 0
        completion = usage.get("completion_tokens") or 0
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        return cls(prompt, completion, usage.get("total_tokens") or prompt + completion,
                   min(cached, prompt))

    @classmethod
    def sum(cls, usages: Iterable["Usage"]) -> "Usage":
        usages = list(usages)
        return cls(
            sum(u.prompt for u in usages), sum(u.completion for u in usages),
            sum(u.total for u in usages), sum(u.cached for u in usages),
            any(u.estimated for u in usages),
        )

    @classmethod
    def of_reply(cls, reply: dict, prompt_estimate: int) -> "Usage":
        """What a whole reply reports, or our estimate if it reports nothing."""
        if reply.get("usage"):
            return cls.from_provider(reply["usage"])
        text = json.dumps(reply.get("choices"), ensure_ascii=False)
        return cls.estimate(prompt_estimate, len(text.encode()) // 4 + 1)

    @classmethod
    def estimate(cls, prompt: int, completion: int) -> "Usage":
        return cls(prompt, completion, prompt + completion, estimated=True)


MODELS = {
    model.name: model
    for model in [
        Model("gpt-6-luna", "openai", 0.10, 0.50, cached_input_usd=0.01),
        Model("openai/gpt-oss-20b", "groq", 0.17, 0.36),
        Model("openai/gpt-oss-120b", "groq", 0.33, 0.71),
        Model("gemini-3.5-flash-lite", "gemini", 0.30, 2.50),
        Model("gemini-helium", "gemini", 1.50, 7.50, cached_input_usd=0.075),
    ]
}


def _blended_price(model: Model) -> float:
    return 3 * model.input_usd + model.output_usd  # assumes 3 input tokens per output token


POLICIES: dict[Policy, list[str]] = {
    "cheapest": sorted(MODELS, key=lambda name: _blended_price(MODELS[name])),
    # A starting guess. Every trace records response times, so this can become measured.
    "fastest": ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "gemini-3.5-flash-lite",
                "gpt-6-luna", "gemini-helium"],
    # A starting guess, until evals give us real scores.
    "best": ["gemini-helium", "gpt-6-luna", "openai/gpt-oss-120b", "gemini-3.5-flash-lite",
             "openai/gpt-oss-20b"],
}
