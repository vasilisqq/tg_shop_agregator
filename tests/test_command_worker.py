import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from faststream.rabbit import TestRabbitBroker
from faststream.rabbit.message import RabbitMessage
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from telethon import errors, functions, types, utils

from tg_market import send_command
from tg_market.command_worker import CommandWorker
from tg_market.db.models import Channel
from tg_market.messaging import COMMAND_QUEUE, CommandMessage, create_broker, request_command
from tg_market.repositories import ChannelRepository, PostRepository


@pytest.fixture
def worker(channel, database, monkeypatch):
    monkeypatch.setattr("tg_market.command_worker.db", database)
    client = AsyncMock()
    client.is_connected = lambda: True
    client.get_entity.return_value = channel
    client.get_messages.return_value = []
    client.iter_messages = MagicMock()
    return CommandWorker(client)


@pytest.fixture
def acknowledgements(monkeypatch):
    ack, reject, nack = AsyncMock(), AsyncMock(), AsyncMock()
    # TestRabbitBroker не выдаёт delivery_tag: проверяем ACK/REJECT на уровне FastStream.
    monkeypatch.setattr(RabbitMessage, "ack", ack)
    monkeypatch.setattr(RabbitMessage, "reject", reject)
    monkeypatch.setattr(RabbitMessage, "nack", nack)
    return SimpleNamespace(ack=ack, reject=reject, nack=nack)


@pytest.fixture
def channel_history(worker, make_message, make_photo_message):
    messages = [
        make_message(2, "Куртка 2500 ₽", grouped_id=123),
        make_photo_message(3, text="Размер M", grouped_id=123),
    ]

    async def get_messages(_channel, *, ids=None, **_kwargs):
        if ids is not None:
            by_id = {message.id: message for message in messages}
            return [by_id.get(message_id) for message_id in ids]
        return messages[-1:]

    async def iter_messages(_channel, *, min_id=0, max_id=0, reverse=False):
        for message in sorted(messages, key=lambda item: item.id, reverse=not reverse):
            if message.id > min_id and (not max_id or message.id < max_id):
                yield message

    worker.client.get_messages.side_effect = get_messages
    worker.client.iter_messages = iter_messages
    return messages


async def test_sender_gets_rpc_reply_and_ack_follows_handler(
    worker, acknowledgements, monkeypatch,
):
    message = CommandMessage(command_id=uuid4(), name="ping")
    publisher = create_broker()
    monkeypatch.setattr(send_command, "create_broker", lambda: publisher)
    observed = []

    def is_connected():
        observed.append("handled")
        return True

    async def acknowledged(**_kwargs):
        observed.append("ack")

    worker.client.is_connected = is_connected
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


@pytest.mark.parametrize("stage", ["download", "put"])
async def test_join_photo_failure_requeues_and_ack_follows_saved_url(
    worker, channel_history, channel, acknowledgements, photo_storage, make_photo_message, stage,
):
    channel_history[-1] = make_photo_message(3, text="Размер M", grouped_id=123)
    worker.observer.photo_storage = photo_storage
    worker.client.download_media.return_value = b"jpeg"
    upload = photo_storage.upload_photo.side_effect
    if stage == "download":
        worker.client.download_media.side_effect = errors.FileReferenceExpiredError(request=None)
    else:
        photo_storage.upload_photo.side_effect = ClientError(
            {"Error": {"Code": "InternalError", "Message": "R2 temporarily unavailable"}},
            "PutObject",
        )
    channel_id = utils.get_peer_id(channel)
    key = f"{channel_id}/3/103.jpg"

    async def acknowledged(**_kwargs):
        [post] = await worker.observer.post_service.list_posts()
        assert post.photos[0].url == f"https://photos.example.com/{key}"
        assert photo_storage.objects[key] == b"jpeg"
        assert await worker.observer.channel_service.watermark(channel_id) == 3

    acknowledgements.ack.side_effect = acknowledged
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": "@market_test"},
    )
    async with TestRabbitBroker(worker.broker):
        await worker.broker.publish(message, queue=COMMAND_QUEUE)
        acknowledgements.ack.assert_not_awaited()
        acknowledgements.reject.assert_awaited_once_with(requeue=True)
        assert await worker.observer.post_service.list_posts() == []
        assert await worker.observer.channel_service.watermark(channel_id) is None

        photo_storage.upload_photo.side_effect = upload
        worker.client.download_media.side_effect = None
        result = await request_command(worker.broker, message)
    assert result.status == "done"
    acknowledgements.ack.assert_awaited_once()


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
    worker.handle_command = AsyncMock(side_effect=[failure, {"pong": True}])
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

    async def wait(_command):
        started.set()
        await asyncio.Event().wait()

    worker.handle_command = wait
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
        worker.handle_command = AsyncMock(return_value={"pong": True})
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


async def test_repeated_join_checks_membership_without_joining_twice(
    worker, acknowledgements, caplog, database, channel,
):
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": " @market_test "},
    )
    worker.client.side_effect = [errors.UserNotParticipantError(request=None), None, None]
    with caplog.at_level(logging.INFO, logger="tg_market.command_worker"):
        async with TestRabbitBroker(worker.broker):
            for _ in range(2):
                result = await request_command(worker.broker, message)
                assert result.command_id == message.command_id
                assert result.status == "done"
                assert result.result == {
                    "joined": True, "channel": "@market_test",
                    "synchronization": {
                        "channel_id": str(utils.get_peer_id(channel)), "posts_count": 0,
                        "messages_count": 0, "last_message_id": 0,
                    },
                }
                async with database.session() as session:
                    [saved] = (await session.scalars(select(Channel))).all()
                    assert saved.id == utils.get_peer_id(channel)
                    assert saved.title == channel.title
                    assert saved.username == channel.username
                channel.title = "Обновлённое название канала"
    assert [type(call.args[0]) for call in worker.client.await_args_list] == [
        functions.channels.GetParticipantRequest,
        functions.channels.JoinChannelRequest,
        functions.channels.GetParticipantRequest,
    ]
    assert acknowledgements.ack.await_count == 2
    acknowledgements.reject.assert_not_awaited()
    assert f"command_id={message.command_id} name=join_channel: done" in caplog.text


@pytest.mark.parametrize("reference", ["@market_test", "https://t.me/+invite"])
@pytest.mark.parametrize("outcome", ["joined", "already_joined", "existing_member", "request_sent"])
async def test_join_returns_success_or_pending_approval(
    worker, channel, acknowledgements, reference, outcome, database,
):
    joined = SimpleNamespace(chats=[channel])
    if outcome == "already_joined":
        joined = errors.UserAlreadyParticipantError(request=None)
    elif outcome == "request_sent":
        joined = errors.InviteRequestSentError(request=None)
    if reference.startswith("https://"):
        channel.username = None
        worker.client.side_effect = [
            types.ChatInvite(
                title="Канал", photo=types.PhotoEmpty(1), participants_count=2,
                color=0, broadcast=True,
            ),
            joined,
            *([types.ChatInviteAlready(channel)] if outcome == "already_joined" else []),
            None,
        ]
        if outcome == "existing_member":
            worker.client.side_effect = [types.ChatInviteAlready(channel), None]
        join_request = functions.messages.ImportChatInviteRequest
    else:
        worker.client.side_effect = [errors.UserNotParticipantError(request=None), joined]
        if outcome == "existing_member":
            worker.client.side_effect = [None]
        join_request = functions.channels.JoinChannelRequest
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": reference},
    )
    async with TestRabbitBroker(worker.broker):
        result = await request_command(worker.broker, message)
    assert result.status == "done"
    assert result.result["joined"] is (outcome != "request_sent")
    assert result.result.get("request_sent", False) is (outcome == "request_sent")
    requests = [call.args[0] for call in worker.client.await_args_list]
    assert sum(isinstance(request, join_request) for request in requests) == (
        0 if outcome == "existing_member" else 1
    )
    async with database.session() as session:
        saved = await session.get(Channel, utils.get_peer_id(channel))
        if outcome == "request_sent":
            assert saved is None
        else:
            assert saved is not None
            assert saved.title == channel.title
            assert saved.username == channel.username
    acknowledgements.ack.assert_awaited_once()
    acknowledgements.reject.assert_not_awaited()


@pytest.mark.parametrize("payload", [
    {}, {"channel": None}, {"channel": 123}, {"channel": []}, {"channel": {}},
    {"channel": "   "}, {"channel": "@user name"}, {"channel": "https://example.com/channel"},
])
async def test_join_invalid_payload_is_failed_without_telegram_calls(
    worker, acknowledgements, payload,
):
    message = CommandMessage(command_id=uuid4(), name="join_channel", payload=payload)
    async with TestRabbitBroker(worker.broker):
        result = await request_command(worker.broker, message)
    assert result.status == "failed"
    assert result.error
    worker.client.assert_not_awaited()
    worker.client.get_entity.assert_not_awaited()
    acknowledgements.ack.assert_awaited_once()
    acknowledgements.reject.assert_not_awaited()


@pytest.mark.parametrize(("failure", "expected"), [
    (errors.UsernameNotOccupiedError(request=None), "Канал не найден"),
    (errors.ChannelPrivateError(request=None), "Канал недоступен"),
    (errors.UserBannedInChannelError(request=None), "запрещено вступление"),
    (errors.InviteHashExpiredError(request=None), "ссылка недействительна"),
    (errors.ChannelsTooMuchError(request=None), "лимита подписок"),
    (errors.UsersTooMuchError(request=None), "лимит участников"),
    (errors.PeerFloodError(request=None), "временно ограничил"),
    (errors.FloodWaitError(request=None, capture=30), "Повтори через 30 с"),
    (errors.FloodPremiumWaitError(request=None, capture=12), "Повтори через 12 с"),
    (errors.SessionRevokedError(request=None), "повторная авторизация"),
    (errors.ForbiddenError(request=None, message="FORBIDDEN"), "Telegram отклонил"),
])
async def test_join_telegram_rejection_is_failed_and_logged_without_retry(
    worker, acknowledgements, caplog, failure, expected, database, channel,
):
    worker.client.get_entity.side_effect = failure
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": "@market_test"},
    )
    async with TestRabbitBroker(worker.broker):
        result = await request_command(worker.broker, message)
    assert result.status == "failed"
    assert result.result is None
    assert expected in result.error
    acknowledgements.ack.assert_awaited_once()
    acknowledgements.reject.assert_not_awaited()
    assert str(message.command_id) in caplog.text
    assert "name=join_channel" in caplog.text
    assert type(failure).__name__ in caplog.text
    assert expected in caplog.text
    async with database.session() as session:
        assert await session.get(Channel, utils.get_peer_id(channel)) is None


@pytest.mark.parametrize("failure", [
    ConnectionError("network"), errors.ServerError(request=None, message="INTERNAL"),
    errors.TimedOutError(request=None, message="TIMEOUT"),
])
async def test_join_temporary_failure_is_retried_and_logs_traceback(
    worker, acknowledgements, caplog, failure,
):
    worker.client.side_effect = [errors.UserNotParticipantError(request=None), failure, None]
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": "@market_test"},
    )
    async with TestRabbitBroker(worker.broker):
        await worker.broker.publish(message, queue=COMMAND_QUEUE)
        acknowledgements.reject.assert_awaited_once_with(requeue=True)
        acknowledgements.ack.assert_not_awaited()
        result = await request_command(worker.broker, message)
    assert result.status == "done"
    assert result.result["joined"] is True
    acknowledgements.ack.assert_awaited_once()
    assert any(record.exc_info and str(message.command_id) in record.message
               for record in caplog.records)


async def test_join_database_failure_rolls_back_and_redelivery_saves_without_rejoining(
    worker, acknowledgements, database, channel, monkeypatch,
):
    upsert = ChannelRepository.upsert

    async def interrupted(repository, *args):
        await upsert(repository, *args)
        raise OperationalError("INSERT", {}, ConnectionError("database connection lost"))

    monkeypatch.setattr(ChannelRepository, "upsert", interrupted)
    worker.client.side_effect = [errors.UserNotParticipantError(request=None), None, None]
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": "@market_test"},
    )
    async with TestRabbitBroker(worker.broker):
        await worker.broker.publish(message, queue=COMMAND_QUEUE)
        acknowledgements.ack.assert_not_awaited()
        acknowledgements.reject.assert_awaited_once_with(requeue=True)
        async with database.session() as session:
            assert await session.get(Channel, utils.get_peer_id(channel)) is None

        monkeypatch.setattr(ChannelRepository, "upsert", upsert)
        result = await request_command(worker.broker, message)
        assert result.status == "done"
        assert result.result["joined"] is True
        acknowledgements.ack.assert_awaited_once()
        async with database.session() as session:
            [saved] = (await session.scalars(select(Channel))).all()
            assert saved.id == utils.get_peer_id(channel)
            assert saved.title == channel.title
    assert [type(call.args[0]) for call in worker.client.await_args_list] == [
        functions.channels.GetParticipantRequest,
        functions.channels.JoinChannelRequest,
        functions.channels.GetParticipantRequest,
    ]


async def test_join_rpc_result_and_ack_follow_committed_history(
    worker, channel_history, channel, acknowledgements,
):
    channel_id = utils.get_peer_id(channel)

    async def acknowledged(**_kwargs):
        [post] = await worker.observer.post_service.list_posts()
        assert post.text == "Куртка 2500 ₽\n\nРазмер M"
        assert await worker.observer.channel_service.watermark(channel_id) == 3

    acknowledgements.ack.side_effect = acknowledged
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": "@market_test"},
    )
    async with TestRabbitBroker(worker.broker):
        result = await request_command(worker.broker, message)
    assert result.status == "done"
    assert result.result["synchronization"] == {
        "channel_id": str(channel_id), "posts_count": 1, "messages_count": 2,
        "last_message_id": 3,
    }
    acknowledgements.ack.assert_awaited_once()


async def test_join_history_storage_failure_is_requeued_and_retry_finishes_sync(
    worker, channel_history, channel, acknowledgements, monkeypatch,
):
    get_or_create = PostRepository.get_or_create
    monkeypatch.setattr(
        PostRepository, "get_or_create", AsyncMock(side_effect=ConnectionError("storage")),
    )
    message = CommandMessage(
        command_id=uuid4(), name="join_channel", payload={"channel": "@market_test"},
    )
    async with TestRabbitBroker(worker.broker):
        await worker.broker.publish(message, queue=COMMAND_QUEUE)
        acknowledgements.ack.assert_not_awaited()
        acknowledgements.reject.assert_awaited_once_with(requeue=True)
        assert await worker.observer.channel_service.watermark(utils.get_peer_id(channel)) is None
        assert await worker.observer.post_service.list_posts() == []

        monkeypatch.setattr(PostRepository, "get_or_create", get_or_create)
        result = await request_command(worker.broker, message)
    assert result.status == "done"
    assert result.result["synchronization"]["posts_count"] == 1
    acknowledgements.ack.assert_awaited_once()
