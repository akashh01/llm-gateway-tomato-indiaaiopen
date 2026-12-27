from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class PromptRef(BaseModel):
    """A prompt from the registry. Without a version, the live one."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=100)
    version: int | None = Field(None, ge=1, le=1_000_000)
    variables: dict[str, str | int | float | bool] = {}


class ChatRequest(BaseModel):
    """Checks only what the gateway relies on; every other field passes through."""

    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[dict[str, Any]] = Field(min_length=1)
    stream: bool | None = None
    prompt: PromptRef | None = None  # our own field, never sent to a provider

    def payload(self) -> dict[str, Any]:
        return self.model_dump(exclude_unset=True, exclude={"prompt"})
