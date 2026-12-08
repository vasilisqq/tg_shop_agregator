"""Daily buyer counters, isolated from the catalog DB and worker snapshot."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from os import getenv
from pathlib import Path

EVENTS_ROUTE = "/api/v1/events"
EVENT_HEADER = "X-Storefront-Event"
REPORT_DAYS = 7
_BUSY_TIMEOUT = 0.25


class StorefrontEvent(StrEnum):
    CATALOG_OPEN = "catalog_open"
    PRODUCT_OPEN = "product_open"
    SELLER_CLICK = "seller_click"
    CHANNEL_CLICK = "channel_click"


@dataclass(frozen=True, slots=True)
class DailyStorefrontStats:
    day: date
    counts: dict[StorefrontEvent, int]


def stats_path() -> Path | None:
    value = getenv("STOREFRONT_STATS_PATH")
    return Path(value).absolute() if value else None


@contextmanager
def _writer(path: Path) -> Iterator[sqlite3.Connection]:
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=_BUSY_TIMEOUT)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS daily_events (
                day TEXT NOT NULL,
                event TEXT NOT NULL CHECK (event IN (
                    'catalog_open', 'product_open', 'seller_click', 'channel_click'
                )),
                count INTEGER NOT NULL CHECK (count > 0),
                PRIMARY KEY (day, event)
            ) STRICT, WITHOUT ROWID
        """)
        yield db


def initialize_stats(path: Path) -> None:
    with _writer(path):
        pass


def record_event(path: Path, event: StorefrontEvent, day: date) -> None:
    with _writer(path) as db:
        db.execute(
            """INSERT INTO daily_events (day, event, count) VALUES (?, ?, 1)
               ON CONFLICT (day, event) DO UPDATE SET count = count + 1""",
            (day.isoformat(), event),
        )


def read_stats(path: Path, today: date) -> list[DailyStorefrontStats] | None:
    days = [today - timedelta(days=offset) for offset in range(REPORT_DAYS)]
    counts = {day.isoformat(): dict.fromkeys(StorefrontEvent, 0) for day in days}
    try:
        # The monitor never creates, updates or recovers the writer's database.
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=_BUSY_TIMEOUT)) as db:
            db.execute("PRAGMA trusted_schema = OFF")
            rows = db.execute(
                "SELECT day, event, count FROM daily_events WHERE day BETWEEN ? AND ?",
                (days[-1].isoformat(), today.isoformat()),
            )
            for day, event, count in rows:
                if day not in counts or type(count) is not int or count < 1:
                    return None
                counts[day][StorefrontEvent(event)] = count
    except (OSError, sqlite3.Error, ValueError):
        return None
    return [DailyStorefrontStats(day, counts[day.isoformat()]) for day in days]
