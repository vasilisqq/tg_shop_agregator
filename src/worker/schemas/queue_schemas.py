from pydantic import BaseModel
from typing import Literal


class QueueRequest(BaseModel):
    command: Literal ["join", "ping"]
    entity: str | None = None