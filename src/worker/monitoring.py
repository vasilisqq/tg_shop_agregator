"""A bounded, private snapshot of worker health and selected structured outcomes."""

import asyncio
import json
import logging
import os
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from typing import TypedDict

from pydantic import ValidationError

from worker.observability import EventLogger
from worker.usage import (
    LocalUsage,
    Probe,
    ProxyAPIBalance,
    S3Occupancy,
    UsageLedger,
    UsageSnapshot,
    collect_usage,
)

HEARTBEAT_SECONDS = 5
STALE_SECONDS = 20
EVENT_LIMIT = 50
DEFAULT_STATUS_PATH = Path("data/monitor/worker.json")
_MAX_SNAPSHOT_BYTES = 64 * 1024

_OUTCOMES = {
    "telegram.message": (
        "stored",
        "edited",
        "deleted",
        "skipped",
        "failed",
        "cancelled",
    ),
    "telegram.publication": ("committed", "retry"),
    "telegram.history": ("started", "completed"),
    "telegram.reconcile": ("started", "completed"),
    "rabbit.sync_task": ("completed", "failed", "cancelled"),
    "db.transaction": ("commit_not_confirmed",),
}
_REASONS = frozenset(
    {
        "service_or_empty_message",
        "before_sync_start",
        "unknown_deleted_message",
        "already_deleted",
        "duplicate_publication",
        "unchanged_snapshot",
        "revision_changed",
        "changed_during_commit",
        "no_posts_after_offset",
    }
)
_LISTING_REASONS = frozenset(
    {
        "no_eligible_lots",
        "missing_price_and_contact",
        "missing_price",
        "missing_contact",
        "non_listing_type",
        "no_text",
    }
)
log = EventLogger(__name__)


class Phase(StrEnum):
    STARTING = "starting"
    READY = "ready"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class Outcome(TypedDict):
    at: int
    event: str
    channel_id: int
    message_id: int | None
    source: str | None
    outcome: str
    reason: str | None
    listing_reason: str | None


class Snapshot(TypedDict):
    phase: Phase
    updated_at: int
    telegram: bool | None
    rabbit: bool | None
    events: list[Outcome]
    usage: UsageSnapshot | None


def status_path() -> Path | None:
    value = os.getenv("WORKER_STATUS_PATH")
    return Path(value) if value else None


def _integer(value: object, lower: int, upper: int) -> int | None:
    return value if type(value) is int and lower <= value <= upper else None


def _label(value: object, allowed: Collection[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _outcome(event: object, fields: object, at: object) -> Outcome | None:
    # Project both logs and on-disk data: no message bodies, formatted logs or free text.
    if (
        not isinstance(event, str)
        or event not in _OUTCOMES
        or not isinstance(fields, dict)
    ):
        return None
    timestamp = _integer(at, 0, 253402300799)
    channel = _integer(fields.get("channel_id"), -(2**63), -1)
    message = _integer(fields.get("message_id"), 1, 2**31 - 1)
    outcome = _label(fields.get("outcome"), _OUTCOMES[event])
    if timestamp is None or channel is None or outcome is None:
        return None
    if (
        event in ("telegram.message", "telegram.publication", "db.transaction")
        and message is None
    ):
        return None
    return Outcome(
        at=timestamp,
        event=event,
        channel_id=channel,
        message_id=message,
        source=_label(fields.get("source"), ("history", "live", "reconcile")),
        outcome=outcome,
        reason=_label(fields.get("reason"), _REASONS),
        listing_reason=_label(fields.get("listing_reason"), _LISTING_REASONS),
    )


def read_snapshot(path: Path) -> Snapshot | None:
    try:
        with path.open("rb") as file:
            data = file.read(_MAX_SNAPSHOT_BYTES + 1)
        if len(data) > _MAX_SNAPSHOT_BYTES:
            return None
        raw = json.loads(data)
        if not isinstance(raw, dict):
            return None
        phase = Phase(raw.get("phase"))
    except (OSError, ValueError, RecursionError):
        return None

    updated_at = _integer(raw.get("updated_at"), 0, 253402300799)
    if updated_at is None:
        return None
    telegram, rabbit = raw.get("telegram"), raw.get("rabbit")
    if phase is Phase.READY and (telegram is not True or rabbit is not True):
        return None
    try:
        usage = UsageSnapshot.model_validate(raw.get("usage"))
    except ValidationError:
        # Missing or malformed spending data must not hide worker health or appear as zero usage.
        usage = None
    events = raw.get("events")
    return Snapshot(
        phase=phase,
        updated_at=updated_at,
        telegram=telegram if isinstance(telegram, bool) else None,
        rabbit=rabbit if isinstance(rabbit, bool) else None,
        events=[
            event
            for row in (events[:EVENT_LIMIT] if isinstance(events, list) else [])
            if isinstance(row, dict)
            and (event := _outcome(row.get("event"), row, row.get("at"))) is not None
        ],
        usage=usage,
    )


def worker_state(snapshot: Snapshot | None, now: float) -> str:
    if snapshot is None:
        return "offline"
    phase = snapshot["phase"]
    if phase not in (Phase.STOPPED, Phase.FAILED):
        age = now - snapshot["updated_at"]
        if age >= STALE_SECONDS or age < -HEARTBEAT_SECONDS:
            return "stale"
    return phase.value


def _write_snapshot(path: Path, snapshot: Snapshot) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            usage = snapshot["usage"]
            data = {
                **snapshot,
                "usage": usage.model_dump() if usage is not None else None,
            }
            json.dump(data, file, separators=(",", ":"))
        # Publish whole snapshots, including when the reader opens one during the write.
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class WorkerMonitor(logging.Handler):
    def __init__(self, path: Path, saved_usage: LocalUsage | None = None) -> None:
        # DEBUG includes skipped updates from channels that the operator never selected.
        super().__init__(logging.INFO)
        self.path = path
        self.check_connections: Callable[[], Awaitable[tuple[bool, bool]]] | None = None
        self.stopping = False
        self.ledger = UsageLedger(saved_usage)
        self.s3 = Probe[S3Occupancy]()
        self.s3_limit_bytes: int | None = None
        self.proxyapi = Probe[ProxyAPIBalance]()
        self._events: deque[Outcome] = deque(maxlen=EVENT_LIMIT)
        self._write_failed = False

    def emit(self, record: logging.LogRecord) -> None:
        event = _outcome(
            getattr(record, "catalog_event", None),
            getattr(record, "catalog_fields", None),
            int(record.created),
        )
        if event is not None:
            self._events.appendleft(event)

    async def publish(
        self, phase: Phase, telegram: bool | None = None, rabbit: bool | None = None
    ) -> None:
        self.acquire()
        try:
            events = list(self._events)
        finally:
            self.release()
        usage = UsageSnapshot(
            local=self.ledger.snapshot(),
            s3=self.s3.model_copy(deep=True),
            s3_limit_bytes=self.s3_limit_bytes,
            proxyapi=self.proxyapi.model_copy(deep=True),
        )
        snapshot = Snapshot(
            phase=phase,
            updated_at=int(time()),
            telegram=telegram,
            rabbit=rabbit,
            events=events,
            usage=usage,
        )
        try:
            await asyncio.to_thread(_write_snapshot, self.path, snapshot)
        except OSError as error:
            if not self._write_failed:
                log.warning(
                    "monitor.snapshot",
                    outcome="failed",
                    error_type=type(error).__name__,
                )
            self._write_failed = True
        else:
            self._write_failed = False

    async def heartbeat(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            telegram = rabbit = None
            check = self.check_connections
            if self.stopping:
                phase = Phase.STOPPING
            elif check is None:
                phase = Phase.STARTING
            else:
                try:
                    async with asyncio.timeout(2):
                        telegram, rabbit = await check()
                except Exception as error:  # noqa: BLE001 - monitoring must not break the worker
                    log.warning(
                        "monitor.connections",
                        outcome="failed",
                        error_type=type(error).__name__,
                    )
                phase = Phase.READY if telegram and rabbit else Phase.DEGRADED
            await self.publish(phase, telegram, rabbit)
            try:
                await asyncio.wait_for(stop.wait(), HEARTBEAT_SECONDS)
            except TimeoutError:
                pass


@asynccontextmanager
async def watch_worker(path: Path | None) -> AsyncIterator[WorkerMonitor | None]:
    if path is None:
        yield None
        return

    previous = await asyncio.to_thread(read_snapshot, path)
    saved = previous["usage"] if previous is not None else None
    # Recover only local counters; a new process may be using a different bucket or key.
    monitor = WorkerMonitor(path, saved.local if saved is not None else None)
    root = logging.getLogger()
    root.addHandler(monitor)
    try:
        await monitor.publish(Phase.STARTING)
        stop = asyncio.Event()
        task = asyncio.create_task(monitor.heartbeat(stop), name="worker-heartbeat")
        terminal = Phase.STOPPED
        try:
            with collect_usage(monitor.ledger):
                yield monitor
        except Exception:
            terminal = Phase.FAILED
            raise
        finally:
            # Join the writer instead of cancelling to_thread; no old heartbeat may overwrite shutdown.
            stop.set()
            await task
            await monitor.publish(terminal)
    finally:
        root.removeHandler(monitor)
        monitor.close()


if __name__ == "__main__":
    snapshot = read_snapshot(status_path() or DEFAULT_STATUS_PATH)
    raise SystemExit(0 if worker_state(snapshot, time()) == Phase.READY else 1)
