import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from faststream.rabbit import TestRabbitBroker
from pydantic import SecretStr
from telethon import types, utils

from tg_market import app, command_worker
from tg_market.config import Settings
from tg_market.messaging import CommandMessage, create_broker, request_command
from tg_market.parsing.llm import ExtractionResponse
from tg_market.repositories import PostRepository
from tg_market.schemas.product import ProductExtraction
from tg_market.services import ChannelService
from tg_market.services.extraction import ExtractionService
from tg_market.telegram.post import Post


class FakeTelegram:
    def __init__(self):
        self.connection_lost = asyncio.get_running_loop().create_future()
        self.opened = 0
        self.closed = 0
        self.messages = {}
        self.versions = {}
        self.iter_dialogs = Mock(side_effect=AssertionError("Обход архива отключён"))
        self.get_entity = AsyncMock(side_effect=AssertionError("Реестр каналов пуст"))
        self.get_messages = AsyncMock(side_effect=self._get_messages)
        self.download_media = AsyncMock(return_value=b"jpeg")
        self.handlers = []
        self.receive_updates = False
        self.live_ready = asyncio.Event()

    def add_event_handler(self, callback, builder):
        self.handlers.append((callback, builder))

    def remove_event_handler(self, callback, builder):
        self.handlers.remove((callback, builder))

    async def set_receive_updates(self, value):
        assert bool(self.handlers) == value
        self.receive_updates = value

    async def catch_up(self):
        assert self.receive_updates and self.handlers
        self.live_ready.set()

    async def emit(self, update):
        assert self.receive_updates
        if isinstance(update, (types.UpdateNewChannelMessage, types.UpdateEditChannelMessage)):
            key = (utils.get_peer_id(update.message.peer_id), update.message.id)
            if update.pts > self.versions.get(key, -1):
                self.messages[key] = update.message
                self.versions[key] = update.pts
        elif isinstance(update, types.UpdateDeleteChannelMessages):
            channel_id = utils.get_peer_id(types.PeerChannel(update.channel_id))
            for message_id in update.messages:
                key = (channel_id, message_id)
                self.messages.pop(key, None)
                self.versions[key] = update.pts
        for callback, builder in list(self.handlers):
            if builder.filter(update):
                await callback(update)

    async def _get_messages(self, channel, *, ids):
        channel_id = utils.get_peer_id(channel)
        return [self.messages.get((channel_id, message_id)) for message_id in ids]

    def is_connected(self):
        return self.opened > self.closed and not self.connection_lost.done()

    @property
    def disconnected(self):
        return asyncio.shield(self.connection_lost)


@pytest.fixture
async def environment(monkeypatch, database, photo_storage):
    client = FakeTelegram()
    monkeypatch.setattr(database, "close", AsyncMock(wraps=database.close))
    settings = Settings(_env_file=None)
    storage = photo_storage
    storage.opened = storage.closed = 0
    workers = []

    @asynccontextmanager
    async def open_storage(_settings):
        assert _settings is settings
        storage.opened += 1
        try:
            yield storage
        finally:
            storage.closed += 1

    def create_worker(*args, **kwargs):
        worker = command_worker.CommandWorker(*args, **kwargs)
        workers.append(worker)
        return worker

    @asynccontextmanager
    async def open_client(_settings):
        client.opened += 1
        try:
            yield client
        finally:
            client.closed += 1

    broker = create_broker()
    ready = asyncio.Event()
    monkeypatch.setattr(app, "open_client", open_client)
    monkeypatch.setattr(app, "open_storage", open_storage)
    monkeypatch.setattr(app, "CommandWorker", create_worker)
    monkeypatch.setattr(app, "settings", settings)
    monkeypatch.setattr(app, "db", database)
    monkeypatch.setattr(command_worker, "db", database)
    monkeypatch.setattr(command_worker, "create_broker", Mock(return_value=broker))
    async with TestRabbitBroker(broker, connect_only=True):
        start = broker.start

        async def notify_started():
            await start()
            ready.set()

        monkeypatch.setattr(broker, "start", AsyncMock(side_effect=notify_started))
        yield SimpleNamespace(
            client=client, database=database, broker=broker, ready=ready,
            storage=storage, workers=workers,
        )


async def test_application_keeps_session_and_answers_with_empty_channel_registry(environment):
    env = environment
    command = CommandMessage(command_id=uuid4(), name="ping")
    task = asyncio.create_task(app.run())
    try:
        async with asyncio.timeout(3):
            await env.ready.wait()
            await env.client.live_ready.wait()
        result = await request_command(env.broker, command)
        assert result.result == {"pong": True, "telegram_connected": True}
        assert not task.done()
        assert env.client.opened == 1
        assert env.client.closed == 0
        assert env.storage.opened == 1 and env.storage.closed == 0
        assert env.workers[0].observer.photo_storage is env.storage
        env.database.close.assert_not_awaited()
        env.client.iter_dialogs.assert_not_called()
        env.client.get_entity.assert_not_called()
        env.client.get_messages.assert_not_called()
        assert env.client.receive_updates
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert env.client.closed == 1
    assert env.storage.closed == 1
    assert not env.client.handlers and not env.client.receive_updates
    assert not env.client.connection_lost.cancelled()
    env.database.close.assert_awaited_once()
    env.broker.stop.assert_awaited_once()


async def test_application_syncs_saved_channels_in_background_on_startup(
    environment, channel_service, post_service, channel, make_message, make_photo_message,
    monkeypatch,
):
    env = environment
    channel_id = utils.get_peer_id(channel)
    for message_id in (1, 2):
        await post_service.save(Post.from_messages([make_message(message_id)], channel))
    original = await post_service.get_for_message(channel_id, 1)
    await channel_service.mark_synced(channel_id, 2)
    messages = {
        1: make_message(1, "Изменено за время простоя"),
        3: make_photo_message(3, text="Куртка 2500 ₽", grouped_id=123),
        4: make_photo_message(4, text="", grouped_id=123),
    }
    started, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def get_entity(_channel):
        started.set()
        await release.wait()
        return channel

    async def iter_messages(_channel, *, min_id=0, max_id=0, reverse=False):
        for message_id, message in sorted(messages.items(), reverse=not reverse):
            if message_id > min_id and (not max_id or message_id < max_id):
                yield message

    mark_synced = ChannelService.mark_synced

    async def notify_synced(service, *args):
        await mark_synced(service, *args)
        completed.set()

    env.client.get_entity.side_effect = get_entity
    env.client.iter_messages = iter_messages
    env.client.get_messages.side_effect = lambda _channel, *, ids: [
        messages.get(message_id) for message_id in ids
    ]
    monkeypatch.setattr(ChannelService, "mark_synced", notify_synced)
    task = asyncio.create_task(app.run())
    try:
        async with asyncio.timeout(5):
            await started.wait()
            # RabbitMQ отвечает, даже пока начальная синхронизация ожидает Telegram.
            result = await request_command(
                env.broker, CommandMessage(command_id=uuid4(), name="ping"),
            )
            assert result.result == {"pong": True, "telegram_connected": True}
            # Live-события приходят уже во время догрузки, до чтения истории этого канала.
            await env.client.emit(types.UpdateNewChannelMessage(messages[3], pts=3, pts_count=1))
            live_post = await post_service.get_for_message(channel_id, 3)
            await env.client.emit(types.UpdateDeleteChannelMessages(
                channel_id=channel.id, messages=[2], pts=4, pts_count=1,
            ))
            assert await channel_service.watermark(channel_id) == 2
            release.set()
            await completed.wait()

        edited = await post_service.get_for_message(channel_id, 1)
        assert edited.id == original.id and edited.text == "Изменено за время простоя"
        assert (await post_service.get_for_message(channel_id, 2)).deleted
        album = await post_service.get_for_message(channel_id, 3)
        assert album.id == live_post.id and album.message_ids == (3, 4)
        assert await channel_service.watermark(channel_id) == 4
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert env.client.closed == env.storage.closed == 1
    env.database.close.assert_awaited_once()
    env.broker.stop.assert_awaited_once()


@pytest.fixture
async def running_observer(environment, channel_service, channel, monkeypatch):
    env = environment
    env.client.get_entity.side_effect = None
    env.client.get_entity.return_value = channel
    synchronized = asyncio.Event()
    mark_synced = ChannelService.mark_synced

    async def empty_history(*_args, **_kwargs):
        for message in ():
            yield message

    async def notify_synced(service, *args):
        await mark_synced(service, *args)
        synchronized.set()

    env.client.iter_messages = empty_history
    monkeypatch.setattr(ChannelService, "mark_synced", notify_synced)
    env.application_task = asyncio.create_task(app.run())
    try:
        async with asyncio.timeout(5):
            await synchronized.wait()
        yield env
    finally:
        env.application_task.cancel()
        await asyncio.gather(env.application_task, return_exceptions=True)
        assert not env.client.handlers and not env.client.receive_updates
        assert env.client.closed == env.storage.closed == 1
        env.database.close.assert_awaited_once()
        env.broker.stop.assert_awaited_once()


async def test_running_application_handles_new_posts_edits_deletions_and_late_album_members(
    running_observer, post_service, channel_service, photo_storage,
    channel, make_photo_message, make_rich_message,
):
    env = running_observer
    env.workers[0].observer.photo_storage = photo_storage
    env.client.download_media = AsyncMock(return_value=b"jpeg")
    channel_id = utils.get_peer_id(channel)
    message = make_rich_message(1, text="Куртка 2500 ₽", photo_ids=(10, 20))
    for _ in range(2):
        await env.client.emit(types.UpdateNewChannelMessage(message, pts=1, pts_count=1))
    [original] = await post_service.list_posts()
    assert original.text == "Куртка 2500 ₽" and all(photo.url for photo in original.photos)

    edited = make_rich_message(1, text="Новая цена", photo_ids=(20, 30))
    await env.client.emit(types.UpdateEditChannelMessage(edited, pts=2, pts_count=1))
    saved = await post_service.get_for_message(channel_id, 1)
    assert saved.id == original.id and saved.text == "Новая цена"
    assert [photo.photo_id for photo in saved.photos] == [20, 30]

    album_id = None
    # Части альбома приходят отдельными updates и могут иметь другой порядок доставки.
    for message_id in (5, 3, 4):
        await env.client.emit(types.UpdateNewChannelMessage(
            make_photo_message(
                message_id, text="Куртка 2500 ₽" if message_id == 5 else f"Фото {message_id}",
                grouped_id=123,
            ),
            pts=message_id + 10, pts_count=1,
        ))
        album = await post_service.get_for_message(channel_id, message_id)
        if album_id is None:
            album_id = album.id
        assert album.id == album_id
    assert album.message_ids == (3, 4, 5)
    assert album.text == "Фото 3\n\nФото 4\n\nКуртка 2500 ₽"
    assert [photo.message_id for photo in album.photos] == [3, 4, 5]

    await env.client.emit(types.UpdateDeleteChannelMessages(
        channel_id=channel.id, messages=[4, 5], pts=20, pts_count=2,
    ))
    remaining = await post_service.get_for_message(channel_id, 5)
    assert remaining.id == album_id and remaining.message_ids == (3,)
    await env.client.emit(types.UpdateDeleteChannelMessages(
        channel_id=channel.id, messages=[1, 3], pts=22, pts_count=2,
    ))
    await env.client.emit(types.UpdateNewChannelMessage(message, pts=1, pts_count=1))
    assert await post_service.list_posts() == []
    assert {post.id for post in await post_service.list_posts(include_deleted=True)} == {
        original.id, album_id,
    }

    # Регистрация нового канала в работающем процессе сразу включает его live-события.
    other_id = utils.get_peer_id(types.PeerChannel(channel.id + 1))
    await channel_service.register(other_id, "Новый канал", "other_market")
    await env.client.emit(types.UpdateNewChannelMessage(
        make_photo_message(3, grouped_id=123, peer_id=types.PeerChannel(channel.id + 1)),
        pts=1, pts_count=1,
    ))
    other = await post_service.get_for_message(other_id, 3)
    assert other.id != album_id and not other.deleted
    assert await channel_service.watermark(channel_id) == 0
    assert await channel_service.watermark(other_id) is None
    assert not env.application_task.done()


async def test_live_post_write_failure_rolls_back_and_stops_running_application(
    running_observer, post_service, message_service, make_photo_message, monkeypatch,
):
    env = running_observer
    link_messages = PostRepository.link_messages

    async def interrupted(repository, *args):
        await link_messages(repository, *args)
        raise RuntimeError("Не удалось сохранить новый пост")

    monkeypatch.setattr(PostRepository, "link_messages", interrupted)
    async with asyncio.timeout(3):
        await env.client.emit(types.UpdateNewChannelMessage(
            make_photo_message(), pts=1, pts_count=1,
        ))
        with pytest.raises(RuntimeError, match="Не удалось сохранить новый пост"):
            await env.application_task
    assert await post_service.list_posts(include_deleted=True) == []
    assert await message_service.list_messages(include_deleted=True) == []


async def test_shutdown_drains_live_transaction_and_ignores_late_callback(
    running_observer, post_service, message_service, make_photo_message, monkeypatch,
):
    env = running_observer
    writing = asyncio.Event()
    messages = env.workers[0].observer.post_service.messages
    ingest = messages.ingest_in_session
    callback = env.client.handlers[0][0]

    async def blocked_write(session, item):
        await ingest(session, item)
        await session.flush()
        writing.set()
        await asyncio.Future()

    monkeypatch.setattr(messages, "ingest_in_session", blocked_write)
    update = types.UpdateNewChannelMessage(make_photo_message(), pts=1, pts_count=1)
    delivery = asyncio.create_task(env.client.emit(update))
    try:
        async with asyncio.timeout(3):
            await writing.wait()
            env.application_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await env.application_task
        await callback(update)
        assert await post_service.list_posts(include_deleted=True) == []
        assert await message_service.list_messages(include_deleted=True) == []
        assert not any(task.get_name() == "telegram-update" for task in asyncio.all_tasks())
    finally:
        delivery.cancel()
        await asyncio.gather(delivery, return_exceptions=True)


@pytest.mark.parametrize("stage", ["set_receive_updates", "catch_up"])
async def test_live_subscription_failure_releases_handlers_and_resources(
    environment, monkeypatch, stage,
):
    env = environment
    monkeypatch.setattr(env.client, stage, AsyncMock(side_effect=[
        ConnectionError("Запуск обработчиков прерван"), None,
    ]))
    with pytest.raises(ConnectionError, match="Запуск обработчиков прерван"):
        await app.run()
    assert env.client.handlers == []
    assert env.client.closed == env.storage.closed == 1
    env.database.close.assert_awaited_once()
    env.broker.stop.assert_awaited_once()


async def test_startup_sync_failure_stops_application_and_closes_resources(
    environment, channel_service,
):
    env = environment
    env.client.get_entity.side_effect = ConnectionError("Начальная синхронизация прервана")
    async with asyncio.timeout(3):
        with pytest.raises(ConnectionError, match="Начальная синхронизация прервана"):
            await app.run()

    assert env.client.closed == env.storage.closed == 1
    assert not env.client.connection_lost.cancelled()
    env.database.close.assert_awaited_once()
    env.broker.stop.assert_awaited_once()


@pytest.mark.parametrize("stop", ["cancel", "disconnect"])
async def test_stopping_during_startup_sync_drains_history_tasks(
    environment, channel_service, channel, make_message, stop,
):
    env = environment
    reading, stopped = asyncio.Event(), asyncio.Event()
    env.client.get_entity.side_effect = None
    env.client.get_entity.return_value = channel

    async def iter_messages(*_args, **_kwargs):
        for message_id in range(1, 21):
            yield make_message(message_id)

    async def get_messages(*_args, **_kwargs):
        reading.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    env.client.iter_messages = iter_messages
    env.client.get_messages.side_effect = get_messages
    task = asyncio.create_task(app.run())
    try:
        async with asyncio.timeout(3):
            await reading.wait()
            if stop == "cancel":
                task.cancel()
                expected = asyncio.CancelledError
            else:
                env.client.connection_lost.set_result(None)
                expected = RuntimeError
            with pytest.raises(expected):
                await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert stopped.is_set()
    assert not any(
        task.get_name() == "startup-sync" or task.get_name().startswith("history-")
        for task in asyncio.all_tasks()
    )
    assert await channel_service.watermark(utils.get_peer_id(channel)) is None
    assert env.client.closed == env.storage.closed == 1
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
    assert env.storage.opened == env.storage.closed == 1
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
    assert env.storage.closed == 1
    env.database.close.assert_awaited_once()
    env.broker.stop.assert_awaited_once()


async def test_telegram_start_failure_closes_storage_and_database(environment, monkeypatch):
    env = environment
    monkeypatch.setattr(
        app, "open_client", Mock(side_effect=ConnectionError("Telegram недоступен")),
    )
    with pytest.raises(ConnectionError, match="Telegram недоступен"):
        await app.run()
    assert env.storage.opened == env.storage.closed == 1
    env.database.close.assert_awaited_once()


async def test_application_extracts_live_posts_and_drains_http_before_closing_resources(
    environment, channel_service, post_service, channel, make_message, make_photo_message,
    monkeypatch,
):
    env = environment
    for key, value in {
        "llm_api_key": SecretStr("test-key"), "llm_poll_interval": 0.01,
        "llm_debounce_seconds": 0, "llm_requests_per_minute": 1000,
    }.items():
        monkeypatch.setattr(app.settings, key, value)
    synced, completed, entered, cancelled = (asyncio.Event() for _ in range(4))
    http = SimpleNamespace(closed=False)
    mark_synced = ChannelService.mark_synced
    complete = ExtractionService.complete

    async def notify_synced(service, *args):
        await mark_synced(service, *args)
        synced.set()

    async def notify_completed(service, *args):
        result = await complete(service, *args)
        completed.set()
        return result

    async def empty_history(*_args, **_kwargs):
        for message in ():
            yield message

    async def extract(text):
        if text == "Куртка 2500 ₽":
            return ExtractionResponse(
                ProductExtraction(classification="product", title="Куртка"),
                "openai/gpt-oss-20b", 500, 100,
            )
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    @asynccontextmanager
    async def open_extractor(_settings):
        try:
            yield SimpleNamespace(parser_key="a" * 64, extract=extract)
        finally:
            http.closed = True

    monkeypatch.setattr(app, "open_extractor", open_extractor)
    monkeypatch.setattr(ChannelService, "mark_synced", notify_synced)
    monkeypatch.setattr(ExtractionService, "complete", notify_completed)
    env.client.get_entity.side_effect = None
    env.client.get_entity.return_value = channel
    env.client.iter_messages = empty_history
    task = asyncio.create_task(app.run())
    try:
        async with asyncio.timeout(5):
            await synced.wait()
            await env.client.emit(types.UpdateNewChannelMessage(
                make_message(3, "Подписывайтесь на канал!"), pts=1, pts_count=1,
            ))
            assert await post_service.list_posts(include_deleted=True) == []
            assert not entered.is_set() and not completed.is_set()
            await env.client.emit(types.UpdateNewChannelMessage(
                make_photo_message(1, text="Куртка 2500 ₽"), pts=2, pts_count=1,
            ))
            await completed.wait()
            [post] = await post_service.list_posts()
            assert post.data.title == "Куртка"
            await env.client.emit(types.UpdateNewChannelMessage(
                make_photo_message(2, text="Худи 3000 ₽"), pts=3, pts_count=1,
            ))
            await entered.wait()
            result = await request_command(
                env.broker, CommandMessage(command_id=uuid4(), name="ping"),
            )
            assert result.result["pong"]
            assert not http.closed
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert cancelled.is_set() and http.closed
    assert env.client.closed == env.storage.closed == 1
    env.database.close.assert_awaited_once()
    env.broker.stop.assert_awaited_once()
    pending = await post_service.get_for_message(utils.get_peer_id(channel), 2)
    assert pending.data.processing.status == "pending" and pending.data.classification is None
    assert not any(task.get_name() == "product-extraction" for task in asyncio.all_tasks())
