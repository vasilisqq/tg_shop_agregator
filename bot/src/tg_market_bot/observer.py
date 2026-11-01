import asyncio
from typing import Literal
from uuid import UUID, uuid4

from aiohttp import ClientSession, ClientTimeout
from pydantic import BaseModel

from tg_market_bot.config import BotSettings


class CommandResult(BaseModel):
    command_id: UUID
    status: Literal["done", "failed"]
    result: dict | None = None
    error: str | None = None


async def ping_observer(settings: BotSettings) -> CommandResult:
    command_id = uuid4()
    url = str(settings.api_url).rstrip("/")
    async with (
        asyncio.timeout(settings.command_timeout),
        ClientSession(timeout=ClientTimeout(total=settings.command_timeout)) as session,
    ):
        async with session.post(f"{url}/commands", json={
            "command_id": str(command_id), "name": "ping", "payload": {},
        }) as response:
            if response.status == 504:
                raise TimeoutError("Ответ смотрителя не получен вовремя")
            response.raise_for_status()
            command = CommandResult.model_validate(await response.json())
            if command.command_id != command_id:
                raise ValueError("API вернул результат другой команды")
            return command
