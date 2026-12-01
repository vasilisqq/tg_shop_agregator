import asyncio
import json
import logging
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from worker import monitoring
from worker.main import main
from worker.monitor import create_app
from worker.monitoring import (
    EVENT_LIMIT,
    STALE_SECONDS,
    Phase,
    read_snapshot,
    watch_worker,
    worker_state,
)
from worker.observability import EventLogger, log_context
from worker.settings import UsageSettings
from worker.usage import (
    PROXYAPI_BALANCE_SECONDS,
    FailedCheck,
    KeyBudget,
    ProxyAPIBalance,
    S3Occupancy,
    record_llm_usage,
    record_s3_upload,
)

CHANNEL = -1000000000042


@pytest.mark.asyncio
async def test_worker_heartbeat_runs_with_no_messages_and_tracks_connection_changes(
    tmp_path, monkeypatch
):
    path = tmp_path / "worker.json"
    monkeypatch.setenv("WORKER_STATUS_PATH", str(path))
    monkeypatch.setattr(UsageSettings, "from_env", UsageSettings.model_construct)
    monkeypatch.setattr(monitoring, "HEARTBEAT_SECONDS", 0.01)
    client = SimpleNamespace(is_connected=lambda: True, disconnected=asyncio.Future())

    @asynccontextmanager
    async def open_client():
        yield client

    rabbit = AsyncMock(return_value=True)
    broker = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(), is_connected=rabbit)
    monkeypatch.setitem(
        sys.modules, "worker.session", SimpleNamespace(open_client=open_client)
    )
    monkeypatch.setitem(
        sys.modules, "worker.broker", SimpleNamespace(Broker=lambda _: broker)
    )

    async def wait_for(phase):
        async with asyncio.timeout(3):
            while (snapshot := read_snapshot(path)) is None or snapshot[
                "phase"
            ] != phase:
                await asyncio.sleep(0.01)
        return snapshot

    task = asyncio.create_task(main())
    try:
        ready = await wait_for(Phase.READY)
        assert ready["events"] == [] and ready["telegram"] and ready["rabbit"]
        rabbit.return_value = False
        degraded = await wait_for(Phase.DEGRADED)
        assert degraded["telegram"] and not degraded["rabbit"]
        rabbit.return_value = True
        await wait_for(Phase.READY)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    broker.start.assert_awaited_once()
    broker.stop.assert_awaited_once()
    snapshot = read_snapshot(path)
    assert snapshot is not None and snapshot["phase"] == Phase.STOPPED
    assert (
        worker_state(snapshot, snapshot["updated_at"] + STALE_SECONDS + 1)
        == Phase.STOPPED
    )


@pytest.mark.asyncio
async def test_recent_outcomes_are_bounded_and_keep_only_operational_labels(
    tmp_path, caplog
):
    path = tmp_path / "monitor" / "worker.json"
    caplog.set_level(logging.DEBUG)
    log = EventLogger("worker.monitor_test")
    async with watch_worker(path):
        with log_context(channel_id=CHANNEL, source="live"):
            for id_ in range(1, EVENT_LIMIT + 3):
                log.info(
                    "telegram.message",
                    message_id=id_,
                    outcome="skipped",
                    reason="unchanged_snapshot",
                    listing_reason="missing_contact",
                    text="private_post_marker",
                    error_type="private_raw_error_marker",
                )
            log.debug(
                "telegram.message",
                message_id=81,
                outcome="skipped",
                reason="channel_not_tracked",
            )
            log.debug("telegram.publication", message_id=82, outcome="staged")
            log.info(
                "telegram.message", message_id=83, outcome="private_outcome_marker"
            )
            log.info("telegram.message", message_id=True, outcome="stored")
            log.warning("db.transaction", message_id=84, outcome="commit_not_confirmed")
    log.info("telegram.history", channel_id=CHANNEL, outcome="completed")

    snapshot = read_snapshot(path)
    assert snapshot is not None
    events = snapshot["events"]
    assert len(events) == EVENT_LIMIT
    assert events[0]["outcome"] == "commit_not_confirmed"
    assert [e["message_id"] for e in events[1:]] == list(range(EVENT_LIMIT + 2, 3, -1))
    assert (events[1]["reason"], events[1]["listing_reason"]) == (
        "unchanged_snapshot",
        "missing_contact",
    )
    assert "private_" not in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o600
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.asyncio
async def test_failed_start_is_reported_without_raw_error(tmp_path):
    path = tmp_path / "worker.json"
    with pytest.raises(RuntimeError, match="private_error_marker"):
        async with watch_worker(path):
            snapshot = read_snapshot(path)
            assert snapshot is not None and snapshot["phase"] == Phase.STARTING
            raise RuntimeError("private_error_marker")
    snapshot = read_snapshot(path)
    assert snapshot is not None and snapshot["phase"] == Phase.FAILED
    assert "private_error_marker" not in path.read_text()


@pytest.mark.asyncio
async def test_unwritable_snapshot_does_not_stop_worker(tmp_path, caplog):
    file = tmp_path / "private_path_marker"
    file.touch()
    async with watch_worker(file / "worker.json"):
        pass
    assert "monitor.snapshot outcome=failed" in caplog.text
    assert "private_path_marker" not in caplog.text


@pytest.mark.asyncio
async def test_usage_persists_and_rolls_at_utc_day_and_month_boundaries(
    tmp_path, monkeypatch
):
    path = tmp_path / "worker.json"
    now = int(datetime(2026, 11, 29, 23, 59, tzinfo=UTC).timestamp())
    started = now
    monkeypatch.setattr("worker.usage.time", lambda: now)
    monkeypatch.setattr(monitoring, "time", lambda: now)

    async with watch_worker(path) as monitor:
        assert monitor is not None
        record_llm_usage("text", 7, 3)
        await asyncio.gather(
            *(asyncio.to_thread(record_s3_upload, 512) for _ in range(8))
        )
        monitor.s3.enabled = True
        monitor.s3.value = S3Occupancy(size_bytes=9000, objects=17)
        monitor.s3.updated_at = now

    async with watch_worker(path):
        snapshot = read_snapshot(path)
        assert snapshot is not None and snapshot["usage"] is not None
        usage = snapshot["usage"]
        assert usage.local.started_at == started
        assert (
            usage.local.day.text.input_tokens
            == usage.local.month.text.input_tokens
            == 7
        )
        assert usage.local.day.uploads == 8 and usage.local.day.uploaded_bytes == 4096
        # The next process may point to a different bucket.
        assert usage.s3.value is None
        now += 60  # Next UTC day, same month.
        record_llm_usage("vision", None, 9)

    snapshot = read_snapshot(path)
    assert snapshot is not None and snapshot["usage"] is not None
    local = snapshot["usage"].local
    assert local.day.text.attempts == local.day.uploads == 0
    assert local.month.text.output_tokens == 3 and local.month.uploaded_bytes == 4096
    assert local.day.vision.output_tokens == local.month.vision.output_tokens == 9

    now += 86400  # December starts at UTC midnight.
    async with watch_worker(path):
        snapshot = read_snapshot(path)
        assert snapshot is not None and snapshot["usage"] is not None
        local = snapshot["usage"].local
        assert local.started_at == started
        assert local.day.starts_at == local.month.starts_at == now
        assert (
            local.month.text.attempts
            == local.month.vision.attempts
            == local.month.uploads
            == 0
        )


@pytest.mark.asyncio
async def test_panel_is_read_only_private_and_marks_old_signals(monkeypatch, tmp_path):
    at = 1795968000
    path = tmp_path / "worker.json"
    app = create_app(path)
    monkeypatch.setattr("worker.monitor.time", lambda: at)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://127.0.0.1"
    ) as client:
        assert "Нет данных от воркера" in (await client.get("/")).text
        assert (await client.get("/healthz")).status_code == 204
        assert (await client.post("/")).status_code == 405
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/api/v1/products")).status_code == 404
        assert (
            await client.get("/", headers={"Host": "untrusted.invalid"})
        ).status_code == 400
        path.write_text(
            json.dumps(
                {
                    "phase": "ready",
                    "updated_at": at,
                    "telegram": True,
                    "rabbit": True,
                    "events": [
                        {
                            "event": "telegram.message",
                            "channel_id": CHANNEL,
                            "message_id": 1500,
                            "outcome": "stored",
                            "at": at,
                            "source": "history",
                            "listing_reason": "missing_price",
                            "reason": "<script>private_reason_marker</script>",
                            "text": "private_text_marker",
                        }
                    ],
                }
            )
        )
        ready = await client.get("/")
        assert ready.headers["Cache-Control"] == "no-store"
        assert "В работе" in ready.text
        assert f"<td>{CHANNEL}</td><td>1500</td>" in ready.text
        assert "stored" in ready.text and "missing_price" in ready.text
        assert "private_" not in ready.text

        monkeypatch.setattr("worker.monitor.time", lambda: at + STALE_SECONDS)
        stale = await client.get("/")
        assert "Свежего сигнала нет" in stale.text and "stored" in stale.text
        assert (await client.get("/healthz")).status_code == 204


@pytest.mark.asyncio
async def test_panel_only_allows_the_configured_tailscale_host(tmp_path):
    path = tmp_path / "worker.json"
    host = "vm-mini.tail-example.ts.net"
    base_url = f"https://{host}"
    async with AsyncClient(
        transport=ASGITransport(create_app(path)), base_url=base_url
    ) as client:
        assert (await client.get("/")).status_code == 400

    async with AsyncClient(
        transport=ASGITransport(create_app(path, tailscale_host=host)),
        base_url=base_url,
    ) as client:
        assert (await client.get("/")).status_code == 200
        assert (await client.get("/worker-status")).status_code == 200
        assert (await client.get("http://127.0.0.1:8001/healthz")).status_code == 204
        assert (await client.get("http://localhost:8001/healthz")).status_code == 204
        for untrusted in ("other.tail-example.ts.net", "untrusted.invalid"):
            assert (await client.get(f"https://{untrusted}/")).status_code == 400


@pytest.mark.parametrize(
    "host",
    [
        "*",
        "*.tail-example.ts.net",
        "https://vm-mini.tail-example.ts.net/",
        "vm-mini.tail-example.ts.net:443",
        "vm-mini.tail-example.ts.net.invalid",
        "vm-mini.example.com",
    ],
)
def test_panel_rejects_invalid_tailscale_host_config(tmp_path, host):
    with pytest.raises(ValueError, match="MONITOR_TAILSCALE_HOST"):
        create_app(tmp_path / "worker.json", tailscale_host=host)


@pytest.mark.asyncio
async def test_usage_panel_distinguishes_missing_reports_estimates_and_key_budget(
    tmp_path, monkeypatch
):
    path = tmp_path / "worker.json"
    at = int(datetime(2026, 11, 29, 12, tzinfo=UTC).timestamp())
    now = at
    monkeypatch.setattr("worker.usage.time", lambda: at)
    monkeypatch.setattr(monitoring, "time", lambda: now)
    monkeypatch.setattr("worker.monitor.time", lambda: now)
    monitor = monitoring.WorkerMonitor(path)
    monitor.ledger.record_llm("text", 640, 11)
    monitor.ledger.record_llm("text", None, 2)
    monitor.ledger.record_llm("vision", 320, None)
    monitor.ledger.record_upload(200)
    monitor.s3_limit_bytes = 10240
    monitor.s3.enabled = monitor.proxyapi.enabled = True
    monitor.s3.updated_at = monitor.proxyapi.updated_at = at
    monitor.s3.value = S3Occupancy(size_bytes=2048, objects=3)
    monitor.proxyapi.value = ProxyAPIBalance(
        balance_kopecks=3766, budget=KeyBudget(limit_kopecks=5000, used_kopecks=1234)
    )
    await monitor.publish(Phase.READY, True, True)
    raw = json.loads(path.read_text())
    raw["usage"]["s3"]["value"]["object_key"] = "<img src=private_object_marker>"
    raw["usage"]["proxyapi"]["key"] = "private_api_key_marker"
    path.write_text(json.dumps(raw))

    async with AsyncClient(
        transport=ASGITransport(create_app(path)), base_url="http://127.0.0.1"
    ) as client:
        assert 'href="/usage"' in (await client.get("/")).text
        assert (await client.post("/usage")).status_code == 405
        assert (
            await client.get("/usage", headers={"Host": "untrusted.invalid"})
        ).status_code == 400
        response = await client.get("/usage")
        assert response.headers["Cache-Control"] == "no-store"
        page = response.text
        assert "private_" not in page
        assert "Учёт с 29.11.2026 12:00:00 UTC" in page
        assert "≥ 640 (1 без отчёта)</td><td>13" in page
        assert (
            "Фото (vision)</td><td>1</td><td>320</td><td>нет данных (1 без отчёта)"
            in page
        )
        assert "Занято текущими объектами: 2,00 КиБ" in page
        assert "Число объектов: 3" in page and "1 PUT · 200 Б" in page
        assert "Расчётный остаток до лимита оператора: 8,00 КиБ" in page
        assert "Остаток бюджета ключа: <strong>37,66 ₽" in page
        assert "Лимит ключа: 50,00 ₽; использовано: 12,34 ₽" in page
        assert "Баланс аккаунта недоступен с этим ключом" in page

        # A failed scan retains the prior complete result; a separately aged balance is stale too.
        now += 2 * PROXYAPI_BALANCE_SECONDS
        monitor.s3.failure = FailedCheck(at=now, reason="access_denied")
        await monitor.publish(Phase.READY, True, True)
        stale = (await client.get("/usage")).text
        assert stale.count("Устарело · Данные на 29.11.2026 12:00:00 UTC") == 2
        assert "Последняя проверка: нет разрешения (29.11.2026 12:10:00 UTC)" in stale
        assert "(по устаревшему замеру)" in stale
        assert "Остаток бюджета ключа: <strong>37,66 ₽" in stale

        now = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp())
        late = (await client.get("/usage")).text
        assert "Устарело: счётчики не обновляются" in late
        assert late.count("Нет данных за период") == 2
        assert "640" not in late


@pytest.mark.asyncio
async def test_usage_panel_marks_absent_and_forbidden_samples_unavailable(
    tmp_path, monkeypatch
):
    path = tmp_path / "worker.json"
    at = 1795968000
    monkeypatch.setattr("worker.usage.time", lambda: at)
    monkeypatch.setattr(monitoring, "time", lambda: at)
    monkeypatch.setattr("worker.monitor.time", lambda: at)

    async with AsyncClient(
        transport=ASGITransport(create_app(path)), base_url="http://127.0.0.1"
    ) as client:
        assert "Нет данных от воркера" in (await client.get("/usage")).text
        monitor = monitoring.WorkerMonitor(path)
        monitor.s3.enabled = True
        monitor.s3.failure = FailedCheck(at=at, reason="access_denied")
        monitor.proxyapi.enabled = True
        monitor.proxyapi.value = ProxyAPIBalance(balance_kopecks=0, budget=None)
        monitor.proxyapi.updated_at = at
        await monitor.publish(Phase.READY, True, True)
        page = (await client.get("/usage")).text
        assert "Недоступно: нет разрешения" in page
        assert "Занято текущими объектами: нет данных" in page
        assert "Баланс аккаунта: <strong>0,00 ₽" in page  # Reported zero is valid.

        raw = json.loads(path.read_text())
        raw["usage"]["local"]["day"]["text"]["attempts"] = True
        path.write_text(json.dumps(raw))
        assert "Нет данных от воркера" in (await client.get("/usage")).text
        assert "В работе" in (await client.get("/")).text


@pytest.mark.parametrize(
    "data",
    [
        b"broken",
        b" " * (64 * 1024 + 1),
        b'{"phase":[]}',
        b'{"phase":"ready","updated_at":true}',
    ],
)
def test_invalid_snapshots_are_not_marked_healthy(tmp_path, data):
    path = tmp_path / "worker.json"
    path.write_bytes(data)
    assert worker_state(read_snapshot(path), 0) == "offline"
