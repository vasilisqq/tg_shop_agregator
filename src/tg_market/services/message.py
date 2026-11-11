from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.db.database import Database
from tg_market.db.models import Message, MessagePhoto
from tg_market.repositories import ChannelRepository, MessageRepository
from tg_market.schemas.message import Message as MessageData
from tg_market.schemas.types import as_utc


@dataclass(frozen=True)
class IngestResult:
    """Результат применения; needs_reconcile требует повторного чтения из Telegram."""

    applied: bool
    reason: str
    needs_reconcile: bool = False


class MessageService:
    """Хранить только актуальное состояние, проверяя порядок снимков и удалений."""

    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _same_content(row: Message, item: MessageData) -> bool:
        return (
            row.grouped_id, row.text, tuple(photo.id for photo in row.photos),
            row.reply_to_channel_id, row.reply_to_message_id, row.pricing_allowed,
        ) == (
            item.grouped_id, item.text, tuple(photo.id for photo in item.photos),
            item.reply_to_channel_id, item.reply_to_message_id, item.pricing_allowed,
        )

    @classmethod
    def _decision(cls, row: Message | None, item: MessageData) -> IngestResult:
        """Решить, можно ли заменить сохранённую версию входящим наблюдением."""
        if row is None:
            return IngestResult(True, "created")
        # Удаление окончательно: запоздалый снимок не должен восстановить Telegram-сообщение.
        if row.deleted:
            return IngestResult(False, "tombstone")
        source_at = as_utc(item.source_at) if item.source_at else None
        previous_source_at = as_utc(row.source_at) if row.source_at else None
        # пост точно такой же 
        same_content = cls._same_content(row, item)
        if (
            not item.deleted and same_content and source_at == previous_source_at
            and item.observed_at <= as_utc(row.observed_at)
            and (item.pts is None or (row.last_pts is not None and item.pts <= row.last_pts))
        ):
            return IngestResult(False, "duplicate")
        # Ответ RPC мог устареть ещё в пути, пока параллельно сохранялось другое наблюдение.
        if item.read_started_at and as_utc(row.observed_at) > as_utc(item.read_started_at):
            return IngestResult(False, "changed_during_read", True)
        if item.deleted:
            return IngestResult(True, "deleted")
        if source_at and previous_source_at and source_at < previous_source_at:
            return IngestResult(False, "older_source")
        # pts задаёт порядок live-обновлений канала; у снимков из истории этого счётчика нет.
        ordered_live = (
            item.origin.startswith("live") and item.pts is not None and row.last_pts is not None
        )
        if ordered_live and item.pts <= row.last_pts:
            return IngestResult(False, "older_pts")
        # Даты Telegram имеют точность до секунды. Разный контент с одинаковой датой
        # без надёжного порядка требует чтения текущего состояния.
        if (
            not same_content
            and source_at is not None and source_at == previous_source_at
            and item.read_started_at is None
            and not (ordered_live and row.last_origin.startswith("live"))
        ):
            return IngestResult(False, "ambiguous_order", True)
        reason = "refreshed" if same_content else "updated"
        return IngestResult(True, reason)

    async def ingest(self, item: MessageData) -> IngestResult:
        async with self.database.transaction() as session:
            # Блокировка существующего канала защищает и первое создание сообщения.
            await ChannelRepository(session).get(item.channel_id, for_update=True)
            return await self.ingest_in_session(session, item)

    async def ingest_in_session(self, session: AsyncSession, item: MessageData) -> IngestResult:
        """Применить снимок в транзакции вызывающего сервиса, в том числе целого альбома."""
        messages = MessageRepository(session)
        # получаю сущность сообщения
        row = await messages.get(item.channel_id, item.message_id, for_update=True)
        decision = self._decision(row, item)
        # получаю фото из поста, который хранится в базе данных
        existing = {photo.id: photo for photo in row.photos} if row is not None else {}
        if row is not None and not row.deleted:
            # Загрузка независима от версии текста и позиции фото. Даже запоздалый
            # снимок может заполнить URL оставшегося в текущей версии photo_id.
            for photo in item.photos:
                if photo.id in existing and photo.url is not None:
                    existing[photo.id].url = photo.url 
        # если решение не принято
        if not decision.applied:
            return decision
        if row is None:
            # создаем новый объект сообщения
            row = Message(
                channel_id=item.channel_id, message_id=item.message_id,
                deleted=False, text="", photos=[],
                last_origin=item.origin, observed_at=item.observed_at,
            )
            session.add(row)
        # сохраняем время получения поста
        row.observed_at = max(as_utc(row.observed_at), item.observed_at)
        row.last_pts = max(row.last_pts or 0, item.pts or 0) or None
        # если не равно обновить или чота
        if decision.reason != "refreshed" or item.read_started_at:
            # Даже одинаковый RPC-снимок закрывает возможность применить запоздалую
            # live-правку из той же секунды без новой сверки.
            row.last_origin = item.origin
        if item.deleted:
            # Исходные поля и связь с постом остаются доступны после удаления.
            row.deleted = True
        else:
            row.source_at = item.source_at
            row.published_at = item.published_at or row.published_at
            row.reply_to_channel_id = item.reply_to_channel_id
            row.reply_to_message_id = item.reply_to_message_id
            row.pricing_allowed = item.pricing_allowed
            row.grouped_id = item.grouped_id
            row.text = item.text
            photos = []
            for position, photo in enumerate(item.photos):
                stored = existing.get(photo.id)
                if stored is None:
                    stored = MessagePhoto(id=photo.id, url=photo.url)
                stored.position = position
                photos.append(stored)
            row.photos = photos
        return IngestResult(False, "unchanged") if decision.reason == "refreshed" else decision

    async def active_ids(self, channel_id: int) -> list[int]:
        async with self.database.session() as session:
            return await MessageRepository(session).active_ids(channel_id)

    async def list_messages(
        self, *, channel_id: int | None = None, limit: int = 20,
        include_deleted: bool = False,
    ) -> list[MessageData]:
        async with self.database.session() as session:
            rows = await MessageRepository(session).list_recent(
                channel_id=channel_id, limit=limit, include_deleted=include_deleted,
            )
            return [MessageData(
                channel_id=row.channel_id, message_id=row.message_id, grouped_id=row.grouped_id,
                deleted=row.deleted, source_at=row.source_at, observed_at=row.observed_at,
                published_at=row.published_at, reply_to_channel_id=row.reply_to_channel_id,
                reply_to_message_id=row.reply_to_message_id, pricing_allowed=row.pricing_allowed,
                text=row.text,
                photos=[{"id": photo.id, "url": photo.url} for photo in row.photos],
                origin=row.last_origin, pts=row.last_pts, channel_username=row.channel.username,
            ) for row in rows]
