"""One file per provider. To add one, write its file and list it in PROVIDERS."""

import httpx

from tomato.gateway.providers.base import Provider
from tomato.gateway.providers.gemini import GeminiProvider
from tomato.gateway.providers.groq import GroqProvider
from tomato.gateway.providers.openai import OpenAIProvider
from tomato.shared.config import Settings

PROVIDERS: list[type[Provider]] = [OpenAIProvider, GeminiProvider, GroqProvider]


def build_providers(settings: Settings, client: httpx.AsyncClient) -> dict[str, Provider]:
    return {
        cls.name: cls(
            base_url=getattr(settings, f"{cls.name}_base_url"),
            api_key=getattr(settings, f"{cls.name}_api_key").get_secret_value(),
            client=client,
        )
        for cls in PROVIDERS
    }


__all__ = ["Provider", "build_providers"]
