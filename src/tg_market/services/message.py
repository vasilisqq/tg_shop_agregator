from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tg_market.db.database import Database
from tg_market.db.models import Event, Message
from tg_market.repositories import EventRepository, MessageRepository

if TYPE_CHECKING:
    from tg_market.telegram.records import ObservedEvent


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True)
class IngestResult:
    applied: bool
    reason: str
    needs_reconcile: bool = False


class MessageService:
    """Apply observed events atomically and expose saved message snapshots."""

    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _decision(row: Message | None, item: "ObservedEvent") -> IngestResult:
        if row is None:
            return IngestResult(True, "created")
        if row.deleted:
            return IngestResult(False, "tombstone")
        if item.read_started_at and _utc(row.observed_at) > _utc(item.read_started_at):
            return IngestResult(False, "changed_during_read", True)
        if item.kind == "message_deleted":
            return IngestResult(True, "deleted")
        if item.source_at and row.source_at and _utc(item.source_at) < _utc(row.source_at):
            return IngestResult(False, "older_source")
        if item.origin.startswith("live") and item.pts is not None and row.last_pts is not None:
            if item.pts <= row.last_pts:
                return IngestResult(False, "older_pts")
        if item.content_hash != row.content_hash and item.source_at and row.source_at:
            same_time = _utc(item.source_at) == _utc(row.source_at)
            ordered_live = item.origin.startswith("live") and row.last_origin.startswith("live")
            if same_time and item.read_started_at is None and not (
                ordered_live and item.pts is not None and row.last_pts is not None
            ):
                return IngestResult(False, "ambiguous_order", True)
        reason = "refreshed" if item.content_hash == row.content_hash else "updated"
        return IngestResult(True, reason)

    async def ingest(self, item: "ObservedEvent") -> IngestResult:
        async with self.database.transaction() as session:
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
                # Even an identical canonical read is an ordering fence: queued
                # live edits from the same second must not overwrite it blindly.
                row.observed_at = item.observed_at
                row.last_origin = item.origin
                return IngestResult(False, "unchanged")
            inserted = await events.add_if_new(Event(
                id=item.key, channel_id=item.channel_id, message_id=item.message_id,
                kind=item.kind, origin=item.origin, received_at=item.observed_at,
                pts=item.pts, applied=False, payload=item.payload, raw=item.raw,
            ))
            if not inserted:
                return IngestResult(False, "duplicate")

            if decision.applied:
                if row is None:
                    row = Message(channel_id=item.channel_id, message_id=item.message_id,
                                  revision=0, deleted=False)
                    messages.add(row)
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
            await events.record_result(item.key, applied=decision.applied, reason=decision.reason)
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
                "observed_at": _utc(row.observed_at).isoformat(), "message": row.payload,
            } for row in rows]
