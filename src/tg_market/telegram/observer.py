import asyncio
import json
import logging
from collections.abc import Callable

from telethon import errors, events, types, utils

from tg_market.services import ChannelService, MessageService
from tg_market.telegram.post import start_thread, queue_put, queue_posts
from tg_market.telegram.records import ObservedEvent, deletion, snapshot, utcnow

logger = logging.getLogger(__name__)


async def telegram_call(operation: Callable, *args, **kwargs):
    """Long FLOOD_WAITs are awaited too; cancellation still stops the command."""
    while True:
        try:
            return await operation(*args, **kwargs)
        except errors.FloodWaitError as exc:
            logger.warning("Telegram просит подождать %s с", exc.seconds)
            await asyncio.sleep(exc.seconds)


class Observer:
    def __init__(
        self, client, channels: list, *,
        channel_service: ChannelService, message_service: MessageService,
    ):
        self.client = client
        self.channel_service = channel_service
        self.message_service = message_service
        self.channels = {utils.get_peer_id(channel): channel for channel in channels}
        self.failure = None

    async def register_channels(self) -> None:
        for channel_id, channel in self.channels.items():
            await self.channel_service.register(channel_id, channel.title, channel.username)

    async def capture(self, item: ObservedEvent):
        result = await self.message_service.ingest(item)
        if result.applied and result.reason != "refreshed":
            if item.kind == "message_deleted":
                logger.info("DELETE %s/%s [%s]", item.channel_id, item.message_id, item.origin)
            else:
                text = " ".join(item.payload["text"].split())[:160]
                logger.info(
                    "%s %s/%s %s", item.origin.upper(), item.channel_id, item.message_id, text
                )
        elif result.needs_reconcile:
            logger.warning(
                "Нужна сверка %s/%s: %s", item.channel_id, item.message_id, result.reason
            )
        return result

    async def on_update(self, update) -> None:
        try:
            await self._on_update(update)
        except Exception as exc:
            # Telethon normally logs callback failures and continues. A failed durable
            # write must instead terminate our observer and leave recovery for restart.
            if self.failure is not None and not self.failure.done():
                self.failure.set_result(exc)
            else:
                raise

    async def _on_update(self, update) -> None:
        if isinstance(update, types.UpdateDeleteChannelMessages):
            channel_id = utils.get_peer_id(types.PeerChannel(update.channel_id))
            if channel_id not in self.channels:
                return
            raw = json.loads(update.to_json())
            for message_id in update.messages:
                await self.capture(deletion(channel_id, message_id, origin="live_delete",
                                            pts=update.pts, raw=raw))
        elif isinstance(update, (types.UpdateNewChannelMessage, types.UpdateEditChannelMessage)):
            message = update.message
            if not isinstance(message, types.Message) or not isinstance(
                message.peer_id, types.PeerChannel
            ):
                return
            channel_id = utils.get_peer_id(message.peer_id)
            if channel_id not in self.channels:
                return
            channel = self.channels[channel_id]
            origin = (
                "live_edit" if isinstance(update, types.UpdateEditChannelMessage) else "live_new"
            )
            result = await self.capture(snapshot(message, channel, origin=origin, pts=update.pts))
            if result.needs_reconcile:
                await self.reconcile_ids(channel, [message.id])

    async def synchronize_latest(self, channel) -> Post | None:
        """Прочитать и сохранить последнюю публикацию, вернув единый объект Post."""
        channel_id = utils.get_peer_id(channel)
        # self.channels[channel_id] = channel
        # сохранение в бд канала
        await self.channel_service.register(channel_id, channel.title, channel.username)
        logger.info("Синхронизация канала %s: чтение последней публикации", channel_id)

        post = await self._read_latest_publication(channel)
        if post is None:
            logger.info("В канале %s нет публикаций для разбора", channel_id)
            return None
        logger.info(
            "Последняя публикация канала %s обработана: сообщений %s, фотографий %s",
            post.channel_id, post.message_len, len(post.photos),
        )
        # Граница полной истории обновляется только в synchronize().
        return post

    async def _read_latest_publication(self, channel) -> Post | None:
        """Прочитать одиночное сообщение или альбом и собрать объект Post."""
        items = []
        grouped_id = None
        offset_id = 0
        last_message_id = 0
        while True:
            started = utcnow()
            batch = await telegram_call(
                self.client.get_messages, channel, limit=1, offset_id=offset_id,
            )
            if not batch:
                break
            message = batch[0]
            if not isinstance(
                message, (types.Message, types.MessageService, types.MessageEmpty)
            ):
                raise RuntimeError("Telegram вернул неподдержанный тип сообщения")
            if message.id <= 0 or (offset_id and message.id >= offset_id):
                raise RuntimeError(
                    "Telegram вернул сообщение за пределами запрошенного диапазона"
                )
            offset_id = message.id
            if not isinstance(message, types.Message):
                continue
            if message.id == 1:
                break
            # Следующий обычный пост с другой группой — граница последнего альбома.
            if items and message.grouped_id != grouped_id:
                last_message_id = message.id
                return Post.from_messages(items)
            grouped_id = message.grouped_id
            if message.edit_date and message.edit_date > started:
                items = []
                started = utcnow()
                offset_id = last_message_id
                grouped_id = None
            # items.append(snapshot(message, channel, origin="latest", read_started_at=started))
            items.append(message)
            if grouped_id is None:
                last_message_id = message.id
                return Post.from_messages(items)
        return Post.from_messages(items) if items else None

    async def history(self, channel, *, limit: int | None, min_id: int = 0,
                      max_id: int = 0) -> None:
        remaining = limit
        offset_id = 0
        while remaining is None or remaining > 0:
            started = utcnow()
            batch = await telegram_call(
                self.client.get_messages, channel,
                limit=min(100, remaining) if remaining is not None else 100,
                offset_id=offset_id, min_id=min_id, max_id=max_id,
            )
            if not batch:
                break
            if any(
                message.id <= min_id
                or (max_id and message.id >= max_id)
                or (offset_id and message.id >= offset_id)
                for message in batch
            ):
                raise RuntimeError("Telegram вернул историю за пределами запрошенного диапазона")
            for message in batch:
                if isinstance(message, types.Message):
                    await self.capture(snapshot(message, channel, origin="history",
                                                read_started_at=started))
            offset_id = min(message.id for message in batch)
            if remaining is not None:
                remaining -= len(batch)

    async def reconcile_ids(self, channel, ids: list[int]) -> None:
        channel_id = utils.get_peer_id(channel)
        pending = ids
        for _attempt in range(3):
            retry = []
            for offset in range(0, len(pending), 100):
                batch_ids = pending[offset:offset + 100]
                started = utcnow()
                batch = await telegram_call(self.client.get_messages, channel, ids=batch_ids)
                if len(batch) != len(batch_ids):
                    raise RuntimeError("Telegram вернул неполный ответ сверки")
                # Validate the entire batch before applying any deletion from it.
                items = []
                for message_id, message in zip(batch_ids, batch, strict=True):
                    if message is not None and message.id != message_id:
                        raise RuntimeError("Порядок ID в ответе сверки не совпадает с запросом")
                    if message is None or isinstance(message, types.MessageEmpty):
                        items.append(deletion(
                            channel_id, message_id, origin="reconcile", read_started_at=started
                        ))
                    elif isinstance(message, types.Message):
                        items.append(snapshot(
                            message, channel, origin="reconcile", read_started_at=started
                        ))
                    else:
                        raise RuntimeError(
                            f"Неподдержанный результат сверки {channel_id}/{message_id}"
                        )
                for item in items:
                    result = await self.capture(item)
                    if result.needs_reconcile:
                        retry.append(item.message_id)
            if not retry:
                return
            pending = retry
        raise RuntimeError("Сообщения менялись во время сверки; перезапусти наблюдатель")

    async def synchronize(self, channel, *, initial_limit: int) -> None:
        channel_id = utils.get_peer_id(channel)
        # Refresh access and metadata. A failed request must not be treated as deletion.
        current = await telegram_call(self.client.get_entity, channel)
        self.channels[channel_id] = current
        await self.channel_service.register(channel_id, current.title, current.username)
        head = await telegram_call(self.client.get_messages, current, limit=1)
        head_id = head[0].id if head else 0
        previous = await self.channel_service.watermark(channel_id)
        if previous is None:
            await self.history(current, limit=initial_limit, max_id=head_id + 1)
        elif head_id > previous:
            # Read the whole missed interval, not just the newest N messages.
            await self.history(current, limit=None, min_id=previous, max_id=head_id + 1)
        await self.reconcile_ids(current, await self.message_service.active_ids(channel_id))
        await self.channel_service.mark_synced(channel_id, head_id)
        logger.info(
            "Сверка завершена: %s, граница истории %s", current.title, max(head_id, previous or 0)
        )

    async def _sync_loop(self, initial_limit: int, interval: int) -> None:
        while True:
            for channel in list(self.channels.values()):
                try:
                    await self.synchronize(channel, initial_limit=initial_limit)
                except (errors.ChannelPrivateError, errors.ChannelInvalidError):
                    logger.error(
                        "Нет доступа к каналу %s; сохраненные сообщения оставлены", channel.id
                    )
            logger.info("Наблюдение активно. Для остановки нажми Ctrl+C.")
            if not interval:
                await asyncio.Future()
            await asyncio.sleep(interval)

    async def run(self, *, initial_limit: int, reconcile_interval: int) -> None:
        await self.register_channels()
        self.failure = asyncio.get_running_loop().create_future()
        builder = events.Raw(types=(
            types.UpdateNewChannelMessage, types.UpdateEditChannelMessage,
            types.UpdateDeleteChannelMessages,
        ))
        self.client.add_event_handler(self.on_update, builder)
        tasks = set()
        try:
            await self.client.set_receive_updates(True)
            await self.client.catch_up()
            tasks = {
                asyncio.create_task(self._sync_loop(initial_limit, reconcile_interval)),
                asyncio.create_task(self.client.run_until_disconnected()),
            }
            done, _pending = await asyncio.wait(
                tasks | {self.failure}, return_when=asyncio.FIRST_COMPLETED
            )
            if self.failure in done:
                raise self.failure.result()
            for task in done:
                task.result()
            raise ConnectionError("Соединение с Telegram закрыто; перезапусти наблюдатель")
        finally:
            self.client.remove_event_handler(self.on_update, builder)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self.failure.cancel()

    async def process_history(self, channel):
        items = []
        grouped_id = None

        async for message in client.iter_messages(channel, reverse=True):
            """Прочитать одиночное сообщение или альбом и собрать объект Post."""
            started = utcnow()
            if not isinstance(
                message, (types.Message, types.MessageService, types.MessageEmpty)
            ):
                raise RuntimeError("Telegram вернул неподдержанный тип сообщения")
            if not isinstance(message, types.Message) or message.id == 1:
                continue
            # Следующий обычный пост с другой группой — граница последнего альбома.
            if items and message.grouped_id != grouped_id:
                queue_put(items)
            grouped_id = message.grouped_id
            if message.edit_date and message.edit_date > started:
                #TODO перебор сообщений для медиа альбома
            # items.append(snapshot(message, channel, origin="latest", read_started_at=started))
            items.append(message)
            if grouped_id is None:
                last_message_id = message.id
                queue_put(items)
        queue_put(items)

    async def synchronize_history(self, channel):
        start_thread()
        await self.process_history(channel)
        queue_posts.join()
        #TODO через рабит отправка результата синхронизации


