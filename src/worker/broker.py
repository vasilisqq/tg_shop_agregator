import asyncio
import logging
from functools import partial

from faststream.rabbit import Channel, RabbitBroker
from telethon import TelegramClient
from telethon.utils import get_peer_id

from worker.exceptions import (
    AlreadySubscribedError,
    ChannelNotFoundError,
    NotAChannelError,
    SyncStartError,
    TelegramOperationError,
)
from worker.observer import Observer
from worker.schemas.queue_schemas import QueueRequest
from worker.services.channel_service import ChannelService
from worker.services.telegram_client_service import TelegramClientService

logger = logging.getLogger(__name__)


class Broker:
    def __init__(self, client: TelegramClient):
        from worker.config import settings

        self.client = client
        self.telegram_client = TelegramClientService(client)
        self._sync_tasks: dict[int, asyncio.Task[None]] = {}
        self.broker = RabbitBroker(
            settings.rabbitmq_url,
            default_channel=Channel(prefetch_count=1, on_return_raises=True),
            timeout=10,
        )

        self.broker.subscriber("queue")(self._handle_command)

    async def start(self):
        await self.broker.start()

    async def _handle_command(self, data: QueueRequest):
        from worker.db import get_db

        if data.command == "sync":
            if not data.entity:
                return "Не указан канал"
            return await self._start_sync(data.entity, data.from_message_id)

        if data.command == "join":
            if not data.entity:
                return "Не указан канал"
            try:
                async with get_db() as session:
                    await ChannelService(session, self.telegram_client).join_channel(
                        data.entity
                    )
            except (
                ChannelNotFoundError,
                NotAChannelError,
                AlreadySubscribedError,
                TelegramOperationError,
            ) as e:
                return str(e)
            except Exception:
                logger.exception("Не удалось подписаться на канал")
                return "Неизвестная ошибка"

            return "Воркер успешно подписался"

        async with get_db() as session:
            channel_service = ChannelService(session, self.telegram_client)

            if data.command == "ping":
                await self.telegram_client.check_connection()

            elif data.command == "leave":
                if not data.entity:
                    return "Не указан канал"
                try:
                    return await channel_service.leave_channel(data.entity)

                except (
                    ChannelNotFoundError,
                    NotAChannelError,
                    AlreadySubscribedError,
                    TelegramOperationError,
                ) as e:
                    return str(e)

            return "Неизвестная команда"

    async def _start_sync(self, entity: str, from_message_id: int | None) -> str:
        already_running = "Синхронизация этого канала уже запущена."
        try:
            channel = await self.telegram_client.get_channel(entity)
            channel_id = get_peer_id(channel)
            if channel_id in self._sync_tasks:
                return already_running
            observer = Observer(self.telegram_client)
            await observer.get_sync_offset(channel_id, from_message_id)
        except (ChannelNotFoundError, NotAChannelError, SyncStartError) as error:
            return str(error)
        except Exception:
            logger.exception("Не удалось запустить синхронизацию канала")
            return "Не удалось запустить синхронизацию канала."

        # Another request can start the same channel while the DB check is awaiting.
        if channel_id in self._sync_tasks:
            return already_running
        task = asyncio.create_task(
            observer.synchronize_channel(channel, from_message_id=from_message_id),
            name=f"sync-channel-{channel_id}",
        )
        self._sync_tasks[channel_id] = task
        task.add_done_callback(partial(self._on_sync_done, channel_id))
        return "Синхронизация запущена."

    def _on_sync_done(self, channel_id: int, task: asyncio.Task[None]) -> None:
        self._sync_tasks.pop(channel_id, None)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("%s: %s", task.get_name(), type(error).__name__)

    async def stop(self):
        await self.broker.stop()
