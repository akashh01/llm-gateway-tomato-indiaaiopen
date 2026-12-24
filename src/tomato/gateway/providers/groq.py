from tomato.gateway.providers.base import Payload, Provider, drop_gemini_signatures


class GroqProvider(Provider):
    name = "groq"

    def prepare(self, payload: Payload) -> None:
        drop_gemini_signatures(payload)
        for field in ("logprobs", "top_logprobs", "logit_bias"):  # Groq answers 400 to these
            payload.pop(field, None)
        for message in payload["messages"]:
            message.pop("name", None)
