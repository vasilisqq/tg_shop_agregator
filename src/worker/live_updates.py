import asyncio
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime

from telethon.tl import types as tl

from worker.observability import EventLogger

log = EventLogger(__name__)


@dataclass(frozen=True, slots=True)
class Update:
    revision: int
    grouped_id: int | None
    deleted: bool
    edit_date: datetime | None


@dataclass(slots=True)
class ChannelUpdates:
    channel_id: int
    username: str
    start_id: int
    peer: tl.TypeInputPeer | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task[None] | None = None
    revision: int = 0
    pending: dict[int, Update] = field(default_factory=dict)
    groups: dict[int, set[int]] = field(default_factory=dict)

    def enqueue(
        self,
        message_id: int,
        grouped_id: int | None,
        *,
        deleted: bool,
        edit_date: datetime | None = None,
    ) -> None:
        previous = self.pending.get(message_id)
        # A Telegram message ID cannot be reused after deletion.
        if previous is not None:
            if previous.deleted:
                log.debug(
                    "telegram.queue",
                    channel_id=self.channel_id,
                    message_id=message_id,
                    outcome="skipped",
                    reason="deletion_already_queued",
                    revision=previous.revision,
                )
                return
            if previous.grouped_id is not None:
                grouped_id = previous.grouped_id
            if previous.edit_date is not None and (
                edit_date is None or previous.edit_date > edit_date
            ):
                edit_date = previous.edit_date
        self.revision += 1
        self.pending[message_id] = Update(self.revision, grouped_id, deleted, edit_date)
        if grouped_id is not None:
            self.groups.setdefault(grouped_id, set()).add(message_id)
        log.debug(
            "telegram.queue",
            channel_id=self.channel_id,
            message_id=message_id,
            grouped_id=grouped_id,
            outcome="coalesced" if previous else "queued",
            revision=self.revision,
            deleted=deleted,
            pending=len(self.pending),
        )

    def related(
        self, ids: Collection[int], grouped_id: int | None
    ) -> dict[int, Update]:
        group = self.groups.get(grouped_id, ()) if grouped_id is not None else ()
        return {
            id_: self.pending[id_]
            for id_ in set(ids).union(group)
            if id_ in self.pending
        }

    def acknowledge(
        self, ids: Collection[int], grouped_id: int | None, revision: int
    ) -> None:
        # Remove only revisions included in this attempt, even if a newer album member arrived.
        for id_, event in self.related(ids, grouped_id).items():
            if event.revision <= revision:
                del self.pending[id_]
                if event.grouped_id is not None:
                    members = self.groups[event.grouped_id]
                    members.remove(id_)
                    if not members:
                        del self.groups[event.grouped_id]
                log.debug(
                    "telegram.queue",
                    channel_id=self.channel_id,
                    message_id=id_,
                    outcome="acknowledged",
                    revision=event.revision,
                    pending=len(self.pending),
                )

    def changed_since(
        self, ids: Collection[int], grouped_id: int | None, revision: int
    ) -> bool:
        return any(
            event.revision > revision
            for event in self.related(ids, grouped_id).values()
        )
