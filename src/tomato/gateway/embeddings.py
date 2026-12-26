"""Turns text into a vector, for the semantic cache."""

import logging
import time
from dataclasses import dataclass

import httpx

from tomato.shared.config import Settings

logger = logging.getLogger(__name__)

DIMENSIONS = 768  # must match cache_entries.embedding
MAX_CHARS = 4000  # longer texts would be cut off by the model, so we do not embed them
PAUSE_S = 30  # after a failure, how long to go without instead of slowing every request
MODELS = {"gemini": "gemini-embedding-001", "openai": "text-embedding-3-small"}


@dataclass(frozen=True)
class Embedding:
    model: str
    vector: str  # in pgvector's format


class Embedder:
    """Uses the first configured provider in MODELS. Without one, embed returns None."""

    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        self._client = client
        self._timeout_s = settings.embedding_timeout_s
        self._paused_until = 0.0
        self.model = None
        for provider, model in MODELS.items():
            if api_key := getattr(settings, f"{provider}_api_key").get_secret_value():
                base_url = getattr(settings, f"{provider}_base_url").rstrip("/")
                self.model = model
                self._url = f"{base_url}/embeddings"
                self._headers = {"Authorization": f"Bearer {api_key}"}
                break

    async def embed(self, text: str) -> Embedding | None:
        """None if this text cannot be embedded now. Never raises: the cache is optional."""
        if not self.model or len(text) > MAX_CHARS or time.monotonic() < self._paused_until:
            return None
        body = {"model": self.model, "input": text, "dimensions": DIMENSIONS}
        try:
            response = await self._client.post(
                self._url, headers=self._headers, json=body, timeout=self._timeout_s)
            response.raise_for_status()
            values = [float(value) for value in response.json()["data"][0]["embedding"]]
            if len(values) != DIMENSIONS:
                raise ValueError("wrong number of dimensions")
        except (httpx.HTTPError, LookupError, TypeError, ValueError) as exc:
            self._paused_until = time.monotonic() + PAUSE_S
            logger.error("embedding failed, pausing for %ds model=%s error=%s",
                         PAUSE_S, self.model, type(exc).__name__)
            return None
        return Embedding(self.model, f"[{','.join(map(str, values))}]")
