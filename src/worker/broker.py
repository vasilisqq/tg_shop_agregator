import asyncio
from functools import partial
from time import perf_counter

from faststream.rabbit import Channel, RabbitBroker, RabbitMessage
from pydantic import ValidationError
from telethon import TelegramClient
from telethon.utils import get_peer_id

from worker.exceptions import (
    AlreadySubscribedError,
    ChannelNotFoundError,
    NotAChannelError,
    SyncStartError,
    TelegramOperationError,
)
from worker.observability import (
    EventLogger,
    current_request_id,
    elapsed_ms,
    log_context,
    request_id,
)
from worker.observer import Observer
from worker.schemas.queue_schemas import QueueRequest
from worker.services.channel_service import ChannelService
from worker.services.telegram_client_service import TelegramClientService

log = EventLogger(__name__)


class Broker:
    def __init__(self, client: TelegramClient):
        from worker.config import settings

        self.client = client
        self.telegram_client = TelegramClientService(client)
        self.observer = Observer(self.telegram_client)
        self._sync_tasks: dict[int, asyncio.Task[None]] = {}
        self.broker = RabbitBroker(
            settings.rabbitmq_url,
            default_channel=Channel(prefetch_count=1, on_return_raises=True),
            timeout=10,
            logger=None,
        )

        self.broker.subscriber("queue")(self._on_message)

    async def start(self) -> None:
        try:
            await self.observer.start()
            log.info("rabbit.consumer", outcome="connecting")
            await self.broker.start()
        except BaseException:
            await self.observer.stop()
            raise
        log.info("rabbit.consumer", outcome="ready")

    async def is_connected(self) -> bool:
        return await self.broker.ping(timeout=0.5)

    async def _on_message(self, message: RabbitMessage) -> str:
        with log_context(request_id=request_id(message.correlation_id)):
            try:
                data = QueueRequest.model_validate_json(message.body)
            except ValidationError:
                log.warning(
                    "rabbit.command", outcome="rejected", reason="invalid_payload"
                )
                return "Некорректная команда"
            return await self._handle_command(data)

    async def _handle_command(self, data: QueueRequest) -> str:
        started = perf_counter()
        with log_context(request_id=current_request_id(), command=data.command):
            log.info(
                "rabbit.command", outcome="received", start_id=data.from_message_id
            )
            try:
                if data.command == "ping":
                    answer = await self.telegram_client.check_connection()
                    log.info(
                        "rabbit.command",
                        outcome="replied",
                        elapsed_ms=elapsed_ms(started),
                    )
                    return answer
                if not data.entity:
                    log.info(
                        "rabbit.command", outcome="rejected", reason="missing_channel"
                    )
                    return "Не указан канал"
                if data.command == "sync":
                    return await self._start_sync(data.entity, data.from_message_id)
                return await self._change_subscription(
                    data.command, data.entity, started
                )
            except (
                ChannelNotFoundError,
                NotAChannelError,
                AlreadySubscribedError,
                TelegramOperationError,
            ) as error:
                log.info(
                    "rabbit.command",
                    outcome="rejected",
                    reason=type(error).__name__,
                    elapsed_ms=elapsed_ms(started),
                )
                return str(error)
            except asyncio.CancelledError:
                log.info(
                    "rabbit.command",
                    outcome="cancelled",
                    elapsed_ms=elapsed_ms(started),
                )
                raise
            except Exception as error:  # noqa: BLE001 - return a safe RPC error without logging the body
                log.error(
                    "rabbit.command",
                    outcome="failed",
                    error_type=type(error).__name__,
                    elapsed_ms=elapsed_ms(started),
                )
                if data.command == "sync":
                    return "Не удалось запустить синхронизацию канала."
                return "Неизвестная ошибка"

    async def _change_subscription(
        self, command: str, entity: str, started: float
    ) -> str:
        from worker.db import get_db

        joining = command == "join"
        with log_context(db_operation="channel.join" if joining else "channel.leave"):
            async with get_db() as session:
                service = ChannelService(session, self.telegram_client)
                channel = await (
                    service.join_channel(entity)
                    if joining
                    else service.leave_channel(entity)
                )
        channel_id = get_peer_id(channel)
        with log_context(channel_id=channel_id):
            if not joining:
                if (task := self._sync_tasks.get(channel_id)) is not None:
                    task.cancel()
                await self.observer.stop_channel(channel_id)
                if task is not None:
                    await asyncio.gather(task, return_exceptions=True)
            log.info(
                "rabbit.command", outcome="committed", elapsed_ms=elapsed_ms(started)
            )
        return "Воркер успешно подписался" if joining else "воркер отписался от канала"

    async def _start_sync(self, entity: str, from_message_id: int | None) -> str:
        already_running = "Синхронизация этого канала уже запущена."
        channel = await self.telegram_client.get_channel(entity)
        channel_id = get_peer_id(channel)
        started = perf_counter()
        with log_context(channel_id=channel_id):
            if channel_id in self._sync_tasks:
                log.info(
                    "rabbit.command", outcome="skipped", reason="sync_already_running"
                )
                return already_running
            try:
                await self.observer.get_sync_offset(channel_id, from_message_id)
            except SyncStartError as error:
                log.info(
                    "rabbit.command",
                    outcome="rejected",
                    reason="sync_start",
                    elapsed_ms=elapsed_ms(started),
                )
                return str(error)

            # Another request can start the same channel while the DB check is awaiting.
            if channel_id in self._sync_tasks:
                log.info(
                    "rabbit.command", outcome="skipped", reason="sync_already_running"
                )
                return already_running
            task = asyncio.create_task(
                self.observer.synchronize_channel(
                    channel, from_message_id=from_message_id
                ),
                name=f"sync-channel-{channel_id}",
            )
            self._sync_tasks[channel_id] = task
            # Task and callback both inherit the bot's correlation ID; the RPC doesn't wait for import.
            task.add_done_callback(
                partial(self._on_sync_done, channel_id, perf_counter())
            )
            log.info(
                "rabbit.command", outcome="accepted", elapsed_ms=elapsed_ms(started)
            )
            return "Синхронизация запущена."

    def _on_sync_done(
        self, channel_id: int, started: float, task: asyncio.Task[None]
    ) -> None:
        self._sync_tasks.pop(channel_id, None)
        if task.cancelled():
            log.info(
                "rabbit.sync_task", outcome="cancelled", elapsed_ms=elapsed_ms(started)
            )
        elif (error := task.exception()) is not None:
            log.error(
                "rabbit.sync_task",
                outcome="failed",
                error_type=type(error).__name__,
                elapsed_ms=elapsed_ms(started),
            )
        else:
            log.info(
                "rabbit.sync_task", outcome="completed", elapsed_ms=elapsed_ms(started)
            )

    async def stop(self) -> None:
        log.info(
            "rabbit.consumer", outcome="stopping", sync_tasks=len(self._sync_tasks)
        )
        try:
            await self.broker.stop()
        finally:
            tasks = list(self._sync_tasks.values())
            for task in tasks:
                task.cancel()
            await self.observer.stop()
            await asyncio.gather(*tasks, return_exceptions=True)
        log.info("rabbit.consumer", outcome="stopped")
