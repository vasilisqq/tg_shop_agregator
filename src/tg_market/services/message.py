from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.db.database import Database
from tg_market.db.models import Event, Message
from tg_market.repositories import EventRepository, MessageRepository
from tg_market.schemas.types import as_utc

if TYPE_CHECKING:
    from tg_market.telegram.records import ObservedEvent


@dataclass(frozen=True)
class IngestResult:
    """Результат применения; needs_reconcile требует повторного чтения из Telegram."""

    applied: bool
    reason: str
    needs_reconcile: bool = False


class MessageService:
    """Применять события к сообщениям и вести журнал в одной транзакции."""

    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _decision(row: Message | None, item: "ObservedEvent") -> IngestResult:
        """Решить, можно ли заменить сохранённую версию входящим наблюдением."""
        if row is None:
            return IngestResult(True, "created")
        # Удаление окончательно: запоздалый снимок не должен восстановить Telegram-сообщение.
        if row.deleted:
            return IngestResult(False, "tombstone")
        # Ответ RPC мог устареть ещё в пути, пока параллельно сохранялось другое наблюдение.
        if item.read_started_at and as_utc(row.observed_at) > as_utc(item.read_started_at):
            return IngestResult(False, "changed_during_read", True)
        if item.kind == "message_deleted":
            return IngestResult(True, "deleted")
        source_at = as_utc(item.source_at) if item.source_at else None
        previous_source_at = as_utc(row.source_at) if row.source_at else None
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
            item.content_hash != row.content_hash
            and source_at is not None and source_at == previous_source_at
            and item.read_started_at is None
            and not (ordered_live and row.last_origin.startswith("live"))
        ):
            return IngestResult(False, "ambiguous_order", True)
        reason = "refreshed" if item.content_hash == row.content_hash else "updated"
        return IngestResult(True, reason)

    async def ingest(self, item: "ObservedEvent") -> IngestResult:
        async with self.database.transaction() as session:
            return await self.ingest_in_session(session, item)

    async def ingest_in_session(self, session: AsyncSession, item: "ObservedEvent") -> IngestResult:
        """Применить событие в транзакции вызывающего сервиса, в том числе целого альбома."""
        messages = MessageRepository(session)
        events = EventRepository(session)
        row = await messages.get(item.channel_id, item.message_id, for_update=True)
        decision = self._decision(row, item)
        if (
            decision.applied
            and item.read_started_at
            and item.kind == "message_snapshot"
            and row is not None
            and row.raw == item.raw
            and row.payload == item.payload
        ):
            # Одинаковое повторное чтение тоже фиксирует порядок: live-правки из той же
            # секунды нельзя применять поверх него без сверки.
            row.observed_at = item.observed_at
            row.last_origin = item.origin
            return IngestResult(False, "unchanged")
        # Новые отклонённые события тоже попадают в журнал с причиной отказа.
        inserted = await events.add_if_new(Event(
            id=item.key, channel_id=item.channel_id, message_id=item.message_id,
            kind=item.kind, origin=item.origin, received_at=item.observed_at,
            pts=item.pts, applied=decision.applied, reason=decision.reason,
            payload=item.payload, raw=item.raw,
        ))
        if not inserted:
            return IngestResult(False, "duplicate")

        if decision.applied:
            if row is None:
                row = Message(channel_id=item.channel_id, message_id=item.message_id,
                              revision=0, deleted=False)
                session.add(row)
            # Ревизия растёт только при изменении содержимого или удалении.
            changed = row.content_hash != item.content_hash or item.kind == "message_deleted"
            row.revision += int(changed)
            row.observed_at = item.observed_at
            row.last_pts = max(row.last_pts or 0, item.pts or 0) or None
            if changed or item.read_started_at:
                row.last_origin = item.origin
            if item.kind == "message_deleted":
                # Последний payload сохраняем: он помогает найти альбом даже после удаления.
                row.deleted = True
            else:
                row.content_hash = item.content_hash
                row.source_at = item.source_at
                row.payload = item.payload
                row.raw = item.raw
        return decision

    async def active_ids(self, channel_id: int) -> list[int]:
        async with self.database.session() as session:
            return await MessageRepository(session).active_ids(channel_id)

    async def list_messages(
        self, *, channel_id: int | None = None, limit: int = 20,
        include_deleted: bool = False,
    ) -> list[dict]:
        async with self.database.session() as session:
            rows = await MessageRepository(session).list_recent(
                channel_id=channel_id, limit=limit, include_deleted=include_deleted,
            )
            return [{
                "channel_id": str(row.channel_id), "message_id": str(row.message_id),
                "revision": row.revision, "deleted": row.deleted,
                "observed_at": as_utc(row.observed_at).isoformat(), "message": row.payload,
            } for row in rows]
