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
