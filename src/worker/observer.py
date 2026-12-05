import asyncio
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from itertools import batched
from time import perf_counter

from telethon import events
from telethon.extensions import markdown
from telethon.tl import types as tl
from telethon.tl.functions.messages import GetRichMessageRequest
from telethon.tl.patched import Message as TelegramMessage
from telethon.utils import get_peer_id

from worker.database.models import Category, Publication
from worker.exceptions import SyncStartError
from worker.live_updates import ChannelUpdates
from worker.llm import analyze_images, analyze_text, analyze_type, match_album_photos
from worker.observability import EventLogger, elapsed_ms, log_context
from worker.repositories.channel_repo import ChannelRepository
from worker.repositories.publication_repo import PublicationRepository
from worker.schemas.analysis import CategorizedClothDescription, ClothDescription
from worker.schemas.image import ImageSnap, PhotoLotHint, StoredPhoto
from worker.schemas.messages import MessageSnap
from worker.services.category_service import load_leaf_categories
from worker.services.lot_edits import preview_lot_additions
from worker.services.pricing import PricingAnalysis, analyze_pricing
from worker.services.publication_service import (
    PublicationService,
    saved_source_text,
    should_anchor_cover,
)
from worker.services.telegram_client_service import (
    ChannelMessages,
    TelegramClientService,
)

CHANNEL_MESSAGES_BATCH = 100
log = EventLogger(__name__)

type TelegramUpdate = (
    tl.UpdateNewChannelMessage
    | tl.UpdateEditChannelMessage
    | tl.UpdateDeleteChannelMessages
)


class _ChangedWhileProcessing(Exception):
    pass


type _PhotoSource = tuple[int, int, tl.MessageMediaPhoto]


@dataclass(slots=True)
class _ListingMedia:
    sources: list[_PhotoSource]
    downloaded: dict[int, ImageSnap] = field(default_factory=dict)
    assignments: dict[int, int] = field(default_factory=dict)
    anchor_cover: bool = False
    changed: bool = False


class Observer:
    def __init__(self, client_service: TelegramClientService):
        self.client_service = client_service
        self.client = client_service.get_client()
        self._channels: dict[int, ChannelUpdates] = {}
        self._listening = False

    async def start(self) -> None:
        from worker.db import get_db

        started = perf_counter()
        with log_context(db_operation="channel.list_live"):
            async with get_db() as session:
                channels = await ChannelRepository(session).list_live()
        for saved in channels:
            self._channels[saved.id] = ChannelUpdates(
                saved.id,
                saved.username,
                saved.sync_start_id or (saved.high_watermark or 0) + 1,
            )
            log.info(
                "telegram.tracking",
                outcome="restored",
                channel_id=saved.id,
                start_id=self._channels[saved.id].start_id,
                high_watermark=saved.high_watermark,
            )
        # Recover subscriptions and install the callback before asking for missed events.
        self.client.add_event_handler(
            self._on_update,
            events.Raw(
                (
                    tl.UpdateNewChannelMessage,
                    tl.UpdateEditChannelMessage,
                    tl.UpdateDeleteChannelMessages,
                )
            ),
        )
        self._listening = True
        await self.client.set_receive_updates(True)
        await self.client.catch_up()
        log.info(
            "telegram.listener",
            outcome="ready",
            tracked_channels=len(channels),
            catch_up_requested=True,
            elapsed_ms=elapsed_ms(started),
        )

    async def stop(self) -> None:
        if self._listening:
            self.client.remove_event_handler(self._on_update)
            self._listening = False
        await asyncio.gather(*(self.stop_channel(id_) for id_ in list(self._channels)))
        log.info("telegram.listener", outcome="stopped")

    async def stop_channel(self, channel_id: int) -> None:
        state = self._channels.pop(channel_id, None)
        if state is not None:
            if state.task is not None:
                state.task.cancel()
                await asyncio.gather(state.task, return_exceptions=True)
            log.info(
                "telegram.tracking",
                outcome="stopped",
                channel_id=channel_id,
                pending=len(state.pending),
            )

    async def _on_update(self, update: TelegramUpdate) -> None:
        if isinstance(update, tl.UpdateDeleteChannelMessages):
            channel_id = get_peer_id(tl.PeerChannel(update.channel_id))
            ids, grouped_id, deleted = update.messages, None, True
            edit_date = None
            kind = "delete"
        elif isinstance(
            update, (tl.UpdateNewChannelMessage, tl.UpdateEditChannelMessage)
        ):
            message = update.message
            if not isinstance(message.peer_id, tl.PeerChannel):
                return
            channel_id = get_peer_id(message.peer_id)
            if not isinstance(message, TelegramMessage):
                log.debug(
                    "telegram.message",
                    source="live",
                    channel_id=channel_id,
                    message_id=message.id,
                    outcome="skipped",
                    reason="service_or_empty_message",
                )
                return
            ids, grouped_id, deleted = [message.id], message.grouped_id, False
            edit_date = message.edit_date
            kind = "edit" if isinstance(update, tl.UpdateEditChannelMessage) else "new"
        else:
            return

        if not ids:
            return
        state = self._channels.get(channel_id)
        for id_ in ids:
            if state is None:
                log.debug(
                    "telegram.message",
                    source="live",
                    channel_id=channel_id,
                    message_id=id_,
                    outcome="skipped",
                    reason="channel_not_tracked",
                    update=kind,
                )
                continue
            log.debug(
                "telegram.update",
                channel_id=channel_id,
                message_id=id_,
                outcome="received",
                update=kind,
            )
            state.enqueue(id_, grouped_id, deleted=deleted, edit_date=edit_date)
        if state is not None and (state.task is None or state.task.done()):
            state.task = asyncio.create_task(
                self._drain_updates(state), name=f"live-channel-{channel_id}"
            )

    async def _drain_updates(self, state: ChannelUpdates) -> None:
        retry_delay = 1
        while state.pending:
            # History and live writes share only this channel's lock.
            async with state.lock:
                if not state.pending:
                    return
                id_ = next(iter(state.pending))
                failed = not await self._try_update(state, id_)
            if failed:
                log.warning(
                    "telegram.retry",
                    channel_id=state.channel_id,
                    message_id=id_,
                    outcome="scheduled",
                    retry_in_s=retry_delay,
                    pending=len(state.pending),
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 60)
            else:
                retry_delay = 1

    async def _try_update(self, state: ChannelUpdates, id_: int) -> bool:
        event = state.pending[id_]
        try:
            with log_context(source="live", queued_revision=event.revision):
                await self._process_publication(
                    state, ids=(id_,), grouped_id=event.grouped_id
                )
        except Exception:  # noqa: BLE001 - _process_publication logged the failure; keep this lane running
            # Keep failed work and any newer event. Other IDs get a turn before the retry.
            if id_ in state.pending:
                state.pending[id_] = state.pending.pop(id_)
            return False
        return True

    async def _resolve_peer(self, state: ChannelUpdates) -> tl.TypeInputPeer:
        if state.peer is None:
            try:
                peer = await self.client.get_input_entity(state.channel_id)
            except ValueError:
                log.debug(
                    "telegram.peer",
                    outcome="fallback",
                    reason="peer_id_not_in_session_cache",
                )
                peer = await self.client.get_input_entity(state.username)
            if get_peer_id(peer) != state.channel_id:
                log.warning(
                    "telegram.peer", outcome="failed", reason="peer_id_mismatch"
                )
                raise ValueError("Не удалось найти исходный Telegram-канал")
            state.peer = peer
        return state.peer

    async def get_sync_offset(
        self, channel_id: int, from_message_id: int | None
    ) -> int:
        from worker.db import get_db

        with log_context(channel_id=channel_id, start_id=from_message_id):
            with log_context(db_operation="channel.sync_offset"):
                async with get_db() as session:
                    saved = await ChannelRepository(session).get_channel_by_id(
                        channel_id
                    )
            if saved is None or not saved.is_active:
                log.info(
                    "telegram.sync_offset",
                    outcome="rejected",
                    reason="channel_not_active",
                )
                raise SyncStartError("Сначала подключи канал: /join @username.")
            watermark, start_id = saved.high_watermark, saved.sync_start_id

            # None is uninitialized; zero means we've already checked history starting at ID 1.
            if watermark is not None:
                if from_message_id is not None:
                    log.info(
                        "telegram.sync_offset",
                        outcome="rejected",
                        reason="resume_needs_no_start_id",
                        high_watermark=watermark,
                    )
                    raise SyncStartError(
                        "Для продолжения используй /sync без начального поста."
                    )
                return watermark
            if from_message_id is None:
                log.info(
                    "telegram.sync_offset",
                    outcome="rejected",
                    reason="start_id_required",
                )
                raise SyncStartError("Укажи начальный пост: /sync @username 1500.")
            if not 1 <= from_message_id <= 2**31 - 1:
                log.info(
                    "telegram.sync_offset",
                    outcome="rejected",
                    reason="invalid_start_id",
                )
                raise SyncStartError("Некорректный ID начального поста.")
            if start_id is not None and start_id != from_message_id:
                log.info(
                    "telegram.sync_offset",
                    outcome="rejected",
                    reason="start_id_mismatch",
                    expected_start_id=start_id,
                )
                raise SyncStartError(
                    f"Повтори первый /sync с тем же начальным ID: {start_id}."
                )
            return (
                from_message_id - 1
            )  # Telethon's offset is exclusive; the requested start is inclusive.

    async def synchronize_channel(
        self, channel: tl.Channel, *, from_message_id: int | None = None
    ) -> None:
        from worker.db import get_db

        channel_id = get_peer_id(channel)
        with log_context(channel_id=channel_id):
            offset_id = await self.get_sync_offset(channel_id, from_message_id)
            peer = await self.client.get_input_entity(channel)
            state = self._channels.get(channel_id)
            if state is None:
                # Persist eligibility before reading history so updates can queue during import.
                with log_context(db_operation="channel.enable_live"):
                    async with get_db() as session:
                        if not await ChannelRepository(session).enable_live(
                            channel_id, from_message_id
                        ):
                            log.info(
                                "telegram.tracking",
                                outcome="rejected",
                                reason="channel_not_active",
                            )
                            raise SyncStartError(
                                "Сначала подключи канал: /join @username."
                            )
                state = ChannelUpdates(
                    channel_id, channel.username or "", offset_id + 1, peer
                )
                self._channels[channel_id] = state
                log.info(
                    "telegram.tracking", outcome="enabled", start_id=state.start_id
                )

            async with state.lock:
                state.peer = peer
                await self._synchronize_history(state, peer, offset_id, from_message_id)

    async def _synchronize_history(
        self,
        state: ChannelUpdates,
        peer: tl.TypeInputPeer,
        offset_id: int,
        start_id: int | None,
    ) -> None:
        started = perf_counter()
        log.info(
            "telegram.history",
            outcome="started",
            offset_id=offset_id,
            start_id=start_id,
            mode="resume" if start_id is None else "inclusive",
        )
        album: list[TelegramMessage] = []
        seen = 0
        async for message in self.client.iter_messages(
            peer, reverse=True, offset_id=offset_id
        ):
            if not isinstance(message, TelegramMessage):
                log.info(
                    "telegram.message",
                    source="history",
                    message_id=message.id,
                    outcome="skipped",
                    reason="service_or_empty_message",
                )
                continue
            # An explicit start can land in the middle of the first album.
            if (
                not seen
                and start_id is not None
                and offset_id > 0
                and message.grouped_id is not None
            ):
                album = await self._album_prefix(peer, message)
                if album:
                    log.debug(
                        "telegram.album",
                        outcome="prefix_loaded",
                        grouped_id=message.grouped_id,
                        message_id=message.id,
                        first_message_id=album[0].id,
                        count=len(album),
                    )
            seen += 1

            if album and message.grouped_id != album[0].grouped_id:
                await self._import_history_publication(state, album)
                album = []

            if message.grouped_id is None:
                await self._import_history_publication(state, [message])
            else:
                album.append(message)

        if album:
            await self._import_history_publication(state, album)
        if not seen and start_id == 1:
            await self._advance_watermark(state.channel_id, 0)
        log.info(
            "telegram.history",
            outcome="completed",
            reason=None if seen else "no_posts_after_offset",
            scanned_messages=seen,
            elapsed_ms=elapsed_ms(started),
        )
        if start_id is None:
            await self._reconcile_publications(state, peer)

    async def _import_history_publication(
        self, state: ChannelUpdates, messages: list[TelegramMessage]
    ) -> None:
        processed_through = messages[-1].id
        with log_context(source="history"):
            await self._process_publication(
                state,
                history=messages,
                grouped_id=messages[0].grouped_id,
                through=processed_through,
            )
        # Already-imported IDs can be revised between publications. New IDs wait until
        # history has reached them, so replies are not applied before their targets exist.
        eligible = next(
            (id_ for id_ in state.pending if id_ <= processed_through), None
        )
        if eligible is not None:
            await self._try_update(state, eligible)

    async def _reconcile_publications(
        self, state: ChannelUpdates, peer: tl.TypeInputPeer
    ) -> None:
        from worker.db import get_db

        started = perf_counter()
        log.info("telegram.reconcile", outcome="started")
        after_id = 0
        checked = changed = unconfirmed = 0
        while True:
            with log_context(db_operation="publication.reconcile"):
                async with get_db() as session:
                    sources = await PublicationRepository(session).list_sources(
                        state.channel_id, after_id, limit=CHANNEL_MESSAGES_BATCH
                    )
            if not sources:
                break

            batch = await self._fetch(
                peer, (id_ for source in sources for id_ in source.versions)
            )
            for source in sources:
                needs_refresh = False
                for id_, version in source.versions.items():
                    checked += 1
                    if id_ in batch.deleted_ids or (
                        id_ in batch.messages
                        and batch.messages[id_].edit_date != version
                    ):
                        needs_refresh = True
                        changed += 1
                    elif id_ not in batch.messages:
                        unconfirmed += 1
                        log.warning(
                            "telegram.reconcile_message",
                            message_id=id_,
                            outcome="unconfirmed",
                            reason="missing_from_telegram",
                        )
                    else:
                        log.debug(
                            "telegram.reconcile_message",
                            message_id=id_,
                            outcome="skipped",
                            reason="same_version",
                        )
                if needs_refresh:
                    with log_context(source="reconcile"):
                        await self._process_publication(
                            state,
                            ids=tuple(source.versions),
                            grouped_id=source.grouped_id,
                        )
            after_id = sources[-1].first_message_id
        log.info(
            "telegram.reconcile",
            outcome="completed",
            checked_messages=checked,
            changed_messages=changed,
            unconfirmed_messages=unconfirmed,
            elapsed_ms=elapsed_ms(started),
        )

    async def _fetch(
        self, peer: tl.TypeInputPeer, ids: Iterable[int]
    ) -> ChannelMessages:
        result = ChannelMessages()
        for chunk in batched(ids, CHANNEL_MESSAGES_BATCH):
            started = perf_counter()
            try:
                part = await self.client_service.fetch_channel_messages(peer, chunk)
            except Exception as error:
                log.warning(
                    "telegram.fetch",
                    outcome="failed",
                    first_requested_id=chunk[0],
                    last_requested_id=chunk[-1],
                    requested=len(chunk),
                    error_type=type(error).__name__,
                    elapsed_ms=elapsed_ms(started),
                )
                raise
            result.messages.update(part.messages)
            result.deleted_ids.update(part.deleted_ids)
            log.debug(
                "telegram.fetch",
                outcome="completed",
                first_requested_id=chunk[0],
                last_requested_id=chunk[-1],
                requested=len(chunk),
                fetched=len(part.messages),
                confirmed_deleted=len(part.deleted_ids),
                elapsed_ms=elapsed_ms(started),
            )
        return result

    async def _process_publication(
        self,
        state: ChannelUpdates,
        *,
        ids: Collection[int] = (),
        history: Collection[TelegramMessage] = (),
        grouped_id: int | None = None,
        through: int | None = None,
    ) -> None:
        watch = set(ids) | {message.id for message in history}
        started = perf_counter()
        with log_context(
            channel_id=state.channel_id, message_id=min(watch), grouped_id=grouped_id
        ):
            try:
                await self._refresh_publication(
                    state, watch, history, grouped_id, through
                )
            except asyncio.CancelledError:
                for id_ in sorted(watch):
                    log.info(
                        "telegram.message",
                        message_id=id_,
                        outcome="cancelled",
                        elapsed_ms=elapsed_ms(started),
                    )
                raise
            except Exception as error:
                for id_ in sorted(watch):
                    log.warning(
                        "telegram.message",
                        message_id=id_,
                        outcome="failed",
                        error_type=type(error).__name__,
                        elapsed_ms=elapsed_ms(started),
                    )
                raise

    async def _refresh_publication(
        self,
        state: ChannelUpdates,
        watch: set[int],
        history: Collection[TelegramMessage],
        grouped_id: int | None,
        through: int | None,
    ) -> None:
        from worker.db import get_db

        peer = await self._resolve_peer(state)
        refresh = not history
        while True:
            with log_context(db_operation="publication.find"):
                async with get_db() as session:
                    saved = await PublicationRepository(session).find(
                        state.channel_id, watch, grouped_id
                    )
            if saved is not None and grouped_id is None:
                grouped_id = saved.grouped_id
            known = {message.id: message for message in saved.messages} if saved else {}
            watch.update(known)
            queued = state.related(watch, grouped_id)
            revision = state.revision
            watch.update(queued)

            deleted = {id_ for id_, msg in known.items() if msg.deleted}
            deleted.update(id_ for id_, event in queued.items() if event.deleted)
            retry_reason = "revision_changed"
            try:
                if (
                    through is None
                    and saved is None
                    and grouped_id is None
                    and max(watch) < state.start_id
                ):
                    _log_skipped_messages(watch, "before_sync_start")
                    state.acknowledge(watch, grouped_id, revision)
                    return

                if refresh or queued or saved is not None:
                    requested = watch - deleted
                    batch = await self._fetch(peer, sorted(requested))
                    deleted.update(batch.deleted_ids)
                    if missing := requested - (batch.messages.keys() | deleted):
                        for id_ in sorted(missing):
                            log.warning(
                                "telegram.fetch_message",
                                message_id=id_,
                                outcome="unconfirmed",
                                reason="missing_from_telegram",
                            )
                        raise RuntimeError(
                            "Telegram вернул неполный список запрошенных сообщений"
                        )
                    raw = batch.messages
                else:
                    raw = {message.id: message for message in history}

                if raw and grouped_id is None:
                    grouped_id = next(iter(raw.values())).grouped_id
                if grouped_id is not None and (
                    not raw or (not history and watch - known.keys())
                ):
                    # Raw album updates can arrive in separate batches. Read neighboring members,
                    # including when all previously known IDs have just been deleted.
                    anchor_id = next(iter(raw)) if raw else min(watch)
                    neighbors = await self._album_neighbors(peer, anchor_id, grouped_id)
                    discovered = {message.id for message in neighbors} - watch
                    if discovered:
                        log.debug(
                            "telegram.album",
                            outcome="expanded",
                            grouped_id=grouped_id,
                            added_messages=len(discovered),
                        )
                        watch.update(discovered)
                        refresh = True
                        continue

                def stale(version=revision, group=grouped_id) -> bool:
                    return state.changed_since(watch, group, version)

                if state.changed_since(watch, grouped_id, revision):
                    raise _ChangedWhileProcessing
                snapshots = []
                if (
                    saved is not None
                    or through is not None
                    or any(id_ >= state.start_id for id_ in raw.keys() - deleted)
                ):
                    for id_ in sorted(raw.keys() - deleted):
                        snap = await self._snapshot(raw[id_], state.channel_id, peer)
                        event, old = queued.get(id_), known.get(id_)
                        dates = [
                            event.edit_date if event else None,
                            old.edit_date if old else None,
                        ]
                        if any(
                            date is not None
                            and (snap.edit_date is None or snap.edit_date < date)
                            for date in dates
                        ):
                            log.warning(
                                "telegram.snapshot",
                                message_id=id_,
                                outcome="rejected",
                                reason="older_version",
                            )
                            raise RuntimeError(
                                "Telegram вернул более старую версию сообщения"
                            )
                        snapshots.append(snap)
                else:
                    _log_skipped_messages(raw.keys() - deleted, "before_sync_start")

                with log_context(grouped_id=grouped_id, revision=revision):
                    await self._persist_publication(
                        state.channel_id, saved, snapshots, deleted, through, stale
                    )
                if stale():
                    # The update arrived while COMMIT was in flight. Never acknowledge it;
                    # refresh before we let another write for this channel run.
                    retry_reason = "changed_during_commit"
                    raise _ChangedWhileProcessing
            except Exception as error:
                if not isinstance(
                    error, _ChangedWhileProcessing
                ) and not state.changed_since(watch, grouped_id, revision):
                    raise
                log.info(
                    "telegram.publication",
                    grouped_id=grouped_id,
                    outcome="retry",
                    reason=retry_reason,
                    revision=revision,
                    latest_revision=state.revision,
                    watched_messages=len(watch),
                )
                refresh = True
                continue

            state.acknowledge(watch, grouped_id, revision)
            return

    async def _album_neighbors(
        self, peer: tl.TypeInputPeer, anchor_id: int, grouped_id: int
    ) -> list[TelegramMessage]:
        neighbors = []
        for reverse in (False, True):
            async for message in self.client.iter_messages(
                peer, reverse=reverse, offset_id=anchor_id, limit=20
            ):
                if not isinstance(message, TelegramMessage):
                    continue
                if message.grouped_id != grouped_id:
                    break
                neighbors.append(message)
        return neighbors

    async def _album_prefix(
        self, peer: tl.TypeInputPeer, first_message: TelegramMessage
    ) -> list[TelegramMessage]:
        earlier: list[TelegramMessage] = []
        async for message in self.client.iter_messages(
            peer, reverse=False, offset_id=first_message.id
        ):
            if not isinstance(message, TelegramMessage):
                continue
            if message.grouped_id != first_message.grouped_id:
                break
            earlier.append(message)
        earlier.reverse()
        return earlier

    async def _snapshot(
        self, message: TelegramMessage, channel_id: int, peer: tl.TypeInputPeer
    ) -> MessageSnap:
        rich = message.rich_message
        if rich is not None and rich.part:
            log.debug(
                "telegram.rich_message",
                channel_id=channel_id,
                message_id=message.id,
                outcome="fetching",
                reason="truncated",
            )
            result = await self.client(GetRichMessageRequest(peer=peer, id=message.id))
            full_message = next(
                (
                    item
                    for item in getattr(result, "messages", ())
                    if isinstance(item, TelegramMessage) and item.id == message.id
                ),
                None,
            )
            if (
                full_message is None
                or full_message.rich_message is None
                or full_message.rich_message.part
            ):
                log.warning(
                    "telegram.rich_message",
                    channel_id=channel_id,
                    message_id=message.id,
                    outcome="failed",
                    reason="full_message_unavailable",
                )
                raise RuntimeError(f"Не получен полный Rich Message {message.id}")
            message = full_message
            rich = full_message.rich_message
            log.debug(
                "telegram.rich_message",
                channel_id=channel_id,
                message_id=message.id,
                outcome="fetched",
            )

        # ID lookups return raw TL messages, without Telethon's configured parse mode.
        text = markdown.unparse(message.raw_text or "", message.entities or [])
        if rich is not None:
            rich_caption, images = _parse_rich(rich)
            text = rich_caption or text
        else:
            media = message.media
            images = (
                [media]
                if isinstance(media, tl.MessageMediaPhoto)
                and isinstance(media.photo, tl.Photo)
                else []
            )

        reply = message.reply_to
        external_reply = (
            isinstance(reply, tl.MessageReplyHeader)
            and not reply.reply_to_scheduled
            and reply.reply_to_peer_id is not None
            and get_peer_id(reply.reply_to_peer_id) != channel_id
        )
        reply_id = _same_channel_reply(message, channel_id)
        log.debug(
            "telegram.snapshot",
            channel_id=channel_id,
            message_id=message.id,
            grouped_id=message.grouped_id,
            outcome="ready",
            has_text=bool(text.strip()),
            photos=len(images),
            rich=rich is not None,
            reply_to_message_id=reply_id,
            external_reply=external_reply,
        )
        return MessageSnap(
            id=message.id,
            channel_id=channel_id,
            grouped_id=message.grouped_id,
            text=text,
            images=images,
            published_at=message.date,
            reply_to_message_id=reply_id,
            external_reply=external_reply,
            edit_date=message.edit_date,
        )

    async def _advance_watermark(self, channel_id: int, message_id: int) -> None:
        from worker.db import get_db

        with log_context(channel_id=channel_id, db_operation="channel.watermark"):
            async with get_db() as session:
                await ChannelRepository(session).change_watermark(
                    channel_id, message_id
                )
            log.info(
                "telegram.watermark",
                outcome="committed",
                through_id=message_id,
                reason="empty_history_from_id_1",
            )

    async def _persist_publication(
        self,
        channel_id: int,
        saved: Publication | None,
        messages: list[MessageSnap],
        deleted: set[int],
        through: int | None,
        stale: Callable[[], bool],
    ) -> None:
        from worker.db import get_db

        started = perf_counter()
        old = {message.id: message for message in saved.messages} if saved else {}
        text = "\n".join(m.text for m in messages if m.text and m.text.strip())
        previous_text = "\n".join(
            previous.text
            for message in messages
            if (previous := old.get(message.id)) is not None
            and previous.text
            and previous.text.strip()
        )
        cards: list[ClothDescription] | None = None
        categories: Sequence[Category] = ()
        pricing: PricingAnalysis | None = None
        listing_reason = None
        text_type = (saved.text_type if saved else None) or "other"
        was_pricing = text_type in ("price", "sale")
        # Only compare texts of surviving messages: losing an album caption alone is not a sale.
        if was_pricing and saved is not None:
            # Deleting an album caption can invalidate the event even if the surviving
            # texts are unchanged (unlike the stock status of a partial album).
            previous_text = "\n".join(
                m.text
                for m in saved.messages
                if not m.deleted and m.text and m.text.strip()
            )
        if stale():
            raise _ChangedWhileProcessing

        if messages and (saved is None or text != previous_text):
            text_type = (await analyze_type(text)).text_type if text else "other"
            if stale():
                raise _ChangedWhileProcessing
            cards = []
            # Even if an edit leaves just one visible lot, use multi-lot matching for old UUIDs.
            extract_multiple = text_type == "multiple_clothes" or (
                saved is not None
                and saved.text_type == "multiple_clothes"
                and text_type in ("cloth_description", "sold")
            )
            # An already saved single lot cannot need a new category on edit.
            has_single_lot = saved is not None and len(saved.posts) == 1
            if extract_multiple or (
                text_type == "cloth_description" and not has_single_lot
            ):
                categories = await load_leaf_categories()
                if stale():
                    raise _ChangedWhileProcessing
            if extract_multiple:
                cards = await analyze_text(
                    text, "multiple_clothes", categories=categories
                )
                if not cards:
                    listing_reason = "no_eligible_lots"
            elif text_type == "cloth_description":
                card = await analyze_text(text, text_type, categories=categories)
                has_price, has_contact = (
                    bool(card.price.strip()),
                    bool(card.sailer.strip()),
                )
                if has_price and has_contact:
                    cards = [card]
                else:
                    listing_reason = (
                        "missing_price_and_contact"
                        if not (has_price or has_contact)
                        else "missing_contact"
                        if has_price
                        else "missing_price"
                    )
            else:
                listing_reason = "non_listing_type" if text else "no_text"
            log.debug(
                "telegram.classification",
                outcome="analyzed" if text else "skipped",
                text_type=text_type,
                extracted_lots=len(cards),
                listing_reason=listing_reason,
            )
        elif messages:
            log.debug(
                "telegram.classification",
                outcome="skipped",
                reason="text_unchanged",
                text_type=text_type,
            )

        if messages and text_type in ("price", "sale") and not (saved and saved.posts):
            reply_ids = {
                m.reply_to_message_id
                for m in messages
                if m.reply_to_message_id is not None
            }
            external_reply = any(m.external_reply for m in messages)
            old_replies = {
                m.reply_to_message_id
                for m in old.values()
                if not m.deleted and m.reply_to_message_id is not None
            }
            if (
                saved is None
                or not saved.pricing_checked
                or cards is not None
                or reply_ids != old_replies
                or external_reply
                != any(m.external_reply for m in old.values() if not m.deleted)
            ):
                with log_context(db_operation="channel.pricing_context"):
                    async with get_db() as session:
                        channel = await ChannelRepository(session).get_channel_by_id(
                            channel_id
                        )
                if channel is None:
                    raise RuntimeError("Исходный канал не найден")
                if stale():
                    raise _ChangedWhileProcessing
                first = messages[0]
                first_id, published_at = first.id, first.published_at
                if (
                    saved is not None
                    and saved.first_message_id is not None
                    and saved.first_message_id <= first.id
                ):
                    first_id = saved.first_message_id
                    published_at = saved.published_at or published_at
                pricing = await analyze_pricing(
                    text,
                    text_type,
                    channel,
                    first_id,
                    published_at,
                    reply_ids=reply_ids,
                    external_reply=external_reply,
                )
            else:
                log.debug(
                    "pricing.analysis", outcome="skipped", reason="already_checked"
                )
        elif messages and was_pricing and cards is not None:
            # If an edit reclassifies the source, its old price event no longer applies.
            pricing = PricingAnalysis(None)

        if stale():
            raise _ChangedWhileProcessing
        category_ids: dict[int, int] = {}
        text_categories = 0
        uncategorized_lots = 0
        photos = None
        has_saved_media_or_lots = bool(saved and (saved.posts or saved.photos))
        if messages and (cards or has_saved_media_or_lots):
            multiple = text_type == "multiple_clothes" or (
                saved is not None and saved.text_type == "multiple_clothes"
            )
            with log_context(
                first_message_id=(saved.first_message_id if saved else None)
                or messages[0].id
            ):
                additions = (
                    preview_lot_additions(
                        saved.posts if saved else [],
                        cards,
                        saved_source_text(saved) if saved else "",
                        text,
                        multiple=multiple,
                    )
                    if cards
                    else []
                )
                allowed = {category.id for category in categories if category.id > 0}
                category_ids = {
                    position: card.category_id
                    for position, card in additions
                    if isinstance(card, CategorizedClothDescription)
                    and card.category_id is not None
                    and card.category_id in allowed
                }
                text_categories = len(category_ids)
                for position, kind in category_ids.items():
                    log.debug(
                        "lot.category",
                        outcome="resolved",
                        source="text",
                        lot_position=position,
                        category_id=kind,
                    )
                if stale():
                    raise _ChangedWhileProcessing

                if (categories and additions) or has_saved_media_or_lots:
                    listing_media = await self._prepare_listing_photos(
                        messages,
                        saved,
                        album_lots=_album_lot_hints(saved, cards) if multiple else None,
                        refresh_assignments=cards is not None,
                        deleted=deleted,
                    )
                    if stale():
                        raise _ChangedWhileProcessing
                    unresolved = {
                        position for position, _ in additions
                    } - category_ids.keys()
                    if categories and unresolved:
                        category_ids.update(
                            await self._categories_from_photos(
                                listing_media,
                                categories,
                                unresolved,
                                multiple=multiple,
                                has_saved_lots=bool(saved and saved.posts),
                                stale=stale,
                            )
                        )
                    if stale():
                        raise _ChangedWhileProcessing
                    if category_ids or has_saved_media_or_lots:
                        photos = await self._store_listing_photos(
                            listing_media, saved, messages[0]
                        )
                uncategorized_lots = len(additions) - len(category_ids)
                if (
                    uncategorized_lots
                    and not category_ids
                    and not (saved and saved.posts)
                ):
                    listing_reason = "category_unavailable"
        if stale():
            raise _ChangedWhileProcessing

        metadata_changed = bool(
            saved
            and messages
            and (
                saved.grouped_id != messages[0].grouped_id or saved.published_at is None
            )
        )
        source_ids = {message.id for message in messages}
        new = source_ids - old.keys()
        edited = {
            m.id
            for m in messages
            if (prior := old.get(m.id)) is not None
            and (
                prior.edit_date,
                prior.text,
                prior.reply_to_message_id,
                bool(prior.external_reply),
            )
            != (m.edit_date, m.text or None, m.reply_to_message_id, m.external_reply)
        }
        newly_deleted = {id_ for id_ in deleted & old.keys() if not old[id_].deleted}
        changed = (
            metadata_changed
            or cards is not None
            or pricing is not None
            or photos is not None
            or bool(new or edited or newly_deleted)
        )
        publication_id = saved.id if saved else None
        first_id = (
            saved.first_message_id if saved else messages[0].id if messages else None
        )
        action = "watermark_only"
        if changed or through is not None:
            with log_context(
                db_operation="publication.apply",
                channel_id=channel_id,
                first_message_id=first_id,
            ):
                async with get_db() as session:
                    if stale():
                        raise _ChangedWhileProcessing
                    publications = PublicationService(session)
                    if saved is not None and changed:
                        await publications.revise(
                            saved,
                            messages,
                            deleted,
                            text_type,
                            cards=cards,
                            category_ids=category_ids,
                            photos=photos,
                            pricing=pricing,
                        )
                        action = "revised" if messages else "deleted"
                    elif saved is None and messages:
                        publication_id = await publications.save(
                            messages,
                            text_type,
                            cards=cards or [],
                            category_ids=category_ids,
                            photos=photos or [],
                            pricing=pricing,
                        )
                        action = (
                            "created" if publication_id is not None else "duplicate"
                        )
                    if through is not None:
                        await ChannelRepository(session).change_watermark(
                            channel_id, through
                        )
                    # Check after flushing but before COMMIT. A newer revision invalidates the draft.
                    await session.flush()
                    log.debug(
                        "telegram.publication",
                        outcome="staged",
                        action=action,
                        publication_id=publication_id,
                        through_id=through,
                    )
                    if stale():
                        raise _ChangedWhileProcessing
                log.info(
                    "telegram.publication",
                    outcome="committed",
                    action=action,
                    publication_id=publication_id,
                    text_type=text_type,
                    through_id=through,
                    message_count=len(messages),
                    newly_deleted=len(newly_deleted),
                    listing_reason=listing_reason,
                    categories_from_text=text_categories,
                    categories_from_photos=len(category_ids) - text_categories,
                    lots_skipped_without_category=uncategorized_lots,
                    elapsed_ms=elapsed_ms(started),
                )

        # Report message outcomes after the transaction exits; an unchanged album member
        # is not itself an edit just because another member of the publication changed.
        for id_ in sorted(source_ids | deleted):
            if id_ in newly_deleted:
                outcome, reason = "deleted", None
            elif id_ in deleted:
                outcome, reason = (
                    "skipped",
                    "already_deleted" if id_ in old else "unknown_deleted_message",
                )
            elif action == "duplicate":
                outcome, reason = "skipped", "duplicate_publication"
            elif id_ in new:
                outcome, reason = "stored", None
            elif id_ in edited:
                outcome, reason = "edited", None
            else:
                outcome, reason = "skipped", "unchanged_snapshot"
            log.info(
                "telegram.message",
                channel_id=channel_id,
                message_id=id_,
                outcome=outcome,
                reason=reason,
                publication_id=publication_id,
                text_type=text_type,
                listing_reason=listing_reason,
            )

    async def _prepare_listing_photos(
        self,
        messages: list[MessageSnap],
        saved: Publication | None,
        *,
        album_lots: list[PhotoLotHint] | None,
        refresh_assignments: bool,
        deleted: set[int],
    ) -> _ListingMedia:
        sources = [
            (msg.id, media.photo.id, media)
            for msg in messages
            for media in msg.images
            if isinstance(media.photo, tl.Photo)
        ]
        previous = saved.photos if saved is not None else []
        previous_order = [
            (photo.message_id, photo.telegram_photo_id) for photo in previous
        ]
        source_order = [(message_id, photo_id) for message_id, photo_id, _ in sources]
        anchor_cover = bool(
            sources
            and album_lots is not None
            and should_anchor_cover(saved, sources[0][0], deleted)
        )
        fixed: dict[int, int] = {}
        candidates: list[int] = []
        if album_lots:
            lot_positions = {p.id: p.position for p in saved.posts} if saved else {}
            linked = {
                (p.message_id, p.telegram_photo_id): lot_positions[lot_id]
                for p in previous
                if (lot_id := p.post_id) is not None and lot_id in lot_positions
            }
            for number, key in enumerate(source_order, start=1):
                if number == 1 and anchor_cover:
                    fixed[number] = album_lots[0].position
                elif key in linked:
                    fixed[number] = linked[key]
                else:
                    candidates.append(number)
        needs_match = bool(
            candidates
            and (refresh_assignments or set(source_order) - set(previous_order))
        )
        listing = _ListingMedia(sources, anchor_cover=anchor_cover)
        if source_order == previous_order and not needs_match and not anchor_cover:
            log.debug(
                "telegram.media",
                outcome="skipped",
                reason="unchanged_photo_order",
                photos=len(sources),
            )
            return listing
        listing.changed = True

        if needs_match and album_lots:
            # A failed match must not remove the cover or block text-classified lots.
            try:
                async with asyncio.timeout(20):
                    context = {photo_id: media for _, photo_id, media in sources}
                    await asyncio.gather(
                        *(
                            self._listing_image(listing, photo_id, media)
                            for photo_id, media in context.items()
                        )
                    )
                    listing.assignments = await match_album_photos(
                        [listing.downloaded[photo_id] for _, photo_id, _ in sources],
                        album_lots,
                        fixed,
                        candidates,
                    )
            except Exception as error:  # noqa: BLE001 - album matching is optional
                log.warning(
                    "telegram.photo_assignment",
                    outcome="skipped",
                    reason="vision_unavailable",
                    error_type=type(error).__name__,
                )
            else:
                log.info(
                    "telegram.photo_assignment",
                    outcome="analyzed",
                    lots=len(album_lots),
                    fixed=len(fixed),
                    matched=len(listing.assignments),
                    unassigned=len(candidates) - len(listing.assignments),
                )
        return listing

    async def _listing_image(
        self, listing: _ListingMedia, photo_id: int, media: tl.MessageMediaPhoto
    ) -> ImageSnap:
        if (image := listing.downloaded.get(photo_id)) is None:
            image = await self.client_service.download_image(media)
            listing.downloaded[photo_id] = image
        return image

    async def _store_listing_photos(
        self, listing: _ListingMedia, saved: Publication | None, first: MessageSnap
    ) -> list[StoredPhoto] | None:
        if not listing.changed:
            return None
        keys = {
            photo.telegram_photo_id: photo.s3_key
            for photo in (saved.photos if saved else ())
            if photo.telegram_photo_id is not None
        }
        missing = {
            photo_id: media
            for _, photo_id, media in listing.sources
            if photo_id not in keys
        }
        if missing:
            from worker.s3 import s3_put_image

            images = await asyncio.gather(
                *(
                    self._listing_image(listing, photo_id, media)
                    for photo_id, media in missing.items()
                )
            )
            first_id = (
                min(first.id, saved.first_message_id or first.id) if saved else first.id
            )
            uploaded = await asyncio.gather(
                *(
                    asyncio.to_thread(
                        s3_put_image,
                        image.bytes,
                        first.channel_id,
                        first_id,
                        image.image_id,
                    )
                    for image in images
                )
            )
            keys.update(zip(missing, uploaded, strict=True))
        log.debug(
            "telegram.media",
            outcome="prepared",
            photos=len(listing.sources),
            uploaded=len(missing),
        )
        return [
            StoredPhoto(
                message_id, photo_id, keys[photo_id], listing.assignments.get(number)
            )
            for number, (message_id, photo_id, _) in enumerate(listing.sources, start=1)
        ]

    async def _categories_from_photos(
        self,
        listing: _ListingMedia,
        categories: Sequence[Category],
        unresolved: set[int],
        *,
        multiple: bool,
        has_saved_lots: bool,
        stale: Callable[[], bool],
    ) -> dict[int, int]:
        owned: dict[int, dict[int, tl.MessageMediaPhoto]] = {}
        if multiple:
            for number, (_, photo_id, media) in enumerate(listing.sources, start=1):
                # The cover pin applies to the first lot. Other new associations
                # reference *old* UUIDs during revisions, not reused positions.
                position = None if has_saved_lots else listing.assignments.get(number)
                if number == 1 and listing.anchor_cover:
                    position = 1
                if position is not None and position in unresolved:
                    owned.setdefault(position, {})[photo_id] = media
        elif 1 in unresolved and listing.sources:
            owned[1] = {photo_id: media for _, photo_id, media in listing.sources}

        allowed = {category.id for category in categories}

        async def classify(
            position: int, sources: dict[int, tl.MessageMediaPhoto]
        ) -> tuple[int, int | None]:
            with log_context(lot_position=position):
                try:
                    async with asyncio.timeout(15):
                        images = await asyncio.gather(
                            *(
                                self._listing_image(listing, photo_id, media)
                                for photo_id, media in sources.items()
                            )
                        )
                        if stale():
                            return position, None
                        result = await analyze_images(
                            images,
                            categories=categories,
                            max_attempts=1,
                        )
                except Exception as error:  # noqa: BLE001 - keep the rest of the import running
                    log.warning(
                        "lot.category",
                        outcome="skipped",
                        source="photo",
                        reason="vision_unavailable",
                        error_type=type(error).__name__,
                    )
                    return position, None
                kind = (
                    result.clothes_type
                    if result is not None
                    and result.image_numbers
                    and result.clothes_type in allowed
                    else None
                )
                log.debug(
                    "lot.category",
                    outcome="resolved" if kind is not None else "unknown",
                    source="photo",
                    category_id=kind,
                )
                return position, kind

        resolved = {}
        for batch in batched(owned.items(), 3):
            if stale():
                raise _ChangedWhileProcessing
            for position, kind in await asyncio.gather(
                *(classify(*lot) for lot in batch)
            ):
                if kind is not None:
                    resolved[position] = kind
        return resolved


def _album_lot_hints(
    saved: Publication | None, cards: list[ClothDescription] | None
) -> list[PhotoLotHint]:
    if saved is None or not saved.posts:
        return [
            PhotoLotHint(position, card.name, card.brand, card.description)
            for position, card in enumerate(cards or [], start=1)
        ]
    # The writer reconciles edited lots by identity, not by model order. Avoid deriving
    # new photo links from stale descriptions if the visual lot list is also being edited.
    if cards is not None and Counter(
        (p.name, p.brand, p.description) for p in saved.posts
    ) != Counter((c.name, c.brand, c.description) for c in cards):
        log.debug("telegram.photo_assignment", outcome="skipped", reason="lots_changed")
        return []
    return [
        PhotoLotHint(p.position, p.name, p.brand, p.description)
        for p in sorted(saved.posts, key=lambda post: post.position)
    ]


def _log_skipped_messages(ids: Iterable[int], reason: str) -> None:
    for id_ in sorted(ids):
        log.info("telegram.message", message_id=id_, outcome="skipped", reason=reason)


def _same_channel_reply(message: TelegramMessage, channel_id: int) -> int | None:
    reply = message.reply_to
    if not isinstance(reply, tl.MessageReplyHeader) or reply.reply_to_scheduled:
        return None
    if (
        reply.reply_to_peer_id is not None
        and get_peer_id(reply.reply_to_peer_id) != channel_id
    ):
        return None
    reply_id = reply.reply_to_msg_id
    return reply_id if reply_id is not None and 0 < reply_id < message.id else None


def _rich_text(node: tl.TypeRichText | str | None) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, tl.TextConcat):
        return "".join(_rich_text(part) for part in node.texts)
    if isinstance(node, tl.TextUrl):
        # Hidden link destinations are needed for seller contacts and same-channel price references.
        label = _rich_text(node.text)
        return f"{label} ({node.url})" if label and label != node.url else node.url
    return _rich_text(getattr(node, "text", None)) if node is not None else ""


def _parse_rich(rich: tl.RichMessage) -> tuple[str, list[tl.MessageMediaPhoto]]:
    photos = {photo.id: photo for photo in rich.photos if isinstance(photo, tl.Photo)}
    images: list[tl.MessageMediaPhoto] = []
    lines: list[str] = []

    def add(node: tl.TypeRichText | str | None) -> None:
        if text := _rich_text(node).strip():
            lines.append(text)

    def walk(block) -> None:
        add(getattr(block, "title", None))
        add(getattr(block, "text", None))

        if isinstance(block, tl.PageBlockPhoto):
            if (photo := photos.get(block.photo_id)) is not None:
                images.append(tl.MessageMediaPhoto(photo=photo, spoiler=block.spoiler))
        elif isinstance(block, tl.PageBlockCover):
            walk(block.cover)

        for child_field in ("blocks", "items"):
            for child in getattr(block, child_field, ()):
                walk(child)

        caption = getattr(block, "caption", None)
        if isinstance(caption, tl.PageCaption):
            add(caption.text)
            add(caption.credit)
        else:
            add(caption)

    for block in rich.blocks:
        walk(block)

    return "\n".join(lines), images
