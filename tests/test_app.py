import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from faststream.rabbit import TestRabbitBroker

from tg_market import app, command_worker
from tg_market.config import Settings
from tg_market.messaging import CommandMessage, create_broker, request_command


class FakeTelegram:
    def __init__(self):
        self.connection_lost = asyncio.get_running_loop().create_future()
        self.started = asyncio.Event()
        self.opened = 0
        self.closed = 0
        self.iter_dialogs = Mock(side_effect=AssertionError("Обход архива отключён"))
        self.get_messages = AsyncMock(side_effect=AssertionError("Чтение постов отключено"))
        self.set_receive_updates = AsyncMock()

    async def get_me(self):
        self.started.set()
        return SimpleNamespace(id=1, username="observer")

    def is_connected(self):
        return self.opened > self.closed and not self.connection_lost.done()

    @property
    def disconnected(self):
        return asyncio.shield(self.connection_lost)


@pytest.fixture
async def environment(monkeypatch):
    client = FakeTelegram()
    database = SimpleNamespace(close=AsyncMock())
    settings = Settings(_env_file=None)

    @asynccontextmanager
    async def open_client(_settings):
        client.opened += 1
        try:
            yield client
        finally:
            client.closed += 1

    migration = Mock()
    broker = create_broker()
    ready = asyncio.Event()
    monkeypatch.setattr(app, "migrate", migration)
    monkeypatch.setattr(app, "open_client", open_client)
    monkeypatch.setattr(app, "settings", settings)
    monkeypatch.setattr(app, "db", database)
    monkeypatch.setattr(command_worker, "create_broker", Mock(return_value=broker))
    async with TestRabbitBroker(broker, connect_only=True):
        start = broker.start

        async def notify_started():
            await start()
            ready.set()

        monkeypatch.setattr(broker, "start", AsyncMock(side_effect=notify_started))
        yield SimpleNamespace(
            client=client, database=database,
            migration=migration, settings=settings, broker=broker, ready=ready,
        )


async def test_application_keeps_session_and_answers_without_reading_channels(environment):
    env = environment
    command = CommandMessage(command_id=uuid4(), name="ping")
    task = asyncio.create_task(app.run())
    try:
        async with asyncio.timeout(3):
            await env.ready.wait()
        result = await request_command(env.broker, command)
        assert result.result == {"pong": True, "telegram_connected": True}
        assert not task.done()
        assert env.client.opened == 1
        assert env.client.closed == 0
        env.migration.assert_called_once_with(env.settings)
        env.database.close.assert_not_awaited()
        env.client.iter_dialogs.assert_not_called()
        env.client.get_messages.assert_not_called()
        env.client.set_receive_updates.assert_not_called()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert env.client.closed == 1
    assert not env.client.connection_lost.cancelled()
    env.database.close.assert_awaited_once()
    env.broker.stop.assert_awaited_once()


@pytest.mark.parametrize("step", ["connect", "declare_queue", "start"])
async def test_broker_start_failure_closes_all_resources(environment, monkeypatch, step):
    env = environment
    monkeypatch.setattr(
        env.broker, step, AsyncMock(side_effect=ConnectionError("Ошибка RabbitMQ")),
    )
    with pytest.raises(ConnectionError, match="Ошибка RabbitMQ"):
        await app.run()

    assert env.client.opened == env.client.closed == 1
    env.database.close.assert_awaited_once()
    env.broker.stop.assert_awaited_once()


async def test_telegram_disconnect_stops_application(environment):
    env = environment
    task = asyncio.create_task(app.run())
    try:
        async with asyncio.timeout(3):
            await env.ready.wait()
            env.client.connection_lost.set_result(None)
            with pytest.raises(RuntimeError, match="Telegram-сессия отключилась"):
                await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert env.client.closed == 1
    env.database.close.assert_awaited_once()
    env.broker.stop.assert_awaited_once()


async def test_failed_migration_prevents_telegram_start(environment):
    env = environment
    env.migration.side_effect = RuntimeError("Ошибка миграции")
    with pytest.raises(RuntimeError, match="Ошибка миграции"):
        await app.run()
    assert env.client.opened == 0
    env.database.close.assert_not_awaited()


async def test_migration_timeout_remains_one_second(environment, monkeypatch):
    async def expire(awaitable, **kwargs):
        assert kwargs["timeout"] == 1.0
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr(app.asyncio, "wait_for", expire)
    with pytest.raises(RuntimeError, match="миграции не завершились вовремя"):
        await app.run()
    assert environment.client.opened == 0
    environment.database.close.assert_not_awaited()
