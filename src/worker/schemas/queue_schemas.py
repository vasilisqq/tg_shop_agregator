from typing import Literal

from pydantic import BaseModel, Field


class QueueRequest(BaseModel):
    command: Literal["join", "ping", "leave", "sync"]
    entity: str | None = None
    from_message_id: int | None = Field(default=None, strict=True, gt=0, le=2**31 - 1)
