from tomato.gateway.providers.base import Payload, Provider, drop_gemini_signatures


class OpenAIProvider(Provider):
    name = "openai"

    def prepare(self, payload: Payload) -> None:
        drop_gemini_signatures(payload)
        if "max_tokens" in payload:  # rejected by OpenAI's reasoning models
            payload.setdefault("max_completion_tokens", payload["max_tokens"])
            del payload["max_tokens"]
        if payload["model"] == "gpt-6-luna":
            # Luna reasons by default, which spends the caller's max_tokens on hidden
            # tokens. On this endpoint it also refuses tools unless reasoning is off.
            if payload.get("tools"):
                payload["reasoning_effort"] = "none"
            else:
                payload.setdefault("reasoning_effort", "none")
