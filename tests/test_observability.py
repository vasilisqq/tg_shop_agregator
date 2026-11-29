import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from faststream.rabbit import TestRabbitBroker as RabbitTestHarness
from telethon.tl import types as tl
from telethon.utils import get_peer_id

from worker.broker import Broker
from worker.observability import EventLogger, configure_logging, log_context
from worker.schemas.queue_schemas import QueueRequest

_ROOT = Path(__file__).resolve().parents[1]


def _load_module(name, path):
    spec = spec_from_file_location(name, _ROOT / path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _events(caplog, event):
    return [
        vars(record)["catalog_fields"]
        for record in caplog.records
        if getattr(record, "catalog_event", None) == event
    ]


def test_logging_configuration_filters_payloads_even_at_debug(monkeypatch, caplog):
    configure = Mock()
    monkeypatch.setattr(logging, "basicConfig", configure)
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    access, trace = (
        logging.getLogger(name) for name in ("uvicorn.access", "uvicorn.asgi")
    )
    monkeypatch.setattr(access, "disabled", False)
    monkeypatch.setattr(trace, "disabled", False)

    configure_logging("api")

    assert access.disabled and trace.disabled
    handler = configure.call_args.kwargs["handlers"][0]
    assert handler.level == logging.DEBUG
    stream = StringIO()
    handler.setStream(stream)
    with caplog.at_level(logging.DEBUG, logger="worker.logging_test"):
        EventLogger("worker.logging_test").debug("test.safe", outcome="completed")
    handler.handle(caplog.records[-1])
    handler.handle(logging.makeLogRecord({"name": "httpx", "msg": "secret_url_marker"}))
    assert (
        "Z DEBUG component=api worker.logging_test event=test.safe outcome=completed"
        in stream.getvalue()
    )
    assert "secret_url_marker" not in stream.getvalue()


@pytest.mark.asyncio
async def test_rpc_traces_background_failure_without_payload(monkeypatch, caplog):
    monkeypatch.setitem(
        sys.modules,
        "worker.config",
        SimpleNamespace(settings=SimpleNamespace(rabbitmq_url="amqp://unused.invalid")),
    )
    monkeypatch.setattr(
        "worker.settings.bot_settings",
        lambda: SimpleNamespace(rabbitmq_url="amqp://unused.invalid"),
    )
    worker = Broker(Mock())
    publisher = _load_module("bot_broker_logging_test", "bot/src/bot/broker.py")
    publisher.broker = worker.broker
    channel = tl.Channel(42, "test", tl.ChatPhotoEmpty(), datetime.now(UTC))
    worker.telegram_client.get_channel = AsyncMock(return_value=channel)
    worker.observer.get_sync_offset = AsyncMock(return_value=1499)
    release = asyncio.Event()

    async def failed_import(*_args, **_kwargs):
        await release.wait()
        raise RuntimeError("private_post_marker @private_contact_marker")

    worker.observer.synchronize_channel = AsyncMock(side_effect=failed_import)
    caplog.set_level(logging.INFO, logger="worker.broker")
    caplog.set_level(logging.INFO, logger="bot.broker")
    id_ = uuid4().hex

    async with RabbitTestHarness(worker.broker, connect_only=False):
        with log_context(request_id=id_):
            answer = await publisher.send_command(
                QueueRequest(
                    command="sync",
                    entity="@private_contact_marker",
                    from_message_id=1500,
                )
            )
        assert answer == "Синхронизация запущена."
        task = worker._sync_tasks[get_peer_id(channel)]
        release.set()
        with pytest.raises(RuntimeError, match="private_post_marker"):
            await task

        reply = await worker.broker.request(
            b"private_post_marker",
            queue="queue",
            correlation_id="untrusted_correlation_marker",
        )
        assert await reply.decode() == "Некорректная команда"

    assert [(e["request_id"], e["outcome"]) for e in _events(caplog, "rabbit.rpc")] == [
        (id_, "sending"),
        (id_, "replied"),
    ]
    received, accepted, rejected = _events(caplog, "rabbit.command")
    assert received["request_id"] == accepted["request_id"] == id_
    assert received["start_id"] == 1500 and accepted["channel_id"] == get_peer_id(
        channel
    )
    assert (
        rejected["reason"] == "invalid_payload"
        and UUID(rejected["request_id"]).version == 4
    )
    (failure,) = _events(caplog, "rabbit.sync_task")
    assert (failure["request_id"], failure["outcome"], failure["error_type"]) == (
        id_,
        "failed",
        "RuntimeError",
    )
    for value in (
        "private_post_marker",
        "private_contact_marker",
        "untrusted_correlation_marker",
    ):
        assert value not in caplog.text


@pytest.mark.asyncio
async def test_commit_failure_logs_local_rollback_but_not_success(monkeypatch, caplog):
    monkeypatch.setattr(
        "worker.settings.DatabaseSettings.from_env",
        lambda: SimpleNamespace(
            database_url="postgresql+asyncpg://test@unused.invalid/test"
        ),
    )
    worker_db = _load_module("catalog_db_logging_test", "src/worker/db.py")
    session = SimpleNamespace(
        commit=AsyncMock(side_effect=RuntimeError("sensitive_sql_parameter_marker")),
        rollback=AsyncMock(),
    )

    @asynccontextmanager
    async def session_factory():
        yield session

    monkeypatch.setattr(worker_db, "AsyncSessionLocal", session_factory)
    caplog.set_level(logging.DEBUG, logger=worker_db.__name__)

    with (
        log_context(channel_id=-1000000000042, message_id=1500),
        pytest.raises(RuntimeError, match="sensitive_sql_parameter_marker"),
    ):
        async with worker_db.get_db():
            pass

    session.rollback.assert_awaited_once()
    recorded = _events(caplog, "db.transaction")
    assert [item["outcome"] for item in recorded] == [
        "commit_not_confirmed",
        "rolled_back",
    ]
    assert all(item["message_id"] == 1500 for item in recorded)
    assert "sensitive_sql_parameter_marker" not in caplog.text
