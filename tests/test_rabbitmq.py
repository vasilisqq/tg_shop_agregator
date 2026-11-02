import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aio_pika import DeliveryMode
from aio_pika.exceptions import DeliveryError
from faststream.rabbit.message import RabbitMessage
from telethon import errors

from tg_market import command_worker, messaging
from tg_market.command_worker import CommandWorker
from tg_market.config import Settings
from tg_market.messaging import (
    CommandMessage,
    create_broker,
    declare_command_queues,
    request_command,
)


@pytest.fixture
async def rabbitmq(request, monkeypatch):
    url = request.config.getoption("--rabbitmq-url")
    if not url:
        pytest.skip("Проверка доставки требует --rabbitmq-url (RabbitMQ 4.3+)")
    prefix = f"tg_market_test_{uuid4().hex}."
    commands = messaging.COMMAND_QUEUE.add_prefix(prefix)
    failed = messaging.FAILED_COMMAND_QUEUE.add_prefix(prefix)
    commands.arguments = {
        **commands.arguments,
        "x-dead-letter-routing-key": failed.name,
        "x-delayed-retry-min": 50,
        "x-delayed-retry-max": 100,
    }
    monkeypatch.setattr(messaging, "COMMAND_QUEUE", commands)
    monkeypatch.setattr(messaging, "FAILED_COMMAND_QUEUE", failed)
    monkeypatch.setattr(command_worker, "COMMAND_QUEUE", commands)
    monkeypatch.setattr(
        messaging, "settings", Settings(_env_file=None, rabbitmq_url=url, command_timeout=5),
    )
    broker = create_broker()
    try:
        await broker.connect()
        await declare_command_queues(broker)
        try:
            yield SimpleNamespace(url=url, broker=broker, commands=commands, failed=failed)
        finally:
            for definition in (commands, failed):
                queue = await broker.declare_queue(definition)
                await queue.delete(if_unused=False, if_empty=False)
    finally:
        await broker.stop()


@asynccontextmanager
async def consuming():
    worker = CommandWorker(SimpleNamespace(is_connected=lambda: True))
    worker.handle_command = AsyncMock(wraps=worker.handle_command)
    try:
        await worker.broker.connect()
        await declare_command_queues(worker.broker)
        await worker.broker.start()
        yield worker
    finally:
        await worker.broker.stop()


async def test_command_waits_for_consumer_and_unacknowledged_delivery_survives_disconnect(
    rabbitmq,
):
    message = CommandMessage(command_id=uuid4(), name="ping")
    pending = asyncio.create_task(request_command(rabbitmq.broker, message))
    try:
        async with create_broker() as interrupted:
            queue = await interrupted.declare_queue(rabbitmq.commands)
            async with asyncio.timeout(5), queue.iterator() as deliveries:
                delivery = await anext(deliveries)
                assert json.loads(delivery.body) == message.model_dump(mode="json")
                assert delivery.message_id == str(message.command_id)
                assert delivery.delivery_mode == DeliveryMode.PERSISTENT
                assert delivery.reply_to
                assert not pending.done()
                # Закрываем соединение без ACK, как при падении потребителя.

        async with consuming() as worker:
            result = await pending
            assert result.status == "done"
            assert result.result == {"pong": True, "telegram_connected": True}
            worker.handle_command.assert_awaited_once()

        async with consuming() as restarted:
            result = await request_command(rabbitmq.broker, message)
            assert result.status == "done"
            restarted.handle_command.assert_awaited_once()
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_broker_limits_failed_deliveries_and_moves_message_to_error_queue(rabbitmq):
    message = CommandMessage(command_id=uuid4(), name="ping")
    async with consuming() as worker:
        worker.handle_command.side_effect = ConnectionError("temporary failure")
        await rabbitmq.broker.publish(
            message, queue=rabbitmq.commands, persist=True, mandatory=True, timeout=5,
        )
        queue = await rabbitmq.broker.declare_queue(rabbitmq.failed)
        async with asyncio.timeout(10), queue.iterator() as messages:
            delivery = await anext(messages)
            assert json.loads(delivery.body)["command_id"] == str(message.command_id)
            assert delivery.headers["x-death"][0]["reason"] == "delivery_limit"
            assert 1 < worker.handle_command.await_count <= 6
            await delivery.ack()


async def test_rpc_reply_arrives_after_temporary_handler_failure(rabbitmq):
    message = CommandMessage(command_id=uuid4(), name="ping")
    async with consuming() as worker:
        worker.handle_command.side_effect = [ConnectionError("temporary failure"), {"pong": True}]
        result = await request_command(rabbitmq.broker, message)
        assert result.result == {"pong": True}
        assert result.status == "done"
        assert worker.handle_command.await_count == 2


async def test_concurrent_rpc_requests_receive_their_own_results(rabbitmq):
    messages = [CommandMessage(command_id=uuid4(), name="ping") for _ in range(3)]
    async with consuming() as worker:
        results = await asyncio.gather(*(
            request_command(rabbitmq.broker, message) for message in messages
        ))
        assert [result.command_id for result in results] == [m.command_id for m in messages]
        assert all(result.status == "done" for result in results)
        assert worker.handle_command.await_count == len(messages)


async def test_late_reply_to_disconnected_sender_is_acknowledged(rabbitmq, monkeypatch):
    message = CommandMessage(command_id=uuid4(), name="ping")
    started, release, acknowledged = asyncio.Event(), asyncio.Event(), asyncio.Event()
    ack = RabbitMessage.ack

    async def record_ack(delivery, **kwargs):
        await ack(delivery, **kwargs)
        if delivery.message_id == str(message.command_id):
            acknowledged.set()

    async def slow_command(_message):
        started.set()
        await release.wait()
        return {"pong": True}

    monkeypatch.setattr(RabbitMessage, "ack", record_ack)
    async with consuming() as worker:
        worker.handle_command.side_effect = slow_command
        try:
            async with create_broker() as sender:
                monkeypatch.setattr(messaging.settings, "command_timeout", 0.2)
                with pytest.raises(TimeoutError):
                    await request_command(sender, message)
                assert started.is_set()
        finally:
            release.set()

        async with asyncio.timeout(5):
            await acknowledged.wait()
        worker.handle_command.assert_awaited_once()

        monkeypatch.setattr(messaging.settings, "command_timeout", 5)
        worker.handle_command.side_effect = None
        result = await request_command(
            rabbitmq.broker, CommandMessage(command_id=uuid4(), name="ping"),
        )
        assert result.result == {"pong": True, "telegram_connected": True}


async def test_unroutable_publication_raises_instead_of_reporting_success(rabbitmq):
    with pytest.raises(DeliveryError):
        await rabbitmq.broker.publish(
            {"test": True}, queue=f"tg_market_test_missing_{uuid4().hex}",
            persist=True, mandatory=True, timeout=5,
        )


@pytest.mark.parametrize("outcome", [
    errors.InviteRequestSentError(request=None), errors.FloodWaitError(request=None, capture=30),
])
async def test_join_approval_and_rate_limit_are_replied_without_redelivery(
    rabbitmq, channel, outcome,
):
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": "@market_test"},
    )
    async with consuming() as worker:
        client = AsyncMock()
        client.is_connected = lambda: True
        client.get_entity.return_value = channel
        client.side_effect = [errors.UserNotParticipantError(request=None), outcome]
        worker.client = client
        result = await request_command(rabbitmq.broker, message)
        if isinstance(outcome, errors.InviteRequestSentError):
            assert result.status == "done"
            assert result.result["joined"] is False
            assert result.result["request_sent"] is True
        else:
            assert result.status == "failed"
            assert "30 с" in result.error
        ping = await request_command(
            rabbitmq.broker, CommandMessage(command_id=uuid4(), name="ping"),
        )
        assert ping.status == "done"
        assert worker.handle_command.await_count == 2
        failed = await rabbitmq.broker.declare_queue(rabbitmq.failed)
        assert failed.declaration_result.message_count == 0
