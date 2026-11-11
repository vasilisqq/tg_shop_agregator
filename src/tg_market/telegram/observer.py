import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass

from telethon import errors, events, types, utils

from tg_market.parsing.admission import post_rejection_reason
from tg_market.schemas import HistorySyncResult, Message, PostData
from tg_market.services import ChannelService, PostService
from tg_market.services.post import PostChangedDuringRead
from tg_market.storage import S3Storage, photo_key
from tg_market.telegram.content import photo_resources
from tg_market.telegram.post import Post
from tg_market.telegram.records import deletion, snapshot, utcnow

logger = logging.getLogger(__name__)


@dataclass
class HistoryCursor:
    """Общая изменяемая позиция генератора и его потребителя, включая служебные ID."""

    last_message_id: int = 0


async def telegram_call(operation: Callable, *args, **kwargs):
    """Повторять RPC после FLOOD_WAIT; ожидание прерывается отменой задачи."""
    while True:
        try:
            return await operation(*args, **kwargs)
        except errors.FloodWaitError as exc:
            logger.warning("Telegram просит подождать %s с", exc.seconds)
            await asyncio.sleep(exc.seconds)


class Observer:
    """Организовать чтение Telegram и сохранение публикаций через сервисы."""

    def __init__(
        self, client, *,
        channel_service: ChannelService, post_service: PostService,
        photo_storage: S3Storage | None = None,
        post_filter: Callable[[PostData], str | None] | None = post_rejection_reason,
    ):
        self.client = client
        self.channel_service = channel_service
        self.post_service = post_service
        self.photo_storage = photo_storage
        self.post_filter = post_filter
        self.failure = None
        self._history_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._update_tasks: set[asyncio.Task] = set()

    async def _upload_photos(self, message: types.Message, item: Message) -> Message:
        """Подтвердить все S3-объекты до записи снимка, вне транзакции БД."""
        if self.photo_storage is None or not item.photos:
            return item
        resources = photo_resources(message)
        photos = []
        for metadata in item.photos:
            photo = resources[metadata.id]
            key = photo_key(item.channel_id, item.message_id, metadata.id)
            if not await self.photo_storage.exists(key):
                # У Photo бывает видеоверсия; download_media без thumb предпочитает её.
                # Передаём сам Photo: у web preview может быть ещё и отдельный document.
                sizes = [size for size in photo.sizes if isinstance(size, (
                    types.PhotoSize, types.PhotoSizeProgressive,
                    types.PhotoCachedSize, types.PhotoStrippedSize,
                ))]
                if not sizes:
                    raise RuntimeError(
                        f"Telegram не вернул размеры фотографии {key}",
                    )
                size = max(sizes, key=lambda size: getattr(size, "w", 0) * getattr(size, "h", 0))
                content = await telegram_call(
                    self.client.download_media, photo, file=bytes, thumb=size.type,
                )
                if not isinstance(content, bytes) or not content:
                    raise RuntimeError(f"Telegram не вернул фотографию {key}")
                await self.photo_storage.upload_photo(key, content)
                logger.info("Фотография сохранена в S3: %s", key)
            photos.append(metadata.model_copy(update={"url": self.photo_storage.public_url(key)}))
        return item.model_copy(update={"photos": tuple(photos)})

    async def _register_channel(self, channel) -> int:
        channel_id = utils.get_peer_id(channel)
        await self.channel_service.register(channel_id, channel.title, channel.username)
        return channel_id

    # обработка сообщения
    async def capture(self, item: Message, *, create_post: bool = False):
        result, post_id = await self.post_service.capture(item, create_post=create_post)
        if result.applied and result.reason != "refreshed":
            if item.deleted:
                logger.info(
                    "DELETE %s/%s [%s] post=%s",
                    item.channel_id, item.message_id, item.origin, post_id,
                )
            else:
                text = " ".join(item.text.split())[:160]
                logger.info(
                    "%s %s/%s post=%s %s",
                    item.origin.upper(), item.channel_id, item.message_id, post_id, text,
                )
        elif result.needs_reconcile:
            logger.warning(
                "Нужна сверка %s/%s: %s", item.channel_id, item.message_id, result.reason
            )
        return result

    # функция обработки колбеков
    async def _dispatch_update(self, update) -> None:
        # Поздний callback после остановки уже не должен обращаться к БД или S3.
        if self.failure is None or self.failure.done():
            return
        # создается фоновая задача для обработки
        task = asyncio.create_task(self.on_update(update), name="telegram-update")
        self._update_tasks.add(task)
        try:
            await task
        finally:
            self._update_tasks.discard(task)

    async def on_update(self, update) -> None:
        try:
            await self._on_update(update)
        except Exception as exc:
            # Telethon обычно только пишет ошибки обработчика в лог. Ошибка записи должна
            # остановить наблюдатель, чтобы при перезапуске снова выполнить сверку.
            if self.failure is not None and not self.failure.done():
                self.failure.set_result(exc)
            else:
                raise

    async def _on_update(self, update) -> None:
        # если сообщение удалено
        if isinstance(update, types.UpdateDeleteChannelMessages):
            # получаем id канала с -
            channel_id = utils.get_peer_id(types.PeerChannel(update.channel_id))
            # получаю сущность канала
            if await self.channel_service.get(channel_id) is None:
                return
            # цикл по удаленным сообщениям
            for message_id in update.messages:
                # получаю сущность удаляемого сообщения (зачем?)
                await self.capture(deletion(channel_id, message_id, origin="live_delete",
                                            pts=update.pts))
        elif isinstance(update, (types.UpdateNewChannelMessage, types.UpdateEditChannelMessage)):
            message = update.message
            if not isinstance(message, types.Message) or not isinstance(
                message.peer_id, types.PeerChannel
            ):
                return
            channel_id = utils.get_peer_id(message.peer_id)
            # БД определяет состав каналов и метаданные на момент обработки обновления.
            channel = await self.channel_service.get(channel_id)
            if channel is None:
                return
            origin = (
                "live_edit" if isinstance(update, types.UpdateEditChannelMessage) else "live_new"
            )
            item = snapshot(message, channel, origin=origin, pts=update.pts)
            await self._capture_message(message, item)

    async def _capture_message(self, message: types.Message, item: Message) -> None:
        if self.post_filter is not None and not await self.post_service.has_post(
            item.channel_id, item.message_id, item.grouped_id,
        ):
            # Отклонённые источники не сохраняются, поэтому перед первым приёмом
            # перечитываем Telegram: запоздалое событие не вернёт старую цену/рекламу.
            await self._store_publication(item.channel_id, Post.from_snapshots([item]))
        else:
            result = await self.capture(
                await self._upload_photos(message, item), create_post=True,
            )
            if result.needs_reconcile:
                await self.reconcile_ids(item.channel_id, [message.id])

    async def synchronize_latest(self, channel) -> PostData | None:
        """Прочитать и сохранить последнюю публикацию, вернув принятые данные."""
        channel_id = await self._register_channel(channel)
        logger.info("Синхронизация канала %s: чтение последней публикации", channel_id)

        post = await self._read_latest_publication(channel)
        if post is not None:
            post = await self._store_publication(channel, post)
        if post is None:
            logger.info("В канале %s нет публикаций для разбора", channel_id)
            return None
        logger.info(
            "Последняя публикация канала %s обработана: сообщений %s, фотографий %s",
            post.channel_id, post.message_len, len(post.photos),
        )
        return post

    async def _read_latest_publication(self, channel) -> Post | None:
        """Прочитать одиночное сообщение или альбом и собрать объект Post."""
        items = []
        grouped_id = None
        offset_id = 0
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
            # Следующий обычный пост с другой группой — граница последнего альбома.
            if items and message.grouped_id != grouped_id:
                break
            grouped_id = message.grouped_id
            items.append(snapshot(message, channel, origin="latest", read_started_at=started))
            if grouped_id is None:
                break
        return Post.from_snapshots(items) if items else None

    async def _read_ids(
        self, channel, ids: Sequence[int], *, post: Post | None = None,
        upload_photos: bool = True,
    ) -> list[Message]:
        """Проверить весь ответ Telegram до применения снимков и удалений."""
        channel_id = utils.get_peer_id(channel)
        metadata = await self.channel_service.get(channel_id)
        if metadata is None:
            raise ValueError(f"Канал {channel_id} ещё не зарегистрирован")
        # В RPC передаём сущность Telegram или peer ID; строка БД нужна только для метаданных.
        # Общая граница чтения помогает сервису выявить гонку с live-обновлениями.
        started = utcnow()
        batch = await telegram_call(self.client.get_messages, channel, ids=list(ids))
        # Короткий ответ не подтверждает удаление: каждый ID должен иметь свою позицию.
        if len(batch) != len(ids):
            raise RuntimeError("Telegram вернул неполный ответ сверки")
        items = []
        for message_id, message in zip(ids, batch, strict=True):
            if message is not None and message.id != message_id:
                raise RuntimeError("Порядок ID в ответе сверки не совпадает с запросом")
            if (
                isinstance(message, types.MessageEmpty) and message.peer_id is not None
                and utils.get_peer_id(message.peer_id) != channel_id
            ):
                raise RuntimeError("Peer пустого сообщения не совпадает с выбранным каналом")
            if message is None or isinstance(message, types.MessageEmpty):
                items.append(deletion(
                    channel_id, message_id, origin="reconcile", read_started_at=started,
                ))
            elif isinstance(message, types.Message):
                if post is not None:
                    if message.grouped_id != post.grouped_id:
                        raise RuntimeError("Telegram изменил принадлежность сообщения альбому")
                    if message.edit_date and message.edit_date > started:
                        raise PostChangedDuringRead("Альбом редактировался во время сверки")
                items.append(snapshot(
                    message, metadata, origin=post.snapshots[0].origin if post else "reconcile",
                    read_started_at=started,
                ))
                if (
                    self.post_filter is not None and message.rich_message is None
                    and isinstance(message.media, types.MessageMediaWebPage)
                ):
                    # Картинка превью ссылки не является приложенной фотографией лота.
                    items[-1] = items[-1].model_copy(update={"photos": ()})
            else:
                raise RuntimeError("Telegram вернул неподдержанный тип сообщения при сверке")
        if not upload_photos:
            return items
        # Ценовые события сохраняют текст/метаданные, не требуют фотографии товара.
        if post is not None and await self.post_service.is_pricing_publication(items):
            return items
        # Фильтр смотрит на все подписи альбома до скачивания и загрузки фотографий.
        if post is not None and self.post_filter is not None:
            active = [item for item in items if not item.deleted]
            reason = self.post_filter(Post.from_snapshots(active)) if active else "deleted"
            if reason is not None and not await self.post_service.has_post(
                post.channel_id, post.last_message_id, post.grouped_id,
            ):
                logger.info("SKIP %s/%s: %s", post.channel_id, post.message_ids, reason)
                return items
        # Сначала проверяем полный ответ, затем загружаем медиа выбранных сообщений.
        for index, (message, item) in enumerate(zip(batch, items, strict=True)):
            if not item.deleted and not (
                post is None and await self.post_service.is_pricing_publication([item])
            ):
                items[index] = await self._upload_photos(message, item)
        return items

    async def _store_publication(
        self, channel, post: Post, *, reply_ancestors: tuple[int, ...] = (),
    ) -> PostData | None:
        """Сверить выбранные ID перед записью, повторяя чтение при конкурентной правке."""
        if (
            self.post_filter is not None and post.grouped_id is not None
            and not await self.post_service.has_post(
                post.channel_id, post.last_message_id, post.grouped_id,
            )
        ):
            post = await self._complete_album(channel, post)
        for _attempt in range(3):
            try:
                # Пока альбом собирался или ждал в очереди, ранние части могли изменить/удалить.
                observations = await self._read_ids(channel, post.message_ids, post=post)
                saved = await self.post_service.save(
                    post, observations=observations, post_filter=self.post_filter,
                )
                await self._ensure_price_target(channel, post, reply_ancestors)
                return saved
            except PostChangedDuringRead:
                logger.info("Повторная сверка публикации %s/%s", post.channel_id, post.message_ids)
        raise RuntimeError("Публикация менялась во время сверки; повтори синхронизацию")

    async def _ensure_price_target(
        self, channel, post: Post, ancestors: tuple[int, ...] = (),
    ) -> None:
        target = await self.post_service.unresolved_price_target(
            post.channel_id, post.message_ids[0], post.grouped_id,
        )
        if target is None or target in (*ancestors, *post.message_ids) or len(ancestors) >= 10:
            return
        # Ответ может ссылаться на оригинал за пределами начального окна истории.
        items = await self._read_ids(channel, [target], upload_photos=False)
        if items[0].deleted:
            await self.capture(items[0])
            return
        await self._store_publication(
            channel, Post.from_snapshots(items), reply_ancestors=(*ancestors, post.message_ids[0]),
        )

    async def _complete_album(self, channel, post: Post) -> Post:
        """Дочитать соседей live-части или альбома, пересекающего контрольную точку."""
        metadata = await self.channel_service.get(post.channel_id)
        if metadata is None:
            raise ValueError(f"Канал {post.channel_id} ещё не зарегистрирован")
        items = {item.message_id: item for item in post.snapshots}
        for reverse, boundary in ((False, min(items)), (True, max(items))):
            while True:
                started = utcnow()
                try:
                    async for message in self.client.iter_messages(
                        channel, reverse=reverse,
                        **{"min_id" if reverse else "max_id": boundary},
                    ):
                        if not isinstance(
                            message, (types.Message, types.MessageService, types.MessageEmpty),
                        ):
                            raise RuntimeError("Telegram вернул неподдержанный тип сообщения")
                        if (reverse and message.id <= boundary) or (
                            not reverse and message.id >= boundary
                        ):
                            raise RuntimeError("Telegram вернул альбом с нарушением порядка ID")
                        boundary = message.id
                        if not isinstance(message, types.Message):
                            continue
                        if message.grouped_id != post.grouped_id:
                            break
                        items[message.id] = snapshot(
                            message, metadata, origin=post.snapshots[0].origin,
                            read_started_at=started,
                        )
                    break
                except errors.FloodWaitError as exc:
                    logger.warning("Telegram просит подождать %s с", exc.seconds)
                    await asyncio.sleep(exc.seconds)
        return Post.from_snapshots(list(items.values()))

    async def history(self, channel, *, limit: int | None, min_id: int = 0,
                      max_id: int = 0) -> None:
        """Применить снимки диапазона по одному, от новых сообщений к старым."""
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
                    item = snapshot(message, channel, origin="history", read_started_at=started)
                    if self.post_filter is None:
                        await self.capture(await self._upload_photos(message, item))
                    else:
                        await self._capture_message(message, item)
            offset_id = min(message.id for message in batch)
            if remaining is not None:
                remaining -= len(batch)

    async def reconcile_ids(self, channel, ids: list[int]) -> None:
        """Перечитать известные ID; при гонке повторить только спорные сообщения."""
        pending = ids
        for _attempt in range(3):
            retry = []
            for offset in range(0, len(pending), 100):
                items = await self._read_ids(channel, pending[offset:offset + 100])
                for item in items:
                    result = await self.capture(item)
                    if result.needs_reconcile:
                        retry.append(item.message_id)
            if not retry:
                return
            pending = retry
        raise RuntimeError("Сообщения менялись во время сверки; перезапусти наблюдатель")

    async def synchronize(self, channel, *, initial_limit: int) -> None:
        """Дочитать пропущенный диапазон и сверить ранее известные сообщения."""
        # Сначала проверяем доступ: ошибка запроса к каналу не означает удаление его сообщений.
        current = await telegram_call(self.client.get_entity, channel)
        channel_id = await self._register_channel(current)
        head = await telegram_call(self.client.get_messages, current, limit=1)
        head_id = head[0].id if head else 0
        previous = await self.channel_service.watermark(channel_id)
        if previous is None:
            await self.history(current, limit=initial_limit, max_id=head_id + 1)
        elif head_id > previous:
            # После первой синхронизации дочитываем весь интервал с сохранённой границы.
            await self.history(current, limit=None, min_id=previous, max_id=head_id + 1)
        await self.reconcile_ids(current, await self.post_service.messages.active_ids(channel_id))
        await self.channel_service.mark_synced(channel_id, head_id)
        logger.info(
            "Сверка завершена: %s, граница истории %s", current.title, max(head_id, previous or 0)
        )

    async def _sync_loop(self, initial_limit: int, interval: int) -> None:
        while True:
            # Каждый проход видит каналы, зарегистрированные в том числе другим процессом.
            for channel_id in await self.channel_service.list_ids():
                try:
                    await self.synchronize(channel_id, initial_limit=initial_limit)
                except (errors.ChannelPrivateError, errors.ChannelInvalidError):
                    logger.error(
                        "Нет доступа к каналу %s; сохраненные сообщения оставлены", channel_id
                    )
            logger.info("Наблюдение активно. Для остановки нажми Ctrl+C.")
            if not interval:
                await asyncio.Future()
            await asyncio.sleep(interval)

    async def run(self) -> None:
        """Принимать новые посты, правки и удаления одновременно с начальной сверкой."""
        if self.failure is not None:
            raise RuntimeError("Наблюдатель уже запущен")
        self.failure = asyncio.get_running_loop().create_future()
        # подписка на колбеки
        builder = events.Raw(types=(
            types.UpdateNewChannelMessage, types.UpdateEditChannelMessage,
            types.UpdateDeleteChannelMessages,
        ))
        # Обработчик регистрируется до включения приёма и догоняющего чтения обновлений.
        self.client.add_event_handler(self._dispatch_update, builder)

        async def start() -> None:
            await self.client.set_receive_updates(True)
            await self.client.catch_up()
            logger.info("Обработчики Telegram активны: новые посты, правки и удаления")
            await self.synchronize_registered()

        synchronization = None
        disconnected = None
        try:
            synchronization = asyncio.create_task(start(), name="startup-sync")
            disconnected = self.client.disconnected
            pending = {synchronization, disconnected, self.failure}
            while True:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if self.failure in done:
                    raise self.failure.result()
                if synchronization in done:
                    synchronization.result()
                if disconnected in done:
                    disconnected.result()
                    raise RuntimeError("Telegram-сессия отключилась")
        finally:
            self.failure.cancel()
            self.client.remove_event_handler(self._dispatch_update, builder)
            tasks = list(self._update_tasks)
            if synchronization is not None:
                tasks.append(synchronization)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if disconnected is not None:
                disconnected.cancel()
            try:
                await self.client.set_receive_updates(False)
            finally:
                self.failure = None

    async def process_history(
        self, channel, *, cursor: HistoryCursor | None = None,
    ) -> AsyncIterator[Post]:
        """Читать до текущего конца истории от старых сообщений к новым, собирая публикации."""
        # Буфер альбома и позиция обхода живут дольше итератора: после FLOOD_WAIT
        # продолжим с последнего ID, сохранив части альбома с предыдущих страниц.
        items = []
        grouped_id = None
        if cursor is None:
            cursor = HistoryCursor()
        while True:
            started = utcnow()
            try:
                async for message in self.client.iter_messages(
                    channel, reverse=True, min_id=cursor.last_message_id,
                ):
                    if not isinstance(
                        message, (types.Message, types.MessageService, types.MessageEmpty),
                    ):
                        raise RuntimeError("Telegram вернул неподдержанный тип сообщения")
                    if message.id <= cursor.last_message_id:
                        raise RuntimeError("Telegram вернул историю с нарушением порядка ID")
                    cursor.last_message_id = message.id
                    if not isinstance(message, types.Message):
                        continue
                    if items and message.grouped_id != grouped_id:
                        yield Post.from_snapshots(items)
                        items = []
                    grouped_id = message.grouped_id
                    items.append(snapshot(
                        message, channel, origin="history", read_started_at=started,
                    ))
                    if grouped_id is None:
                        yield Post.from_snapshots(items)
                        items = []
            except errors.FloodWaitError as exc:
                logger.warning("Telegram просит подождать %s с", exc.seconds)
                await asyncio.sleep(exc.seconds)
                continue
            break
        if items:
            yield Post.from_snapshots(items)

    async def synchronize_registered(self) -> None:
        """При запуске восстановить пропуски и проверить посты всех зарегистрированных каналов."""
        channel_ids = await self.channel_service.list_ids()
        logger.info("Синхронизация при запуске: каналов %s", len(channel_ids))
        synchronized = 0
        for channel_id in channel_ids:
            try:
                try:
                    channel = await telegram_call(self.client.get_entity, channel_id)
                except ValueError:
                    logger.error(
                        "Канал %s не найден в Telegram-сессии; повтори /join для этого канала",
                        channel_id,
                    )
                    continue
                if isinstance(channel, types.ChannelForbidden):
                    logger.error("Канал %s недоступен: синхронизация пропущена", channel_id)
                    continue
                if (
                    not isinstance(channel, types.Channel)
                    or utils.get_peer_id(channel) != channel_id
                ):
                    raise RuntimeError("Telegram вернул неверный канал при синхронизации")
                await self.synchronize_history(channel, resume=True)
            except (
                errors.ChannelPrivateError, errors.ChannelInvalidError,
                errors.UserBannedInChannelError,
            ):
                logger.error("Канал %s недоступен: синхронизация пропущена", channel_id)
            except Exception as exc:
                logger.error(
                    "Синхронизация при запуске прервана: канал %s, %s",
                    channel_id, type(exc).__name__,
                )
                raise
            else:
                synchronized += 1
        logger.info(
            "Синхронизация при запуске завершена: %s из %s каналов",
            synchronized, len(channel_ids),
        )

    async def synchronize_initial_history(self, channel) -> HistorySyncResult | None:
        """Завершить первое подключение; None — история уже была успешно сохранена."""
        channel_id = utils.get_peer_id(channel)
        if await self.channel_service.watermark(channel_id) is None:
            async with self._history_locks[channel_id]:
                # За время ожидания первый /join или начальная сверка могли завершиться.
                if await self.channel_service.watermark(channel_id) is None:
                    return await self._synchronize_history(channel, resume=False)
        # Для завершённого подключения достаточно обновить метаданные, даже во время сверки.
        await self._register_channel(channel)
        return None

    async def synchronize_history(self, channel, *, resume: bool = False) -> HistorySyncResult:
        """Сохранить историю целиком или с контрольной точки и сверить известные сообщения."""
        # Автосинхронизация и /join могут прийти одновременно. Один канал читается по очереди.
        async with self._history_locks[utils.get_peer_id(channel)]:
            return await self._synchronize_history(channel, resume=resume)

    async def _synchronize_history(self, channel, *, resume: bool) -> HistorySyncResult:
        channel_id = await self._register_channel(channel)
        previous = await self.channel_service.watermark(channel_id)
        # int при присваивании внутри генератора не обновит переменную вызывающей функции.
        cursor = HistoryCursor(last_message_id=(previous or 0) if resume else 0)
        logger.info(
            "Синхронизация истории канала %s: после сообщения %s",
            channel_id, cursor.last_message_id,
        )
        # Ограниченная очередь тормозит чтение, если сохранение не успевает за Telegram.
        queue: asyncio.Queue[Post | None] = asyncio.Queue(maxsize=5)

        async def produce() -> None:
            reconciled = False
            while True:
                previous_id = cursor.last_message_id
                # aclosing вызывает await history.aclose() при выходе, в том числе при отмене
                # задачи, ожидающей свободного места в queue.put().
                async with aclosing(self.process_history(channel, cursor=cursor)) as history:
                    async for post in history:
                        await queue.put(post)
                # После записи дочитываем сообщения, появившиеся за время обработки очереди.
                await queue.join()
                if not reconciled:
                    # Удалённых старых ID уже нет в истории: проверяем их отдельным запросом.
                    await self.reconcile_ids(
                        channel, await self.post_service.messages.active_ids(channel_id),
                    )
                    reconciled = True
                elif cursor.last_message_id == previous_id:
                    break
            # Сигнал конца идёт за последним постом: потребитель сначала завершит все записи.
            await queue.put(None)

        async def consume() -> None:
            while True:
                post = await queue.get()
                try:
                    if post is None:
                        return
                    await self._store_publication(channel, post)
                finally:
                    queue.task_done()

        producer = asyncio.create_task(produce(), name=f"history-reader:{channel_id}")
        consumer = asyncio.create_task(consume(), name=f"history-writer:{channel_id}")
        tasks = (producer, consumer)
        try:
            await asyncio.gather(*tasks)
        finally:
            # Ошибка сохранения отменяет и чтение, даже если очередь уже заполнена.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        posts_count, messages_count = await self.post_service.counts(channel_id)
        # Контрольную точку продвигаем лишь после всех записей и финальной сверки.
        await self.channel_service.mark_synced(channel_id, cursor.last_message_id)
        watermark = max(cursor.last_message_id, previous or 0)
        result = HistorySyncResult(
            channel_id=channel_id, posts_count=posts_count, messages_count=messages_count,
            last_message_id=watermark,
        )
        logger.info(
            "История канала %s сохранена: публикаций %s, сообщений %s, граница %s",
            channel_id, posts_count, messages_count, watermark,
        )
        return result
