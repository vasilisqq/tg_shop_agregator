import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from faststream.rabbit import TestRabbitBroker
from faststream.rabbit.message import RabbitMessage
from pydantic import ValidationError

from tg_market import send_command
from tg_market.command_worker import CommandWorker
from tg_market.messaging import COMMAND_QUEUE, CommandMessage, create_broker, request_command


@pytest.fixture
def worker():
    return CommandWorker(SimpleNamespace(is_connected=lambda: True))


@pytest.fixture
def acknowledgements(monkeypatch):
    ack, reject, nack = AsyncMock(), AsyncMock(), AsyncMock()
    # TestRabbitBroker не выдаёт delivery_tag: проверяем ACK/REJECT на уровне FastStream.
    monkeypatch.setattr(RabbitMessage, "ack", ack)
    monkeypatch.setattr(RabbitMessage, "reject", reject)
    monkeypatch.setattr(RabbitMessage, "nack", nack)
    return SimpleNamespace(ack=ack, reject=reject, nack=nack)


async def test_sender_gets_rpc_reply_and_ack_follows_handler(
    worker, acknowledgements, monkeypatch,
):
    message = CommandMessage(command_id=uuid4(), name="ping")
    publisher = create_broker()
    monkeypatch.setattr(send_command, "create_broker", lambda: publisher)
    observed = []

    async def ping():
        observed.append("handled")
        return {"pong": True, "telegram_connected": True}

    async def acknowledged(**_kwargs):
        observed.append("ack")

    worker.ping = ping
    acknowledgements.ack.side_effect = acknowledged
    async with TestRabbitBroker(worker.broker, publisher):
        result = await send_command.send(message)
        publisher.stop.assert_awaited_once()
    acknowledgements.ack.assert_awaited_once()
    acknowledgements.reject.assert_not_awaited()
    assert observed == ["handled", "ack"]
    assert result.command_id == message.command_id
    assert result.status == "done"
    assert result.result == {"pong": True, "telegram_connected": True}


async def test_unknown_command_is_failed_and_next_command_succeeds(worker, acknowledgements):
    unknown = CommandMessage(command_id=uuid4(), name="parse_channel")
    ping = CommandMessage(command_id=uuid4(), name="ping")
    worker.handle_command = AsyncMock(wraps=worker.handle_command)
    async with TestRabbitBroker(worker.broker):
        for _ in range(2):
            failed = await request_command(worker.broker, unknown)
            assert failed.status == "failed"
            assert "не поддерживается" in failed.error
        assert (await request_command(worker.broker, ping)).status == "done"
    assert worker.handle_command.await_count == 3
    assert acknowledgements.ack.await_count == 3
    acknowledgements.reject.assert_not_awaited()


@pytest.mark.parametrize("failure", [ConnectionError("network"), RuntimeError("handler")])
async def test_processing_error_is_requeued_and_can_be_delivered_again(
    worker, acknowledgements, failure,
):
    message = CommandMessage(command_id=uuid4(), name="ping")
    worker.ping = AsyncMock(side_effect=[failure, {"pong": True}])
    async with TestRabbitBroker(worker.broker):
        # TestRabbitBroker не повторяет доставку автоматически.
        await worker.broker.publish(message, queue=COMMAND_QUEUE)
        acknowledgements.ack.assert_not_awaited()
        acknowledgements.reject.assert_awaited_once_with(requeue=True)
        acknowledgements.nack.assert_not_awaited()

        result = await request_command(worker.broker, message)
        assert result.status == "done"
        assert result.result == {"pong": True}
        acknowledgements.ack.assert_awaited_once()


@pytest.mark.parametrize("failure", [ConnectionError(), TimeoutError(), asyncio.CancelledError()])
async def test_sender_closes_broker_when_request_fails(monkeypatch, failure):
    broker = SimpleNamespace(connect=AsyncMock(), stop=AsyncMock())
    monkeypatch.setattr(send_command, "create_broker", lambda: broker)
    monkeypatch.setattr(send_command, "request_command", AsyncMock(side_effect=failure))
    message = CommandMessage(command_id=uuid4(), name="ping")
    with pytest.raises(type(failure)):
        await send_command.send(message)
    broker.stop.assert_awaited_once()


async def test_cancelled_processing_remains_unacknowledged(worker, acknowledgements):
    started = asyncio.Event()

    async def wait():
        started.set()
        await asyncio.Event().wait()

    worker.ping = wait
    message = CommandMessage(command_id=uuid4(), name="ping")
    async with TestRabbitBroker(worker.broker):
        task = asyncio.create_task(request_command(worker.broker, message))
        try:
            async with asyncio.timeout(3):
                await started.wait()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        acknowledgements.ack.assert_not_awaited()
        acknowledgements.reject.assert_not_awaited()
        worker.ping = AsyncMock(return_value={"pong": True})
        assert (await request_command(worker.broker, message)).status == "done"
        acknowledgements.ack.assert_awaited_once()


@pytest.mark.parametrize("body", [
    {"name": "ping"},
    {"command_id": "invalid", "name": "ping"},
    {"command_id": str(uuid4()), "name": "ping", "payload": []},
])
async def test_malformed_message_is_rejected_without_requeue(worker, acknowledgements, body):
    worker.handle_command = AsyncMock()
    async with TestRabbitBroker(worker.broker):
        with pytest.raises(ValidationError):
            await worker.broker.publish(body, queue=COMMAND_QUEUE)
    worker.handle_command.assert_not_awaited()
    acknowledgements.ack.assert_not_awaited()
    acknowledgements.reject.assert_awaited_once_with()


async def test_reusing_id_with_other_command_executes_the_new_handler(worker, acknowledgements):
    message = CommandMessage(command_id=uuid4(), name="ping")
    async with TestRabbitBroker(worker.broker):
        assert (await request_command(worker.broker, message)).status == "done"
        result = await request_command(worker.broker, message.model_copy(update={"name": "other"}))
    assert result.status == "failed"
    assert "other" in result.error
    assert acknowledgements.ack.await_count == 2
    acknowledgements.reject.assert_not_awaited()
