from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CommandMessage(BaseModel):
    """Общий формат команды для HTTP API, отправителя и смотрителя."""

    model_config = ConfigDict(extra="forbid")

    command_id: UUID
    name: str = Field(min_length=1, max_length=64)
    payload: dict = Field(default_factory=dict)


class CommandResult(BaseModel):
    """RPC-ответ смотрителя на текущий запрос."""

    command_id: UUID
    status: Literal["done", "failed"]
    result: dict | None = None
    error: str | None = None
