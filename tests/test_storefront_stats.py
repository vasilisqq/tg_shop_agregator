import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from stat import S_IMODE
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from worker.monitor import create_app
from worker.storefront import app
from worker.storefront_stats import (
    EVENT_HEADER,
    EVENTS_ROUTE,
    REPORT_DAYS,
    StorefrontEvent,
    initialize_stats,
    read_stats,
    record_event,
)

NOW = datetime(2026, 12, 8, 0, 1, tzinfo=UTC)
TODAY = NOW.date()


def test_daily_stats_are_durable_and_concurrent_writers_do_not_lose_increments(
    tmp_path,
):
    path = tmp_path / "daily #counts.sqlite3"
    assert read_stats(path, TODAY) is None
    assert not path.exists()  # A panel read must not initialize the store.

    initialize_stats(path)
    assert S_IMODE(path.stat().st_mode) == 0o600
    empty = read_stats(path, TODAY)
    assert empty is not None and all(v == 0 for v in empty[0].counts.values())

    yesterday = TODAY - timedelta(days=1)
    with ThreadPoolExecutor(max_workers=4) as pool:
        increments = [
            pool.submit(record_event, path, StorefrontEvent.PRODUCT_OPEN, TODAY)
            for _ in range(20)
        ]
        for write in increments:
            write.result()
    record_event(path, StorefrontEvent.SELLER_CLICK, yesterday)
    record_event(
        path, StorefrontEvent.CHANNEL_CLICK, TODAY - timedelta(days=REPORT_DAYS)
    )
    record_event(path, StorefrontEvent.CATALOG_OPEN, TODAY + timedelta(days=1))

    initialize_stats(path)  # Reopening the service doesn't reset the SQLite file.
    days = read_stats(path, TODAY)
    assert days is not None and len(days) == REPORT_DAYS
    assert days[0].day == TODAY and days[0].counts[StorefrontEvent.PRODUCT_OPEN] == 20
    assert days[1].day == yesterday
    assert days[1].counts[StorefrontEvent.SELLER_CLICK] == 1
    assert sum(sum(day.counts.values()) for day in days) == 21


@pytest.mark.asyncio
async def test_public_events_feed_the_private_usage_panel(
    tmp_path, monkeypatch, caplog
):
    path = tmp_path / "daily.sqlite3"
    monkeypatch.setattr(app.state, "stats_path", path, raising=False)
    monkeypatch.setattr(app.state, "stats_slot", asyncio.Semaphore(1), raising=False)
    monkeypatch.setattr(
        "worker.storefront.datetime", SimpleNamespace(now=lambda zone: NOW)
    )
    monkeypatch.setattr("worker.monitor.time", lambda: NOW.timestamp())

    def unexpected_snapshot(_request):
        pytest.fail("Collecting and reporting stats must not open the catalog DB")

    monkeypatch.setattr("worker.storefront._snapshot", unexpected_snapshot)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="https://shop.test"
    ) as web:
        assert (await web.get("/")).status_code == 200
        assert (await web.get("/usage")).status_code == 404
        assert (await web.get(EVENTS_ROUTE)).status_code == 405
        assert not path.exists()  # GETs and crawlers cannot create counters.

        rejected = [
            ({}, 400),
            ({EVENT_HEADER: "private_unknown_marker"}, 400),
            ({EVENT_HEADER: "catalog_open", "Sec-Fetch-Site": "cross-site"}, 403),
            ({EVENT_HEADER: "catalog_open", "Sec-Fetch-Site": "same-site"}, 403),
            ({EVENT_HEADER: "catalog_open", "Sec-Purpose": "prefetch;prerender"}, 403),
            ({EVENT_HEADER: "catalog_open", "Purpose": "prefetch"}, 403),
        ]
        for headers, expected in rejected:
            response = await web.post(EVENTS_ROUTE, headers=headers)
            assert response.status_code == expected and not response.content
        preflight = await web.options(
            EVENTS_ROUTE,
            headers={
                "Origin": "https://unrelated.test",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": EVENT_HEADER.lower(),
            },
        )
        assert "access-control-allow-origin" not in preflight.headers
        assert not path.exists()

        for event in StorefrontEvent:
            response = await web.post(
                EVENTS_ROUTE,
                headers={
                    EVENT_HEADER: event,
                    "Sec-Fetch-Site": "same-origin",
                    "User-Agent": "private_agent_marker",
                    "Cookie": "key=private_cookie_marker",
                    "Referer": "https://shop.test/?q=private_referrer_marker",
                },
            )
            assert response.status_code == 204 and not response.content
            assert response.headers["Cache-Control"] == "no-store"
        legacy = await web.post(EVENTS_ROUTE, headers={EVENT_HEADER: "catalog_open"})
        assert legacy.status_code == 204  # Telegram WebViews may omit Fetch Metadata.
    assert b"private_" not in path.read_bytes() and "private_" not in caplog.text

    record_event(path, StorefrontEvent.PRODUCT_OPEN, TODAY - timedelta(days=1))
    panel = create_app(tmp_path / "absent-worker.json", storefront_stats_path=path)
    async with AsyncClient(
        transport=ASGITransport(panel), base_url="http://127.0.0.1"
    ) as web:
        reply = await web.get("/usage")
        assert reply.status_code == 200 and reply.headers["Cache-Control"] == "no-store"
        assert "Нет данных от воркера" in reply.text
        assert "Статистика витрины" in reply.text
        assert all(
            label in reply.text
            for label in (
                "Открытия каталога",
                "Открытия карточек",
                "Написать продавцу",
                "Посмотреть в канале",
            )
        )
        for label, counts in (
            ("Последние 7 дней", (2, 2, 1, 1)),
            ("Сегодня · 08.12.2026", (2, 1, 1, 1)),
            ("07.12.2026", (0, 1, 0, 0)),
        ):
            cells = "".join(f"<td>{count}</td>" for count in counts)
            assert f"{label}</th>{cells}" in reply.text
        forbidden = await web.get("/usage", headers={"Host": "untrusted.test"})
        assert forbidden.status_code == 400
        no_ingest = await web.post(EVENTS_ROUTE, headers={EVENT_HEADER: "catalog_open"})
        assert no_ingest.status_code == 404


@pytest.mark.asyncio
async def test_statistics_failure_is_independent_from_the_storefront_and_panel(
    tmp_path, monkeypatch, caplog
):
    path = tmp_path / "private_path_marker.sqlite3"
    path.write_text("private_file_marker")
    monkeypatch.setattr(app.state, "stats_path", path, raising=False)
    monkeypatch.setattr(app.state, "stats_slot", asyncio.Semaphore(1), raising=False)

    async with AsyncClient(
        transport=ASGITransport(app), base_url="https://shop.test"
    ) as web:
        event = await web.post(EVENTS_ROUTE, headers={EVENT_HEADER: "catalog_open"})
        assert event.status_code == 503 and not event.content
        assert (await web.get("/")).status_code == 200

    panel = create_app(tmp_path / "worker.json", storefront_stats_path=path)
    async with AsyncClient(
        transport=ASGITransport(panel), base_url="http://127.0.0.1"
    ) as web:
        usage = await web.get("/usage")
        assert usage.status_code == 200
        assert "Расходы и лимиты" in usage.text
        assert "Статистика пока недоступна" in usage.text
        assert "private_" not in usage.text and "private_" not in caplog.text
