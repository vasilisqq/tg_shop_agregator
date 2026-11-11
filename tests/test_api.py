import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from aio_pika.exceptions import AMQPConnectionError
from faststream.rabbit import TestRabbitBroker
from httpx import ASGITransport, AsyncClient
from telethon import errors, utils

from tg_market import api, messaging
from tg_market.command_worker import CommandWorker
from tg_market.db.models import Channel
from tg_market.messaging import CommandMessage, create_broker
from tg_market.schemas import HistorySyncResult


@pytest.fixture
async def environment(monkeypatch, database, channel):
    broker = create_broker()
    monkeypatch.setattr(api, "create_broker", lambda: broker)
    monkeypatch.setattr("tg_market.command_worker.db", database)
    telegram = AsyncMock()
    telegram.is_connected = lambda: True
    telegram.get_entity.return_value = channel
    telegram.get_messages.return_value = []
    telegram.iter_messages = MagicMock()
    worker = CommandWorker(telegram)
    worker.handle_command = AsyncMock(wraps=worker.handle_command)
    async with TestRabbitBroker(broker, worker.broker), api.lifespan(api.app):
        async with AsyncClient(
            transport=ASGITransport(app=api.app), base_url="http://test",
        ) as client:
            yield SimpleNamespace(client=client, worker=worker, broker=broker)


async def test_api_returns_rpc_result_and_executes_repeated_id_again(environment):
    env = environment
    message = CommandMessage(command_id=uuid4(), name="ping")
    response = await env.client.post("/commands", json=message.model_dump(mode="json"))
    assert response.status_code == 200
    assert response.json() == {
        "command_id": str(message.command_id), "status": "done",
        "result": {"pong": True, "telegram_connected": True}, "error": None,
    }
    env.worker.client.is_connected = lambda: False
    repeated = await env.client.post("/commands", json=message.model_dump(mode="json"))
    assert repeated.status_code == 200
    assert repeated.json()["result"]["telegram_connected"] is False
    assert env.worker.handle_command.await_count == 2
    assert (await env.client.get(f"/commands/{message.command_id}")).status_code == 404


async def test_missing_reply_returns_gateway_timeout(environment, monkeypatch):
    async def wait_for_reply(*_args, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(messaging.settings, "command_timeout", 0.05)
    monkeypatch.setattr(environment.broker, "request", AsyncMock(side_effect=wait_for_reply))
    message = CommandMessage(command_id=uuid4(), name="ping")
    response = await environment.client.post("/commands", json=message.model_dump(mode="json"))
    assert response.status_code == 504
    assert "не получен вовремя" in response.json()["detail"]
    environment.worker.handle_command.assert_not_awaited()


async def test_worker_failure_is_returned_in_the_post_response(environment):
    message = CommandMessage(command_id=uuid4(), name="unsupported")
    response = await environment.client.post("/commands", json=message.model_dump(mode="json"))
    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert response.json()["result"] is None
    assert "не поддерживается" in response.json()["error"]


@pytest.mark.parametrize("error", [ConnectionError("connection lost"), AMQPConnectionError()])
async def test_broker_error_returns_service_unavailable(environment, monkeypatch, error):
    monkeypatch.setattr(environment.broker, "request", AsyncMock(side_effect=error))
    message = CommandMessage(command_id=uuid4(), name="ping")
    response = await environment.client.post("/commands", json=message.model_dump(mode="json"))
    assert response.status_code == 503
    environment.worker.handle_command.assert_not_awaited()


@pytest.mark.parametrize("reply", [
    {"command_id": str(uuid4()), "status": "done", "result": {"pong": True}},
    {"status": "queued"},
])
async def test_invalid_or_mismatched_reply_returns_bad_gateway(environment, monkeypatch, reply):
    monkeypatch.setattr(
        environment.broker, "request",
        AsyncMock(return_value=SimpleNamespace(decode=AsyncMock(return_value=reply))),
    )
    message = CommandMessage(command_id=uuid4(), name="ping")
    response = await environment.client.post("/commands", json=message.model_dump(mode="json"))
    assert response.status_code == 502
    environment.worker.handle_command.assert_not_awaited()


@pytest.mark.parametrize("step", ["connect", "declare_queue"])
async def test_api_start_failure_closes_broker(monkeypatch, step):
    broker = create_broker()
    monkeypatch.setattr(api, "create_broker", lambda: broker)
    async with TestRabbitBroker(broker):
        monkeypatch.setattr(broker, step, AsyncMock(side_effect=ConnectionError("RabbitMQ")))
        with pytest.raises(ConnectionError, match="RabbitMQ"):
            async with api.lifespan(api.app):
                pytest.fail("API started without RabbitMQ")
        broker.stop.assert_awaited_once()


@pytest.mark.parametrize("payload", [
    {}, {"channel": None}, {"channel": 123}, {"channel": []}, {"channel": {}},
    {"channel": "   "}, {"channel": "@user name"}, {"channel": "https://example.com/channel"},
])
async def test_invalid_join_is_rejected_before_delivery(environment, payload, caplog):
    message = CommandMessage(command_id=uuid4(), name="join_channel", payload=payload)
    response = await environment.client.post("/commands", json=message.model_dump(mode="json"))
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], str)
    environment.worker.handle_command.assert_not_awaited()
    assert str(message.command_id) in caplog.text
    assert "name=join_channel" in caplog.text


@pytest.mark.parametrize("reference", [
    "@market_test", "https://t.me/market_test", "-1001234567890",
])
async def test_join_is_delivered_with_the_supported_name(environment, channel, reference, database):
    client = environment.worker.client
    client.side_effect = [errors.UserNotParticipantError(request=None), None]
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": reference},
    )
    response = await environment.client.post("/commands", json=message.model_dump(mode="json"))
    assert response.status_code == 200
    assert response.json() == {
        "command_id": str(message.command_id), "status": "done",
        "result": {
            "joined": True, "channel": reference,
            "synchronization": {
                "channel_id": str(utils.get_peer_id(channel)), "posts_count": 0,
                "messages_count": 0, "last_message_id": 0,
            },
        }, "error": None,
    }
    async with database.session() as session:
        saved = await session.get(Channel, utils.get_peer_id(channel))
        assert saved is not None
        assert saved.title == channel.title
        assert saved.username == channel.username


@pytest.mark.parametrize("failure", [
    errors.InviteRequestSentError(request=None), errors.FloodWaitError(request=None, capture=30),
])
async def test_join_telegram_outcome_is_returned_in_http_response(environment, channel, failure):
    client = environment.worker.client
    client.side_effect = [errors.UserNotParticipantError(request=None), failure]
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": "@market_test"},
    )
    response = await environment.client.post("/commands", json=message.model_dump(mode="json"))
    assert response.status_code == 200
    body = response.json()
    assert body["command_id"] == str(message.command_id)
    if isinstance(failure, errors.InviteRequestSentError):
        assert body["status"] == "done"
        assert body["result"]["joined"] is False
        assert body["result"]["request_sent"] is True
    else:
        assert body["status"] == "failed"
        assert "30 с" in body["error"]


async def test_join_rpc_waits_for_history_beyond_the_short_command_timeout(
    environment, channel, monkeypatch,
):
    syncing, release = asyncio.Event(), asyncio.Event()

    async def synchronize(_channel):
        syncing.set()
        await release.wait()
        return HistorySyncResult(
            channel_id=utils.get_peer_id(channel), posts_count=0, messages_count=0,
            last_message_id=0,
        )

    monkeypatch.setattr(environment.worker.observer, "synchronize_initial_history", synchronize)
    monkeypatch.setattr(messaging.settings, "command_timeout", 0.01)
    monkeypatch.setattr(messaging.settings, "history_sync_timeout", 2)
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": "@market_test"},
    )
    task = asyncio.create_task(
        environment.client.post("/commands", json=message.model_dump(mode="json")),
    )
    try:
        await asyncio.wait_for(syncing.wait(), timeout=1)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=0.05)
    finally:
        release.set()
        response = await task
    assert response.status_code == 200
    assert response.json()["result"]["synchronization"]["posts_count"] == 0
