from typing import Literal

from pydantic import BaseModel


class QueueRequest(BaseModel):
    command: Literal["join", "ping", "leave"]
    entity: str | None = None
