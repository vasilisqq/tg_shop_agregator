import asyncio
import logging
from typing import Literal
from uuid import UUID, uuid4

from aiohttp import ClientError, ClientResponseError, ClientSession, ClientTimeout
from pydantic import BaseModel

from tg_market_bot.config import BotSettings

logger = logging.getLogger(__name__)


class CommandResult(BaseModel):
    command_id: UUID
    status: Literal["done", "failed"]
    result: dict | None = None
    error: str | None = None


async def _create_response(
    settings: BotSettings, command_name: str, *, payload: dict | None = None,
) -> CommandResult:
    if payload is None:
        payload = {}
    command_id = uuid4()
    url = str(settings.api_url).rstrip("/")
    logger.info("Команда command_id=%s name=%s: отправка в API", command_id, command_name)
    try:
        async with (
            asyncio.timeout(settings.command_timeout),
            ClientSession(timeout=ClientTimeout(total=settings.command_timeout)) as session,
        ):
            async with session.post(f"{url}/commands", json={
                "command_id": str(command_id), "name": command_name, "payload": payload,
            }) as response:
                if response.status == 504:
                    raise TimeoutError("Ответ смотрителя не получен вовремя")
                if response.status == 422:
                    body = await response.json()
                    detail = body.get("detail") if isinstance(body, dict) else None
                    if isinstance(detail, str):
                        raise ClientResponseError(
                            response.request_info, response.history,
                            status=response.status, message=detail,
                        )
                response.raise_for_status()
                command = CommandResult.model_validate(await response.json())
                if command.command_id != command_id:
                    raise ValueError("API вернул результат другой команды")
    except TimeoutError:
        logger.warning("Команда command_id=%s name=%s: таймаут", command_id, command_name)
        raise
    except ClientResponseError as exc:
        logger.warning(
            "Команда command_id=%s name=%s: HTTP %s: %s",
            command_id, command_name, exc.status, exc.message,
        )
        raise
    except (ClientError, ValueError) as exc:
        logger.warning(
            "Команда command_id=%s name=%s: ошибка ответа API: %s",
            command_id, command_name, type(exc).__name__,
        )
        raise
    if command.status == "failed":
        logger.warning(
            "Команда command_id=%s name=%s: failed: %s", command_id, command_name, command.error,
        )
    else:
        logger.info("Команда command_id=%s name=%s: done", command_id, command_name)
    return command


async def ping_observer(settings: BotSettings) -> CommandResult:
    return await _create_response(settings, "ping")


async def join_channel_observer(settings: BotSettings, channel: str) -> CommandResult:
    return await _create_response(settings, "join_channel", payload={"channel": channel.strip()})
