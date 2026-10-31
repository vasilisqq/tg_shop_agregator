import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import event, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tg_market.config import Settings
from tg_market.db.models import Channel, Event, Message
from tg_market.telegram.records import ObservedEvent, utcnow


def migrate(settings: Settings) -> None:
    config = Config()
    # указываем для алембика, что файлы миграции находятся по такому пути
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    # передаем настройки внутрь алембика
    config.attributes["settings"] = settings
    command.upgrade(config, "head")


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True)
class SaveResult:
    applied: bool
    reason: str
    needs_reconcile: bool = False


class Store:
    def __init__(self, settings: Settings):
        self.engine = create_async_engine(settings.database_url.get_secret_value())
        if self.engine.dialect.name == "sqlite":
            @event.listens_for(self.engine.sync_engine, "connect")
            def sqlite_settings(connection, _record):
                cursor = connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=10000")
                cursor.close()

        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.insert = sqlite_insert if self.engine.dialect.name == "sqlite" else pg_insert
        self.lock = asyncio.Lock()

    async def close(self) -> None:
        await self.engine.dispose()

    async def save_channel(self, channel_id: int, title: str, username: str | None) -> None:
        async with self.lock, self.sessions.begin() as session:
            stmt = self.insert(Channel).values(id=channel_id, title=title, username=username)
            await session.execute(stmt.on_conflict_do_update(
                index_elements=[Channel.id], set_={"title": title, "username": username}
            ))

    async def watermark(self, channel_id: int) -> int | None:
        async with self.sessions() as session:
            return await session.scalar(
                select(Channel.high_watermark).where(Channel.id == channel_id)
            )

    async def mark_synced(self, channel_id: int, watermark: int) -> None:
        async with self.lock, self.sessions.begin() as session:
            channel = await session.get(Channel, channel_id, with_for_update=True)
            channel.high_watermark = max(channel.high_watermark or 0, watermark)
            channel.synced_at = utcnow()

    async def message_ids(self, channel_id: int) -> list[int]:
        async with self.sessions() as session:
            result = await session.scalars(select(Message.message_id).where(
                Message.channel_id == channel_id, Message.deleted.is_(False)
            ).order_by(Message.message_id))
            return list(result)

    @staticmethod
    def _decision(row: Message | None, item: ObservedEvent) -> SaveResult:
        if row is None:
            return SaveResult(True, "created")
        if row.deleted:
            return SaveResult(False, "tombstone")
        if item.read_started_at and _utc(row.observed_at) > _utc(item.read_started_at):
            return SaveResult(False, "changed_during_read", True)
        if item.kind == "message_deleted":
            return SaveResult(True, "deleted")
        if item.source_at and row.source_at and _utc(item.source_at) < _utc(row.source_at):
            return SaveResult(False, "older_source")
        if item.origin.startswith("live") and item.pts is not None and row.last_pts is not None:
            if item.pts <= row.last_pts:
                return SaveResult(False, "older_pts")
        if item.content_hash != row.content_hash and item.source_at and row.source_at:
            same_time = _utc(item.source_at) == _utc(row.source_at)
            ordered_live = item.origin.startswith("live") and row.last_origin.startswith("live")
            if same_time and item.read_started_at is None and not (
                ordered_live and item.pts is not None and row.last_pts is not None
            ):
                return SaveResult(False, "ambiguous_order", True)
        return SaveResult(True, "refreshed" if item.content_hash == row.content_hash else "updated")

    async def save(self, item: ObservedEvent) -> SaveResult:
        async with self.lock, self.sessions.begin() as session:
            row = await session.get(
                Message, (item.channel_id, item.message_id), with_for_update=True
            )
            decision = self._decision(row, item)
            if (
                decision.applied
                and item.read_started_at
                and item.kind == "message_snapshot"
                and row is not None
                and row.raw == item.raw
                and row.payload == item.payload
            ):
                # Even an identical canonical read is an ordering fence: queued
                # live edits from the same second must not overwrite it blindly.
                row.observed_at = item.observed_at
                row.last_origin = item.origin
                return SaveResult(False, "unchanged")
            inserted = await session.scalar(self.insert(Event).values(
                id=item.key, channel_id=item.channel_id, message_id=item.message_id,
                kind=item.kind, origin=item.origin, received_at=item.observed_at,
                pts=item.pts, applied=False, payload=item.payload, raw=item.raw,
            ).on_conflict_do_nothing(index_elements=[Event.id]).returning(Event.id))
            if inserted is None:
                return SaveResult(False, "duplicate")

            if decision.applied:
                if row is None:
                    row = Message(channel_id=item.channel_id, message_id=item.message_id,
                                  revision=0, deleted=False)
                    session.add(row)
                changed = row.content_hash != item.content_hash or item.kind == "message_deleted"
                row.revision += int(changed or row.revision == 0)
                row.observed_at = item.observed_at
                row.last_pts = max(row.last_pts or 0, item.pts or 0) or None
                if changed or item.read_started_at or row.last_origin is None:
                    row.last_origin = item.origin
                if item.kind == "message_deleted":
                    row.deleted = True
                else:
                    row.content_hash = item.content_hash
                    row.source_at = item.source_at
                    row.payload = item.payload
                    row.raw = item.raw
            await session.execute(update(Event).where(Event.id == item.key).values(
                applied=decision.applied, reason=decision.reason
            ))
            return decision

    async def messages(self, *, channel_id: int | None = None, limit: int = 20,
                       include_deleted: bool = False) -> list[dict]:
        query = select(Message).order_by(Message.observed_at.desc(), Message.message_id.desc())
        if channel_id is not None:
            query = query.where(Message.channel_id == channel_id)
        if not include_deleted:
            query = query.where(Message.deleted.is_(False))
        async with self.sessions() as session:
            rows = await session.scalars(query.limit(limit))
            return [{
                "channel_id": str(row.channel_id), "message_id": str(row.message_id),
                "revision": row.revision, "deleted": row.deleted,
                "observed_at": _utc(row.observed_at).isoformat(), "message": row.payload,
            } for row in rows]
