from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ChatRequest(BaseModel):
    """Checks only what the gateway relies on; every other field passes through."""

    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[dict[str, Any]] = Field(min_length=1)
    stream: bool | None = None

    def payload(self) -> dict[str, Any]:
        return self.model_dump(exclude_unset=True)
