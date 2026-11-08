import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, call

import pytest
from sqlalchemy import delete, func, select
from telethon import TelegramClient, errors, types, utils

from tg_market.db.models import Channel, Message
from tg_market.schemas import PostData
from tg_market.services import ChannelService
from tg_market.telegram.observer import Observer, telegram_call
from tg_market.telegram.post import Post
from tg_market.telegram.records import snapshot, utcnow


class FakeTelegram:
    def __init__(self, channel, messages=()):
        self.channel = channel
        self.messages = {message.id: message for message in messages}
        self.handler = None
        self.running = asyncio.Event()
        self.connection_lost = asyncio.get_running_loop().create_future()
        self.stopped = False
        self.download_media = AsyncMock(
            side_effect=lambda photo, **_kwargs: f"photo:{photo.id}".encode(),
        )

    async def get_entity(self, _channel):
        assert utils.get_peer_id(_channel) == utils.get_peer_id(self.channel)
        return self.channel

    async def get_messages(self, _channel, *, ids=None, limit=100, min_id=0, max_id=0, offset_id=0):
        assert utils.get_peer_id(_channel) == utils.get_peer_id(self.channel)
        if ids is not None:
            return [self.messages.get(message_id) for message_id in ids]
        return [
            message for message_id, message in sorted(self.messages.items(), reverse=True)
            if message_id > min_id
            and (not max_id or message_id < max_id)
            and (not offset_id or message_id < offset_id)
        ][:limit]

    async def iter_messages(self, _channel, *, reverse=False, min_id=0, max_id=0):
        assert utils.get_peer_id(_channel) == utils.get_peer_id(self.channel)
        for message_id, message in sorted(self.messages.items(), reverse=not reverse):
            if message_id > min_id and (not max_id or message_id < max_id):
                yield message

    def add_event_handler(self, callback, _builder):
        self.handler = callback

    def remove_event_handler(self, _callback, _builder):
        self.handler = None
        self.stopped = True

    async def set_receive_updates(self, value):
        assert (self.handler is not None) == value

    async def catch_up(self):
        pass

    @property
    def disconnected(self):
        self.running.set()
        return asyncio.shield(self.connection_lost)


@pytest.fixture
def make_observer(channel_service, post_service):
    def factory(client, *, photo_storage=None):
        # Эти проверки изолируют синхронизацию на произвольном содержимом.
        # Входной фильтр по умолчанию проверяется ниже через make_filtered_observer.
        return Observer(
            client, channel_service=channel_service, post_service=post_service,
            photo_storage=photo_storage, post_filter=None,
        )
    return factory


@pytest.fixture
def make_filtered_observer(channel_service, post_service):
    def factory(client, *, photo_storage=None):
        return Observer(
            client, channel_service=channel_service, post_service=post_service,
            photo_storage=photo_storage,
        )
    return factory


@pytest.mark.parametrize("watermark", [None, 2])
async def test_latest_read_saves_one_post_and_preserves_history_checkpoint(
    make_observer, message_service, channel_service, database, channel, make_message, watermark,
):
    channel_id = utils.get_peer_id(channel)
    if watermark is not None:
        await channel_service.mark_synced(channel_id, watermark)
    client = FakeTelegram(channel, [make_message(message_id) for message_id in range(3, 6)])
    observer = make_observer(client)

    post = await observer.synchronize_latest(channel)
    await observer.synchronize_latest(channel)

    assert isinstance(post, PostData)
    assert post.channel_id == channel_id
    assert post.grouped_id is None
    assert post.message_ids == (5,)
    assert post.text == "Куртка 2 500 ₽ @seller"
    assert post.photos == ()
    rows = await message_service.list_messages()
    assert [row.message_id for row in rows] == [5]
    assert rows[0].text == post.text
    assert await channel_service.watermark(channel_id) == watermark
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Message)) == 1


async def test_latest_read_skips_service_and_empty_messages(
    make_observer, message_service, channel, make_message,
):
    service = types.MessageService(
        id=3, peer_id=types.PeerChannel(channel.id), date=channel.date,
        action=types.MessageActionChatEditTitle(title="Новое название"),
    )
    client = FakeTelegram(channel, [
        make_message(1), make_message(2), service,
        types.MessageEmpty(id=4, peer_id=types.PeerChannel(channel.id)),
    ])
    observer = make_observer(client)

    await observer.synchronize_latest(channel)

    rows = await message_service.list_messages()
    assert [row.message_id for row in rows] == [2]


async def test_empty_latest_read_preserves_saved_posts(
    make_observer, message_service, channel, make_message,
):
    await message_service.ingest(snapshot(make_message(), channel, origin="live_new", pts=1))
    observer = make_observer(FakeTelegram(channel))

    assert await observer.synchronize_latest(channel) is None

    rows = await message_service.list_messages()
    assert [row.message_id for row in rows] == [1]
    assert rows[0].text == make_message().message


@pytest.mark.parametrize("caption_id", [3, 5, 7, None])
async def test_latest_album_saves_all_photos_and_its_own_caption(
    make_observer, message_service, channel_service, database, channel, make_message, caption_id,
):
    grouped_id = 14347576883189090
    caption = "Куртка 2 500 ₽ @seller"
    album = [
        make_message(
            message_id, caption if message_id == caption_id else "", grouped_id=grouped_id,
            media=types.MessageMediaPhoto(photo=types.Photo(
                id=100 + message_id, access_hash=456, file_reference=b"reference",
                date=channel.date, sizes=[types.PhotoSize(type="x", w=640, h=800, size=1000)],
                dc_id=2,
            )),
        )
        for message_id in (3, 5, 7)
    ]
    service = types.MessageService(
        id=6, peer_id=types.PeerChannel(channel.id), date=channel.date,
        action=types.MessageActionChatEditTitle(title="Новое название"),
    )
    client = FakeTelegram(channel, [
        make_message(1, "Ещё более старый пост"),
        make_message(2, "Другой товар 900 € @other_seller", grouped_id=123),
        *album, service, types.MessageEmpty(id=8, peer_id=types.PeerChannel(channel.id)),
    ])
    get_messages = client.get_messages

    async def short_page(*args, **kwargs):
        messages = await get_messages(*args, **kwargs)
        return messages if kwargs.get("ids") is not None else messages[:2]

    # Короткие страницы и пропуски ID не должны обрезать альбом.
    client.get_messages = short_page
    observer = make_observer(client)
    channel_id = utils.get_peer_id(channel)
    await channel_service.mark_synced(channel_id, 2)

    post = await observer.synchronize_latest(channel)
    await observer.synchronize_latest(channel)

    assert isinstance(post, PostData)
    assert post.grouped_id == grouped_id
    assert post.message_ids == (3, 5, 7)
    assert post.text == (caption if caption_id is not None else "")
    assert [(photo.message_id, photo.photo_id) for photo in post.photos] == [
        (3, 103), (5, 105), (7, 107),
    ]
    assert all(photo.url is None for photo in post.photos)
    assert post.source_url == f"https://t.me/{channel.username}/3"
    rows = await message_service.list_messages()
    assert {row.message_id for row in rows} == {3, 5, 7}
    for row in rows:
        assert row.grouped_id == grouped_id
        assert row.photos[0].id == 100 + row.message_id
        assert row.text == (caption if row.message_id == caption_id else "")
    assert await channel_service.watermark(channel_id) == 2
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Message)) == 3


async def test_latest_album_read_failure_can_be_retried_without_partial_snapshots(
    make_observer, message_service, channel, make_message,
):
    client = FakeTelegram(channel, [
        make_message(1, grouped_id=123), make_message(2, "", grouped_id=123),
    ])
    get_messages = client.get_messages

    async def interrupted(*args, **kwargs):
        if kwargs.get("offset_id"):
            raise ConnectionError("Чтение альбома прервано")
        return await get_messages(*args, **kwargs)

    client.get_messages = interrupted
    observer = make_observer(client)
    with pytest.raises(ConnectionError, match="Чтение альбома прервано"):
        await observer.synchronize_latest(channel)
    assert await message_service.list_messages() == []

    client.get_messages = get_messages
    await observer.synchronize_latest(channel)
    assert await message_service.active_ids(utils.get_peer_id(channel)) == [1, 2]


async def test_restart_recovers_whole_gap_and_rechecks_old_posts(
    make_observer, message_service, channel_service, channel, make_message,
):
    client = FakeTelegram(channel, [make_message(i) for i in range(1, 6)])
    observer = make_observer(client)
    channel_id = utils.get_peer_id(channel)
    await observer.synchronize(channel, initial_limit=2)
    assert await message_service.active_ids(channel_id) == [4, 5]
    assert await channel_service.watermark(channel_id) == 5

    client.messages.update({i: make_message(i) for i in range(6, 241)})
    client.messages[4] = make_message(4, "Теперь 60 €", edit_date=channel.date + timedelta(hours=1))
    del client.messages[5]
    restarted = make_observer(client)
    await restarted.on_update(
        types.UpdateNewChannelMessage(client.messages[240], pts=240, pts_count=1)
    )
    assert await channel_service.watermark(channel_id) == 5
    await restarted.synchronize(channel, initial_limit=2)

    assert await message_service.active_ids(channel_id) == [4, *range(6, 241)]
    assert await channel_service.watermark(channel_id) == 240
    rows = {row.message_id: row for row in await message_service.list_messages(
        limit=300, include_deleted=True
    )}
    assert rows[5].deleted
    assert rows[4].text == "Теперь 60 €"


async def test_startup_sync_restores_posts_albums_photos_and_old_changes(
    make_observer, post_service, channel_service, photo_storage,
    channel, make_message, make_photo_message,
):
    client = FakeTelegram(channel, [
        make_photo_message(1, photo_id=10), make_message(2),
        make_photo_message(3, grouped_id=123), make_photo_message(4, grouped_id=123),
    ])
    await make_observer(client).synchronize_history(channel)
    channel_id = utils.get_peer_id(channel)
    originals = {post.id for post in await post_service.list_posts()}
    album_id = (await post_service.get_for_message(channel_id, 3)).id
    client.messages[1] = make_photo_message(1, photo_id=20, text="Новая подпись и фото")
    del client.messages[2]
    del client.messages[3]
    client.messages[4] = make_photo_message(4, grouped_id=123, text="Актуальная подпись")
    client.messages.update({
        5: make_photo_message(5, grouped_id=123, text="Продолжение альбома"),
        6: make_photo_message(6, grouped_id=456),
        7: make_photo_message(7, grouped_id=456),
        **{message_id: make_message(message_id) for message_id in range(8, 232)},
    })
    client.iter_messages = Mock(wraps=client.iter_messages)
    restarted = make_observer(client, photo_storage=photo_storage)

    await restarted.synchronize_registered()

    assert client.iter_messages.call_args_list[0].kwargs["min_id"] == 4
    assert await channel_service.watermark(channel_id) == 231
    assert await post_service.counts(channel_id) == (len(client.messages) - 2, len(client.messages))
    photo_post = await post_service.get_for_message(channel_id, 1)
    assert photo_post.id in originals and photo_post.text == "Новая подпись и фото"
    assert [(photo.photo_id, photo.url) for photo in photo_post.photos] == [
        (20, f"https://photos.example.com/{channel_id}/1/20.jpg"),
    ]
    deleted = await post_service.get_for_message(channel_id, 2)
    assert deleted.id in originals and deleted.deleted and deleted.message_ids == ()
    album = await post_service.get_for_message(channel_id, 3)
    assert album.id == album_id and not album.deleted and album.message_ids == (4, 5)
    assert album.text == "Актуальная подпись\n\nПродолжение альбома"
    assert (await post_service.get_for_message(channel_id, 6)).message_ids == (6, 7)

    posts = await post_service.list_posts(limit=300, include_deleted=True)
    await make_observer(client, photo_storage=photo_storage).synchronize_registered()
    assert await post_service.list_posts(limit=300, include_deleted=True) == posts
    assert photo_storage.upload_photo.await_count == 5


async def test_startup_sync_marks_fully_deleted_channel_posts_without_lowering_checkpoint(
    make_observer, post_service, channel_service, channel, make_message,
):
    client = FakeTelegram(channel, [make_message(1), make_message(2)])
    await make_observer(client).synchronize_history(channel)
    client.messages.clear()

    await make_observer(client).synchronize_registered()

    assert await post_service.list_posts() == []
    posts = await post_service.list_posts(include_deleted=True)
    assert len(posts) == 2 and all(post.deleted for post in posts)
    assert await channel_service.watermark(utils.get_peer_id(channel)) == 2


@pytest.mark.parametrize("watermark", [None, 2])
async def test_failed_startup_reconciliation_retries_from_last_successful_checkpoint(
    make_observer, post_service, channel_service, channel, make_message, watermark,
):
    channel_id = utils.get_peer_id(channel)
    for message_id in (1, 2):
        await post_service.save(Post.from_messages([make_message(message_id)], channel))
    if watermark is not None:
        await channel_service.mark_synced(channel_id, watermark)
    client = FakeTelegram(channel, [make_message(i) for i in range(1, 5)])
    get_messages = client.get_messages

    async def incomplete_response(*args, **kwargs):
        if len(kwargs.get("ids", [])) > 1:
            return [None]
        return await get_messages(*args, **kwargs)

    client.get_messages = incomplete_response
    with pytest.raises(RuntimeError, match="неполный ответ"):
        await make_observer(client).synchronize_registered()
    assert await channel_service.watermark(channel_id) == watermark
    partial = await post_service.list_posts(include_deleted=True)
    assert len(partial) == 4 and all(not post.deleted for post in partial)
    assert not any(task.get_name().startswith("history-") for task in asyncio.all_tasks())

    client.get_messages = get_messages
    await make_observer(client).synchronize_registered()
    assert await post_service.list_posts(include_deleted=True) == partial
    assert await channel_service.watermark(channel_id) == 4


@pytest.mark.parametrize("failure", ["private", "invalid", "banned", "forbidden", "unknown"])
async def test_unavailable_channel_does_not_prevent_other_channels_startup_sync(
    make_observer, post_service, channel_service, channel, make_message, failure,
):
    blocked_id = utils.get_peer_id(types.PeerChannel(channel.id + 1))
    await channel_service.register(blocked_id, "Недоступный канал", None)
    blocked = types.Channel(
        id=channel.id + 1, title="Недоступный канал", photo=types.ChatPhotoEmpty(),
        date=channel.date, broadcast=True,
    )
    await post_service.save(Post.from_messages([
        make_message(1, peer_id=types.PeerChannel(blocked.id)),
    ], blocked))
    original = await post_service.get_for_message(blocked_id, 1)
    await channel_service.mark_synced(blocked_id, 1)
    client = FakeTelegram(channel, [make_message(2)])
    responses = {
        "private": errors.ChannelPrivateError(request=None),
        "invalid": errors.ChannelInvalidError(request=None),
        "banned": errors.UserBannedInChannelError(request=None),
        "forbidden": types.ChannelForbidden(id=blocked.id, access_hash=43, title=blocked.title),
        "unknown": ValueError("Неизвестная сущность"),
    }
    client.get_entity = AsyncMock(side_effect=[responses[failure], channel])

    await make_observer(client).synchronize_registered()

    assert await post_service.get_for_message(blocked_id, 1) == original
    assert await channel_service.watermark(blocked_id) == 1
    assert (await post_service.get_for_message(utils.get_peer_id(channel), 2)).message_ids == (2,)


async def test_interrupted_scan_keeps_watermark(
    make_observer, message_service, channel_service, channel, make_message, monkeypatch,
):
    client = FakeTelegram(channel, [make_message(i) for i in range(3, 221)])
    observer = make_observer(client)
    channel_id = utils.get_peer_id(channel)
    await channel_service.mark_synced(channel_id, 2)
    original = client.get_messages

    async def interrupt(*args, **kwargs):
        if kwargs.get("offset_id"):
            raise ConnectionError("Disconnected during pagination")
        return await original(*args, **kwargs)

    monkeypatch.setattr(client, "get_messages", interrupt)
    with pytest.raises(ConnectionError):
        await observer.synchronize(channel, initial_limit=2)
    assert await channel_service.watermark(channel_id) == 2
    monkeypatch.setattr(client, "get_messages", original)
    await observer.synchronize(channel, initial_limit=2)
    assert await message_service.active_ids(channel_id) == list(range(3, 221))
    assert await channel_service.watermark(channel_id) == 220


async def test_peerless_delete_cannot_delete_channel_messages(
    make_observer, message_service, channel, make_message,
):
    observer = make_observer(FakeTelegram(channel))
    await observer.on_update(types.UpdateNewChannelMessage(make_message(), pts=1, pts_count=1))
    await observer.on_update(types.UpdateDeleteMessages(messages=[1], pts=2, pts_count=1))
    await observer.on_update(types.UpdateDeleteChannelMessages(
        channel_id=999, messages=[1], pts=2, pts_count=1
    ))
    assert len(await message_service.list_messages()) == 1
    await observer.on_update(types.UpdateDeleteChannelMessages(
        channel_id=channel.id, messages=[1], pts=3, pts_count=1
    ))
    assert await message_service.list_messages() == []
    assert (await message_service.list_messages(include_deleted=True))[0].deleted


async def test_live_edit_or_delete_before_new_delivery_cannot_restore_old_content(
    make_observer, post_service, message_service, channel, make_photo_message,
):
    observer = make_observer(FakeTelegram(channel))
    channel_id = utils.get_peer_id(channel)
    edited = make_photo_message(
        1, text="Продано", photo_id=20, edit_date=channel.date + timedelta(hours=1),
    )
    await observer.on_update(types.UpdateEditChannelMessage(edited, pts=2, pts_count=1))
    original = await post_service.get_for_message(channel_id, 1)
    await observer.on_update(types.UpdateNewChannelMessage(
        make_photo_message(1, text="В продаже", photo_id=10), pts=1, pts_count=1,
    ))
    assert await post_service.get_for_message(channel_id, 1) == original
    assert original.text == "Продано" and original.photos[0].photo_id == 20

    await observer.on_update(types.UpdateDeleteChannelMessages(
        channel_id=channel.id, messages=[2], pts=4, pts_count=1,
    ))
    await observer.on_update(types.UpdateNewChannelMessage(
        make_photo_message(2, grouped_id=123), pts=3, pts_count=1,
    ))
    assert await post_service.get_for_message(channel_id, 2) is None
    assert await post_service.list_posts(include_deleted=True) == [original]
    sources = {item.message_id: item for item in await message_service.list_messages(
        include_deleted=True,
    )}
    assert sources[2].deleted


async def test_live_updates_follow_database_registration_without_restart(
    make_observer, message_service, database, channel, make_message,
):
    observer = make_observer(FakeTelegram(channel))
    channel_id = utils.get_peer_id(channel)
    updates = [
        types.UpdateNewChannelMessage(make_message(), pts=1, pts_count=1),
        types.UpdateEditChannelMessage(make_message(text="Продано"), pts=2, pts_count=1),
        types.UpdateDeleteChannelMessages(
            channel_id=channel.id, messages=[1], pts=3, pts_count=1,
        ),
    ]
    # Изменения реестра после создания Observer сразу влияют на обработку обновлений.
    async with database.transaction() as session:
        await session.execute(delete(Channel).where(Channel.id == channel_id))
    for update in updates:
        await observer.on_update(update)
    assert await message_service.list_messages(include_deleted=True) == []
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Message)) == 0

    await ChannelService(database).register(channel_id, channel.title, channel.username)
    await observer.on_update(updates[0])
    assert await message_service.active_ids(channel_id) == [1]
    await observer.on_update(updates[1])
    assert (await message_service.list_messages())[0].text == "Продано"
    await observer.on_update(updates[2])
    assert (await message_service.list_messages(include_deleted=True))[0].deleted


@pytest.mark.parametrize("username", ["renamed_market", None])
async def test_live_update_uses_current_database_metadata(
    make_observer, message_service, channel_service, channel, make_message, username,
):
    client = FakeTelegram(channel)
    client.get_entity = AsyncMock(wraps=client.get_entity)
    client.get_messages = AsyncMock(wraps=client.get_messages)
    observer = make_observer(client)
    await observer.on_update(types.UpdateNewChannelMessage(make_message(), pts=1, pts_count=1))

    channel_id = utils.get_peer_id(channel)
    await channel_service.register(channel_id, "Новое название", username)
    await observer.on_update(types.UpdateEditChannelMessage(
        make_message(text="Продано"), pts=2, pts_count=1,
    ))

    [row] = await message_service.list_messages()
    assert row.channel_id == channel_id
    assert row.text == "Продано"
    prefix = f"https://t.me/{username}" if username else f"https://t.me/c/{channel.id}"
    assert row.source_url == f"{prefix}/1"
    assert channel.username == "market_test"
    client.get_entity.assert_not_awaited()
    client.get_messages.assert_not_awaited()


async def test_ambiguous_live_update_rereads_by_peer_id_with_database_metadata(
    make_observer, message_service, channel_service, channel, make_message,
):
    # У правки и снимка одинаковая дата без общего pts: нужно прочитать актуальное сообщение.
    await message_service.ingest(snapshot(make_message(), channel, origin="history"))
    edited = make_message(text="Продано")
    client = FakeTelegram(channel, [edited])
    client.get_messages = AsyncMock(wraps=client.get_messages)
    observer = make_observer(client)
    channel_id = utils.get_peer_id(channel)
    await channel_service.register(channel_id, channel.title, None)

    await observer.on_update(types.UpdateEditChannelMessage(edited, pts=2, pts_count=1))

    client.get_messages.assert_awaited_once_with(channel_id, ids=[1])
    [row] = await message_service.list_messages()
    assert row.text == "Продано"
    assert row.source_url == f"https://t.me/c/{channel.id}/1"


async def test_periodic_sync_picks_up_channels_registered_between_passes(
    make_observer, message_service, channel_service, database, channel, make_message,
):
    other = types.Channel(
        id=channel.id + 1, title="Другой канал", photo=types.ChatPhotoEmpty(), date=channel.date,
        username="other_market", broadcast=True, access_hash=43,
    )
    channel_id, other_id = utils.get_peer_id(channel), utils.get_peer_id(other)
    sources = {
        channel_id: FakeTelegram(channel, [make_message(1)]),
        other_id: FakeTelegram(other, [make_message(2, peer_id=types.PeerChannel(other.id))]),
    }
    client = FakeTelegram(channel)

    async def get_entity(peer_id):
        assert isinstance(peer_id, int)
        return sources[peer_id].channel

    async def get_messages(entity, **kwargs):
        return await sources[utils.get_peer_id(entity)].get_messages(entity, **kwargs)

    client.get_entity = get_entity
    client.get_messages = get_messages
    observer = make_observer(client)
    completed = {channel_id: asyncio.Event(), other_id: asyncio.Event()}
    synchronize = observer.synchronize

    async def track_sync(peer_id, **kwargs):
        await synchronize(peer_id, **kwargs)
        completed[peer_id].set()

    observer.synchronize = track_sync
    watcher = asyncio.create_task(observer._sync_loop(initial_limit=1, interval=1))
    try:
        await asyncio.wait_for(completed[channel_id].wait(), timeout=5)
        await ChannelService(database).register(other_id, other.title, other.username)
        await asyncio.wait_for(completed[other_id].wait(), timeout=5)
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)

    rows = await message_service.list_messages()
    assert {(row.channel_id, row.message_id) for row in rows} == {
        (channel_id, 1), (other_id, 2),
    }
    assert await channel_service.watermark(channel_id) == 1
    assert await channel_service.watermark(other_id) == 2


@pytest.mark.parametrize("failure", [
    "wrong_id", "wrong_peer", "empty_peer", "incomplete", "access",
])
async def test_invalid_reconcile_response_never_becomes_deletion(
    make_observer, message_service, channel, make_message, failure,
):
    client = FakeTelegram(channel)
    observer = make_observer(client)
    for message_id in (1, 2):
        await message_service.ingest(
            snapshot(make_message(message_id), channel, origin="live_new", pts=1),
        )
    if failure == "access":
        client.get_messages = AsyncMock(side_effect=errors.ChannelPrivateError(request=None))
    else:
        if failure == "wrong_id":
            response = [None, make_message(99)]
        elif failure == "wrong_peer":
            response = [None, make_message(2, peer_id=types.PeerChannel(99))]
        elif failure == "empty_peer":
            response = [None, types.MessageEmpty(id=2, peer_id=types.PeerChannel(99))]
        else:
            response = [None]
        client.get_messages = AsyncMock(return_value=response)
    with pytest.raises((RuntimeError, ValueError, errors.ChannelPrivateError)):
        await observer.reconcile_ids(channel, [1, 2])
    assert len(await message_service.list_messages()) == 2


async def test_reconcile_retries_when_live_edit_arrives_during_read(
    make_observer, message_service, channel, make_message,
):
    original = make_message()
    edited = make_message(text="Продано", edit_date=channel.date + timedelta(hours=1))
    client = FakeTelegram(channel)
    observer = make_observer(client)
    await message_service.ingest(snapshot(original, channel, origin="live_new", pts=1))
    reads = 0

    async def raced_read(*args, **kwargs):
        nonlocal reads
        reads += 1
        if reads == 1:
            await observer.on_update(types.UpdateEditChannelMessage(edited, pts=2, pts_count=1))
            return [original]
        return [edited]

    client.get_messages = raced_read
    await observer.reconcile_ids(channel, [1])
    assert reads == 2
    rows = await message_service.list_messages()
    assert rows[0].text == "Продано"


async def test_callback_storage_failure_stops_observer(
    make_observer, message_service, channel, make_message, monkeypatch,
):
    client = FakeTelegram(channel)
    observer = make_observer(client)
    watcher = asyncio.create_task(observer.run())
    try:
        await asyncio.wait_for(client.running.wait(), timeout=3)
        monkeypatch.setattr(
            observer.post_service.messages, "ingest_in_session",
            AsyncMock(side_effect=RuntimeError("Storage failed")),
        )
        await client.handler(types.UpdateNewChannelMessage(make_message(), pts=1, pts_count=1))
        with pytest.raises(RuntimeError, match="Storage failed"):
            await asyncio.wait_for(watcher, timeout=3)
        assert client.handler is None
        assert client.stopped
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


async def test_flood_wait_retries_the_request(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr("tg_market.telegram.observer.asyncio.sleep", sleep)
    operation = AsyncMock(side_effect=[errors.FloodWaitError(request=None, capture=65), "result"])
    assert await telegram_call(operation, "channel") == "result"
    sleep.assert_awaited_once_with(65)


async def test_full_history_groups_posts_and_rechecks_edits_and_deletions(
    make_observer, post_service, channel_service, channel, make_message,
):
    client = FakeTelegram(channel, [
        make_message(1, "Одиночный пост"),
        make_message(3, "Первая подпись", grouped_id=9007199254740993),
        types.MessageService(
            id=4, peer_id=types.PeerChannel(channel.id), date=channel.date,
            action=types.MessageActionChatEditTitle(title="Название"),
        ),
        make_message(5, "Вторая подпись", grouped_id=9007199254740993),
        make_message(6, "Следующий пост"),
        make_message(8, "Альбом", grouped_id=456),
        make_message(9, "", grouped_id=456),
        types.MessageEmpty(id=10, peer_id=types.PeerChannel(channel.id)),
        make_message(12, "Последний альбом", grouped_id=789),
        make_message(14, "", grouped_id=789),
    ])
    observer = make_observer(client)
    channel_id = utils.get_peer_id(channel)

    result = await observer.synchronize_history(channel)
    assert result.model_dump(mode="json") == {
        "channel_id": str(channel_id), "posts_count": 5, "messages_count": 8,
        "last_message_id": 14,
    }
    rows = {post.last_message_id: post for post in await post_service.list_posts()}
    assert rows[1].message_ids == (1,)
    assert rows[5].message_ids == (3, 5)
    assert rows[5].text == "Первая подпись\n\nВторая подпись"
    assert rows[6].message_ids == (6,)
    assert rows[9].message_ids == (8, 9)
    assert rows[14].message_ids == (12, 14)

    del client.messages[1]
    del client.messages[14]
    client.messages[12] = make_message(
        12, "Изменённая подпись", grouped_id=789, edit_date=utcnow(),
    )
    result = await observer.synchronize_history(channel)
    assert result.posts_count == 4
    assert result.messages_count == 6
    assert result.last_message_id == 14
    assert await channel_service.watermark(channel_id) == 14
    rows = {post.grouped_id: post for post in await post_service.list_posts()}
    assert rows[789].message_ids == (12,)
    assert rows[789].last_message_id == 12
    assert rows[789].text == "Изменённая подпись"
    assert len(await post_service.list_posts(include_deleted=True)) == 5


async def test_history_includes_messages_and_album_members_published_during_read(
    make_observer, post_service, channel_service, channel, make_message,
):
    client = FakeTelegram(channel, [
        make_message(1, "Первый пост"), make_message(2, "Начало альбома", grouped_id=123),
    ])
    iter_messages = client.iter_messages

    async def growing_history(_channel, *, min_id=0, **kwargs):
        async for message in iter_messages(_channel, min_id=min_id, **kwargs):
            yield message
        if min_id == 0:
            # Следующая страница уже содержит сообщения, которых не было в начале синхронизации.
            client.messages.update({
                3: make_message(3, "Продолжение альбома", grouped_id=123),
                4: make_message(4, "Новый пост"),
            })
            async for message in iter_messages(_channel, min_id=2, **kwargs):
                yield message

    client.iter_messages = growing_history
    result = await make_observer(client).synchronize_history(channel)
    channel_id = utils.get_peer_id(channel)

    assert result.posts_count == 3
    assert result.messages_count == 4
    assert result.last_message_id == await channel_service.watermark(channel_id) == 4
    album = await post_service.get_for_message(channel_id, 2)
    assert album.message_ids == (2, 3)
    assert album.text == "Начало альбома\n\nПродолжение альбома"
    assert (await post_service.get_for_message(channel_id, 4)).text == "Новый пост"


@pytest.mark.parametrize("grouped_id", [None, 123])
async def test_history_catches_up_after_saving_queued_posts(
    make_observer, post_service, channel_service, channel, make_message, monkeypatch, grouped_id,
):
    client = FakeTelegram(channel, [make_message(1, "Первый текст", grouped_id=grouped_id)])
    observer = make_observer(client)
    channel_id = utils.get_peer_id(channel)
    save = post_service.save
    first_post_id = None

    async def publish_while_saving(post, **kwargs):
        nonlocal first_post_id
        result = await save(post, **kwargs)
        if post.message_ids == (1,):
            first_post_id = (await post_service.get_for_message(channel_id, 1)).id
            client.messages[2] = make_message(2, "Новый текст", grouped_id=grouped_id)
        return result

    monkeypatch.setattr(post_service, "save", publish_while_saving)
    result = await observer.synchronize_history(channel)

    assert result.posts_count == (2 if grouped_id is None else 1)
    assert result.messages_count == 2
    assert result.last_message_id == await channel_service.watermark(channel_id) == 2
    first = await post_service.get_for_message(channel_id, 1)
    second = await post_service.get_for_message(channel_id, 2)
    assert first.id == first_post_id
    if grouped_id is None:
        assert first.id != second.id
        assert second.text == "Новый текст"
    else:
        assert first.id == second.id
        assert first.message_ids == (1, 2)
        assert first.text == "Первый текст\n\nНовый текст"


async def test_history_catches_messages_published_during_reconciliation(
    make_observer, post_service, channel_service, channel, make_message,
):
    client = FakeTelegram(channel, [make_message(1)])
    observer = make_observer(client)
    reconcile_ids = observer.reconcile_ids

    async def publish_during_reconciliation(*args):
        await reconcile_ids(*args)
        client.messages[2] = make_message(2, "Опубликовано во время сверки")

    observer.reconcile_ids = publish_during_reconciliation
    result = await observer.synchronize_history(channel)
    channel_id = utils.get_peer_id(channel)

    assert result.posts_count == result.messages_count == 2
    assert result.last_message_id == await channel_service.watermark(channel_id) == 2
    assert (await post_service.get_for_message(channel_id, 2)).text == (
        "Опубликовано во время сверки"
    )


@pytest.mark.parametrize("ending", ["no_messages", "service", "empty"])
async def test_history_checkpoint_includes_read_ids_without_publications(
    make_observer, post_service, channel_service, channel, ending,
):
    messages = []
    if ending == "service":
        messages.append(types.MessageService(
            id=8, peer_id=types.PeerChannel(channel.id), date=channel.date,
            action=types.MessageActionChatEditTitle(title="Новое название"),
        ))
    elif ending == "empty":
        messages.append(types.MessageEmpty(id=8, peer_id=types.PeerChannel(channel.id)))

    result = await make_observer(FakeTelegram(channel, messages)).synchronize_history(channel)

    assert result.posts_count == result.messages_count == 0
    assert result.last_message_id == (8 if messages else 0)
    assert await channel_service.watermark(utils.get_peer_id(channel)) == result.last_message_id
    assert await post_service.list_posts(include_deleted=True) == []


@pytest.mark.parametrize("change", ["edit", "delete"])
async def test_history_rereads_earlier_album_members_before_saving(
    make_observer, post_service, channel, make_message, change,
):
    first = make_message(2, "Старая подпись", grouped_id=123)
    second = make_message(3, "Другая подпись", grouped_id=123)
    client = FakeTelegram(channel, [first, second])

    async def raced_history(*_args, min_id=0, **_kwargs):
        if min_id >= second.id:
            return
        yield first
        if change == "edit":
            client.messages[2] = make_message(
                2, "Новая подпись", grouped_id=123, edit_date=utcnow(),
            )
        else:
            del client.messages[2]
        yield second

    client.iter_messages = raced_history
    result = await make_observer(client).synchronize_history(channel)

    [post] = await post_service.list_posts()
    expected_text = "Новая подпись\n\nДругая подпись" if change == "edit" else "Другая подпись"
    assert post.text == expected_text
    assert post.message_ids == ((2, 3) if change == "edit" else (3,))
    assert result.messages_count == post.message_len


@pytest.mark.parametrize("keeps_changing", [False, True])
async def test_album_edited_during_reread_retries_all_ids_with_a_limit(
    make_observer, post_service, channel_service, channel, make_message, keeps_changing,
):
    client = FakeTelegram(channel, [
        make_message(2, grouped_id=123), make_message(3, "", grouped_id=123),
    ])
    get_messages = client.get_messages
    album_reads = []

    async def raced_read(*args, **kwargs):
        if kwargs.get("ids") is not None:
            album_reads.append(kwargs["ids"])
            if len(album_reads) == 1 or keeps_changing:
                client.messages[2] = make_message(
                    2, "Правка во время запроса", grouped_id=123, edit_date=utcnow(),
                )
        return await get_messages(*args, **kwargs)

    client.get_messages = raced_read
    observer = make_observer(client)
    if keeps_changing:
        with pytest.raises(RuntimeError, match="Публикация менялась"):
            await observer.synchronize_history(channel)
        assert album_reads == [[2, 3]] * 3
        assert await post_service.list_posts(include_deleted=True) == []
        assert await channel_service.watermark(utils.get_peer_id(channel)) is None
    else:
        await observer.synchronize_history(channel)
        # Два чтения при сохранении и финальная сверка исходных сообщений.
        assert album_reads == [[2, 3]] * 3
        [post] = await post_service.list_posts()
        assert post.text == "Правка во время запроса"


async def test_full_queue_storage_failure_cancels_tasks_and_next_sync_can_run(
    make_observer, channel_service, channel, make_message, monkeypatch,
):
    client = FakeTelegram(channel, [make_message(i) for i in range(1, 21)])
    observer = make_observer(client)
    queue_filled = asyncio.Event()
    iter_messages = client.iter_messages

    async def tracked_history(*args, **kwargs):
        async for message in iter_messages(*args, **kwargs):
            if message.id == 7:
                queue_filled.set()
            yield message

    async def broken_storage(*_args, **_kwargs):
        await queue_filled.wait()
        raise ConnectionError("Запись поста прервана")

    client.iter_messages = tracked_history
    save = observer.post_service.save
    monkeypatch.setattr(observer.post_service, "save", broken_storage)
    with pytest.raises(ConnectionError, match="Запись поста прервана"):
        await asyncio.wait_for(observer.synchronize_history(channel), timeout=3)
    assert not any(task.get_name().startswith("history-") for task in asyncio.all_tasks())
    assert await channel_service.watermark(utils.get_peer_id(channel)) is None

    monkeypatch.setattr(observer.post_service, "save", save)
    result = await observer.synchronize_history(channel)
    assert result.posts_count == result.messages_count == 20


async def test_history_backfills_photo_urls_and_reuses_uploaded_objects(
    make_observer, photo_storage, post_service, message_service, channel_service,
    channel, make_message, make_photo_message,
):
    photos = [
        make_photo_message(3, grouped_id=123),
        make_photo_message(5, grouped_id=123, photo_id=9007199254740993),
    ]
    client = FakeTelegram(channel, [make_message(1), *photos])
    await make_observer(client).synchronize_history(channel)
    channel_id = utils.get_peer_id(channel)
    original = await post_service.get_for_message(channel_id, 3)
    assert all(photo.url is None for photo in original.photos)
    client.download_media.assert_not_awaited()

    async def download(photo, **_kwargs):
        # Во время сетевых операций доступны другие записи: транзакция альбома ещё не открыта.
        await channel_service.register(channel_id, channel.title, channel.username)
        return f"photo:{photo.id}".encode()

    client.download_media.side_effect = download
    observer = make_observer(client, photo_storage=photo_storage)
    async with asyncio.timeout(5):
        result = await observer.synchronize_history(channel)
        await observer.synchronize_history(channel)

    assert result.posts_count == 2 and result.messages_count == 3
    assert result.last_message_id == await channel_service.watermark(channel_id) == 5
    saved = await post_service.get_for_message(channel_id, 3)
    assert saved.id == original.id
    expected_urls = [
        f"https://photos.example.com/{channel_id}/{message.id}/{message.photo.id}.jpg"
        for message in photos
    ]
    assert [photo.url for photo in saved.photos] == expected_urls
    assert {
        item.message_id: [photo.url for photo in item.photos]
        for item in await message_service.list_messages()
    } == {1: [], 3: [expected_urls[0]], 5: [expected_urls[1]]}
    assert photo_storage.upload_photo.await_count == len(photo_storage.objects) == 2
    assert client.download_media.await_args_list == [
        call(message.photo, file=bytes, thumb="x") for message in photos
    ]


@pytest.mark.parametrize("method", ["synchronize_latest", "synchronize_history"])
async def test_rich_message_resync_recovers_empty_post_with_all_seven_photos(
    make_observer, photo_storage, post_service, message_service,
    channel, make_message, make_rich_message, method,
):
    await post_service.save(Post.from_messages([make_message(21, text="")], channel))
    channel_id = utils.get_peer_id(channel)
    original = await post_service.get_for_message(channel_id, 21)
    assert original.text == "" and original.photos == ()
    photo_ids = (105, 101, 107, 103, 102, 104, 9007199254740993)
    message = make_rich_message(21, text="Полный текст 🧥🔥", photo_ids=photo_ids)
    client = FakeTelegram(channel, [message])
    observer = make_observer(client, photo_storage=photo_storage)

    await getattr(observer, method)(channel)
    await getattr(observer, method)(channel)

    [saved] = await post_service.list_posts()
    assert saved.id == original.id
    assert saved.text == "Полный текст 🧥🔥"
    assert saved.message_ids == (21,) and saved.message_len == 1
    assert saved.source_url == "https://t.me/market_test/21"
    assert [(photo.message_id, photo.photo_id) for photo in saved.photos] == [
        (21, photo_id) for photo_id in photo_ids
    ]
    assert [photo.url for photo in saved.photos] == [
        f"https://photos.example.com/{channel_id}/21/{photo_id}.jpg" for photo_id in photo_ids
    ]
    [source] = await message_service.list_messages()
    assert source.text == saved.text
    assert tuple(photo.id for photo in source.photos) == photo_ids
    assert [photo.url for photo in source.photos] == [photo.url for photo in saved.photos]
    assert await post_service.counts(channel_id) == (1, 1)
    assert photo_storage.upload_photo.await_count == len(photo_storage.objects) == 7
    assert [args.args[0].id for args in client.download_media.await_args_list] == list(photo_ids)


async def test_failed_rich_upload_keeps_existing_post_until_complete_retry(
    make_observer, photo_storage, post_service, channel_service,
    channel, make_message, make_rich_message,
):
    await post_service.save(Post.from_messages([make_message(21, text="")], channel))
    channel_id = utils.get_peer_id(channel)
    original = await post_service.get_for_message(channel_id, 21)
    await channel_service.mark_synced(channel_id, 5)
    client = FakeTelegram(channel, [make_rich_message(21, photo_ids=(30, 10, 20))])
    observer = make_observer(client, photo_storage=photo_storage)
    upload = photo_storage.upload_photo.side_effect

    def interrupted_upload(key, content):
        if key == f"{channel_id}/21/10.jpg":
            raise ConnectionError("Загрузка rich_message прервана")
        upload(key, content)

    photo_storage.upload_photo.side_effect = interrupted_upload
    with pytest.raises(ConnectionError, match="rich_message прервана"):
        await observer.synchronize_history(channel)
    assert await post_service.get_for_message(channel_id, 21) == original
    assert await channel_service.watermark(channel_id) == 5
    assert set(photo_storage.objects) == {f"{channel_id}/21/30.jpg"}

    photo_storage.upload_photo.side_effect = upload
    result = await observer.synchronize_history(channel)
    saved = await post_service.get_for_message(channel_id, 21)
    assert saved.id == original.id and saved.text == "Куртка 🔥"
    assert len(saved.photos) == 3 and all(photo.url for photo in saved.photos)
    assert result.posts_count == result.messages_count == 1
    assert result.last_message_id == await channel_service.watermark(channel_id) == 21
    assert [args.args[0].id for args in client.download_media.await_args_list] == [30, 10, 10, 20]


async def test_live_rich_message_edit_uploads_new_photo_set_and_preserves_post_id(
    make_observer, photo_storage, post_service, message_service, channel, make_rich_message,
):
    client = FakeTelegram(channel, [make_rich_message(photo_ids=(10, 20))])
    await make_observer(client).synchronize_latest(channel)
    channel_id = utils.get_peer_id(channel)
    original = await post_service.get_for_message(channel_id, 1)
    observer = make_observer(client, photo_storage=photo_storage)
    edited = make_rich_message(
        text="Новые фото ✨", photo_ids=(20, 30), edit_date=channel.date + timedelta(hours=1),
    )
    await observer.on_update(types.UpdateEditChannelMessage(edited, pts=2, pts_count=1))
    saved = await post_service.get_for_message(channel_id, 1)
    assert saved.id == original.id and saved.text == "Новые фото ✨"
    assert [(photo.photo_id, photo.url) for photo in saved.photos] == [
        (20, f"https://photos.example.com/{channel_id}/1/20.jpg"),
        (30, f"https://photos.example.com/{channel_id}/1/30.jpg"),
    ]
    await observer.on_update(types.UpdateDeleteChannelMessages(
        channel_id=channel.id, messages=[1], pts=3, pts_count=1,
    ))
    deleted = await post_service.get_for_message(channel_id, 1)
    assert deleted.id == saved.id and deleted.deleted and deleted.photos == ()
    [source] = await message_service.list_messages(include_deleted=True)
    assert source.deleted and [photo.id for photo in source.photos] == [20, 30]


async def test_failed_album_upload_is_atomic_and_retry_reuses_completed_photos(
    make_observer, photo_storage, post_service, message_service, channel_service,
    channel, make_photo_message,
):
    client = FakeTelegram(channel, [
        make_photo_message(3, grouped_id=123), make_photo_message(5, grouped_id=123),
    ])
    channel_id = utils.get_peer_id(channel)
    await channel_service.mark_synced(channel_id, 1)
    observer = make_observer(client, photo_storage=photo_storage)
    upload = photo_storage.upload_photo.side_effect
    failed = False

    async def interrupted_upload(key, content):
        nonlocal failed
        if key == f"{channel_id}/5/105.jpg" and not failed:
            failed = True
            raise ConnectionError("Загрузка в S3 прервана")
        upload(key, content)

    photo_storage.upload_photo.side_effect = interrupted_upload
    with pytest.raises(ConnectionError, match="Загрузка в S3 прервана"):
        await observer.synchronize_history(channel)
    assert await post_service.list_posts(include_deleted=True) == []
    assert await message_service.list_messages(include_deleted=True) == []
    assert await channel_service.watermark(channel_id) == 1
    assert set(photo_storage.objects) == {f"{channel_id}/3/103.jpg"}
    assert not any(task.get_name().startswith("history-") for task in asyncio.all_tasks())

    result = await observer.synchronize_history(channel)
    assert result.posts_count == 1 and result.messages_count == 2
    assert result.last_message_id == await channel_service.watermark(channel_id) == 5
    [saved] = await post_service.list_posts()
    assert all(photo.url for photo in saved.photos)
    assert [args.args[0].id for args in client.download_media.await_args_list] == [103, 105, 105]


@pytest.mark.parametrize("content", [None, b"", "unexpected-file.jpg"])
async def test_invalid_photo_download_never_saves_a_url_or_checkpoint(
    make_observer, photo_storage, post_service, message_service, channel_service,
    channel, make_photo_message, content,
):
    client = FakeTelegram(channel, [make_photo_message()])
    client.download_media.side_effect = None
    client.download_media.return_value = content
    observer = make_observer(client, photo_storage=photo_storage)
    with pytest.raises(RuntimeError, match="Telegram не вернул фотографию"):
        await observer.synchronize_history(channel)
    photo_storage.upload_photo.assert_not_awaited()
    assert await post_service.list_posts(include_deleted=True) == []
    assert await message_service.list_messages(include_deleted=True) == []
    assert await channel_service.watermark(utils.get_peer_id(channel)) is None


async def test_live_photo_replacement_during_upload_reconciles_urls_and_keeps_post_id(
    make_observer, photo_storage, post_service, channel, make_photo_message,
):
    old = make_photo_message(photo_id=10)
    new = make_photo_message(
        photo_id=20, text="Новое фото", edit_date=channel.date + timedelta(hours=1),
    )
    client = FakeTelegram(channel, [old])
    await make_observer(client).synchronize_latest(channel)
    channel_id = utils.get_peer_id(channel)
    original = await post_service.get_for_message(channel_id, 1)
    observer = make_observer(client, photo_storage=photo_storage)

    async def raced_download(photo, **_kwargs):
        if photo.id == 10:
            client.messages[1] = new
            await observer.on_update(types.UpdateEditChannelMessage(new, pts=2, pts_count=1))
        return f"photo:{photo.id}".encode()

    client.download_media.side_effect = raced_download
    async with asyncio.timeout(5):
        result = await observer.synchronize_latest(channel)
    saved = await post_service.get_for_message(channel_id, 1)
    assert saved.id == original.id
    assert saved.text == result.text == "Новое фото"
    assert saved.photos == result.photos
    assert saved.photos[0].photo_id == 20
    assert saved.photos[0].url == f"https://photos.example.com/{channel_id}/1/20.jpg"
    assert photo_storage.objects == {
        f"{channel_id}/1/10.jpg": b"photo:10", f"{channel_id}/1/20.jpg": b"photo:20",
    }


@pytest.mark.parametrize("variant", ["animated_photo", "web_preview"])
async def test_real_telethon_download_selects_jpeg_even_when_video_is_available(
    make_observer, photo_storage, channel, make_photo_message, variant,
):
    message = make_photo_message()
    photo = message.photo
    content = b"\xff\xd8jpeg\xff\xd9"
    photo.sizes = [
        types.PhotoCachedSize(type="s", w=64, h=48, bytes=b"thumbnail"),
        types.PhotoCachedSize(type="x", w=1280, h=960, bytes=content),
    ]
    if variant == "animated_photo":
        photo.video_sizes = [types.VideoSize(type="v", w=1280, h=960, size=100000)]
    else:
        message.media = types.MessageMediaWebPage(webpage=types.WebPage(
            id=1, url="https://example.com", display_url="example.com", hash=0, photo=photo,
            document=types.Document(
                id=2, access_hash=42, file_reference=b"ref", date=channel.date,
                mime_type="video/mp4", size=100000, dc_id=2, attributes=[],
            ),
        ))
    telegram = TelegramClient(None, 123, "a" * 32)
    telegram.download_file = AsyncMock(side_effect=AssertionError("Выбрано видео вместо JPEG"))
    client = FakeTelegram(channel, [message])
    client.download_media = AsyncMock(wraps=telegram.download_media)
    result = await make_observer(client, photo_storage=photo_storage).synchronize_latest(channel)
    key = f"{utils.get_peer_id(channel)}/1/101.jpg"
    assert photo_storage.objects == {key: content}
    assert result.photos[0].url == f"https://photos.example.com/{key}"
    telegram.download_file.assert_not_awaited()


async def test_cancelling_history_stops_reader_and_writer_without_advancing_checkpoint(
    make_observer, channel_service, channel, make_message, monkeypatch,
):
    observer = make_observer(FakeTelegram(channel, [make_message(i) for i in range(1, 21)]))
    saving = asyncio.Event()

    async def wait_for_storage(*_args, **_kwargs):
        saving.set()
        await asyncio.Future()

    monkeypatch.setattr(observer.post_service, "save", wait_for_storage)
    task = asyncio.create_task(observer.synchronize_history(channel))
    try:
        await asyncio.wait_for(saving.wait(), timeout=3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not any(task.get_name().startswith("history-") for task in asyncio.all_tasks())
    assert await channel_service.watermark(utils.get_peer_id(channel)) is None


async def test_history_flood_wait_resumes_inside_album(
    make_observer, post_service, channel, make_message, monkeypatch,
):
    client = FakeTelegram(channel, [
        make_message(2, "Первая подпись", grouped_id=123),
        make_message(3, "Вторая подпись", grouped_id=123),
    ])
    iter_messages = client.iter_messages
    offsets = []

    async def interrupted_history(*args, **kwargs):
        offsets.append(kwargs["min_id"])
        async for message in iter_messages(*args, **kwargs):
            yield message
            if len(offsets) == 1:
                raise errors.FloodWaitError(request=None, capture=5)

    client.iter_messages = interrupted_history
    sleep = AsyncMock()
    monkeypatch.setattr("tg_market.telegram.observer.asyncio.sleep", sleep)
    result = await make_observer(client).synchronize_history(channel)
    assert offsets == [0, 2, 3]
    sleep.assert_awaited_once_with(5)
    assert result.posts_count == 1
    [post] = await post_service.list_posts()
    assert post.message_ids == (2, 3)
    assert post.text == "Первая подпись\n\nВторая подпись"


@pytest.mark.parametrize("ids", [(3, 2), (3, 3)])
async def test_out_of_order_history_does_not_advance_checkpoint(
    make_observer, channel_service, channel, make_message, ids,
):
    client = FakeTelegram(channel)

    async def invalid_history(*_args, **_kwargs):
        for message_id in ids:
            yield make_message(message_id, grouped_id=123)

    client.iter_messages = invalid_history
    with pytest.raises(RuntimeError, match="порядка ID"):
        await make_observer(client).synchronize_history(channel)
    assert await channel_service.watermark(utils.get_peer_id(channel)) is None


async def test_history_admits_only_photo_listings_before_upload_and_advances_past_skipped_posts(
    make_filtered_observer, post_service, message_service, channel_service, photo_storage,
    channel, make_message, make_photo_message,
):
    preview = make_photo_message(11)
    preview.media = types.MessageMediaWebPage(webpage=types.WebPage(
        id=1, url="https://example.com", display_url="example.com", hash=0, photo=preview.photo,
    ))
    client = FakeTelegram(channel, [
        make_message(1),
        make_photo_message(2, text="Куртка без цены"),
        make_photo_message(3, text="80 €, писать @seller"),
        make_photo_message(4, text="Реклама магазина: куртки по 2500 ₽"),
        make_photo_message(5, text="Куртка", grouped_id=123),
        make_photo_message(7, text="Размер L, 2500 ₽", grouped_id=123),
        make_photo_message(8, text="Новое поступление!", grouped_id=456),
        make_photo_message(9, text="", grouped_id=456),
        make_photo_message(10, text="Ноутбук 40 000 ₽"),
        preview,
        make_message(12, "Завтра магазин закрыт"),
    ])
    observer = make_filtered_observer(client, photo_storage=photo_storage)
    result = await observer.synchronize_history(channel)
    assert (result.posts_count, result.messages_count, result.last_message_id) == (2, 3, 12)
    assert await message_service.active_ids(result.channel_id) == [3, 5, 7]
    assert {key for key in photo_storage.objects} == {
        f"{result.channel_id}/{message_id}/{100 + message_id}.jpg" for message_id in (3, 5, 7)
    }
    posts = await post_service.list_posts()
    await observer.synchronize_history(channel)
    await make_filtered_observer(client, photo_storage=photo_storage).synchronize_registered()
    assert await post_service.list_posts() == posts
    assert await channel_service.watermark(result.channel_id) == 12
    assert photo_storage.upload_photo.await_count == 3


@pytest.mark.parametrize("caption_id", [3, 5, 7])
async def test_live_album_reads_all_members_even_when_event_has_no_caption(
    make_filtered_observer, post_service, photo_storage, channel, make_photo_message, caption_id,
):
    messages = [make_photo_message(
        message_id, text="Куртка 2500 ₽" if message_id == caption_id else "", grouped_id=123,
    ) for message_id in (3, 5, 7)]
    client = FakeTelegram(channel, messages)
    observer = make_filtered_observer(client, photo_storage=photo_storage)
    await observer.on_update(types.UpdateNewChannelMessage(messages[1], pts=10, pts_count=1))
    [post] = await post_service.list_posts()
    assert post.message_ids == (3, 5, 7)
    assert post.text == "Куртка 2500 ₽"
    assert len(post.photos) == 3 and all(photo.url for photo in post.photos)


@pytest.mark.parametrize("restart", [False, True])
async def test_late_caption_recovers_previously_skipped_album_members(
    make_filtered_observer, post_service, message_service, channel_service, photo_storage,
    channel, make_photo_message, restart,
):
    first = make_photo_message(2, text="", grouped_id=123)
    client = FakeTelegram(channel, [first])
    observer = make_filtered_observer(client, photo_storage=photo_storage)
    if restart:
        result = await observer.synchronize_history(channel)
        assert result.last_message_id == 2 and result.posts_count == 0
    else:
        await observer.on_update(types.UpdateNewChannelMessage(first, pts=1, pts_count=1))
    assert await post_service.list_posts(include_deleted=True) == []
    assert await message_service.list_messages(include_deleted=True) == []
    photo_storage.upload_photo.assert_not_awaited()

    last = make_photo_message(5, text="Куртка, цена 2500", grouped_id=123)
    client.messages[5] = last
    if restart:
        await make_filtered_observer(client, photo_storage=photo_storage).synchronize_registered()
        assert await channel_service.watermark(utils.get_peer_id(channel)) == 5
    else:
        await observer.on_update(types.UpdateNewChannelMessage(last, pts=2, pts_count=1))
    [post] = await post_service.list_posts()
    assert post.message_ids == (2, 5) and len(post.photos) == 2
    assert all(photo.url for photo in post.photos)


async def test_live_price_edit_admits_skipped_post_and_known_sold_edit_keeps_identity(
    make_filtered_observer, post_service, message_service, photo_storage,
    channel, make_photo_message,
):
    original = make_photo_message(text="Куртка, цену уточняйте")
    client = FakeTelegram(channel, [original])
    observer = make_filtered_observer(client, photo_storage=photo_storage)
    await observer.on_update(types.UpdateNewChannelMessage(original, pts=1, pts_count=1))
    assert await message_service.list_messages(include_deleted=True) == []
    photo_storage.upload_photo.assert_not_awaited()
    edited = make_photo_message(text="Куртка 2500 ₽", edit_date=channel.date + timedelta(hours=1))
    client.messages[1] = edited
    await observer.on_update(types.UpdateEditChannelMessage(edited, pts=2, pts_count=1))
    [post] = await post_service.list_posts()
    sold = make_photo_message(text="Продано", edit_date=channel.date + timedelta(hours=2))
    client.messages[1] = sold
    await observer.on_update(types.UpdateEditChannelMessage(sold, pts=3, pts_count=1))
    [updated] = await post_service.list_posts()
    assert updated.id == post.id and updated.text == "Продано"
    await observer.on_update(types.UpdateDeleteChannelMessages(
        channel_id=channel.id, messages=[1], pts=4, pts_count=1,
    ))
    assert await post_service.list_posts() == []
    [deleted] = await post_service.list_posts(include_deleted=True)
    assert deleted.id == post.id and deleted.deleted


async def test_stale_live_listing_cannot_admit_current_advertisement(
    make_filtered_observer, post_service, message_service, photo_storage,
    channel, make_photo_message,
):
    old = make_photo_message()
    current = make_photo_message(
        text="Подписывайтесь на наш канал! Куртки 2500 ₽",
        edit_date=channel.date + timedelta(hours=1),
    )
    client = FakeTelegram(channel, [current])
    observer = make_filtered_observer(client, photo_storage=photo_storage)
    await observer.on_update(types.UpdateEditChannelMessage(current, pts=2, pts_count=1))
    await observer.on_update(types.UpdateNewChannelMessage(old, pts=1, pts_count=1))
    assert await post_service.list_posts(include_deleted=True) == []
    assert await message_service.list_messages(include_deleted=True) == []
    photo_storage.upload_photo.assert_not_awaited()


async def test_history_keeps_pricing_sources_without_creating_products_or_uploading_their_media(
    make_filtered_observer, post_service, message_service, photo_storage,
    channel, make_message, make_photo_message,
):
    client = FakeTelegram(channel, [
        make_photo_message(1, text="Куртка 100 €"),
        make_message(2, "Теперь 80", date=channel.date + timedelta(hours=1),
                     reply_to=types.MessageReplyHeader(reply_to_msg_id=1)),
        make_photo_message(3, text="На всё скидка 10%", date=channel.date + timedelta(hours=2)),
        make_message(4, "Доставка по пятницам"),
    ])
    observer = make_filtered_observer(client, photo_storage=photo_storage)
    result = await observer.synchronize_history(channel)
    assert (result.posts_count, result.messages_count, result.last_message_id) == (1, 1, 4)
    assert await message_service.active_ids(result.channel_id) == [1, 2, 3]
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "7200"
    assert post.text == "Куртка 100 €" and post.message_ids == (1,)
    client.download_media.assert_awaited_once()
    assert set(photo_storage.objects) == {f"{result.channel_id}/1/101.jpg"}
    await make_filtered_observer(client, photo_storage=photo_storage).synchronize_registered()
    assert await post_service.list_posts() == [post]
    assert len(await post_service.list_pricing_events(result.channel_id)) == 2


@pytest.mark.parametrize("mode", ["live", "latest", "limited_history"])
async def test_price_reply_fetches_original_album_outside_history_window(
    make_filtered_observer, post_service, channel, make_photo_message, make_message, mode,
):
    reply = make_message(100, "Теперь 60 €", date=channel.date + timedelta(hours=1),
                         reply_to=types.MessageReplyHeader(reply_to_msg_id=2))
    client = FakeTelegram(channel, [
        make_photo_message(1, text="Куртка 80 €", grouped_id=123),
        make_photo_message(2, text="", grouped_id=123), reply,
    ])
    observer = make_filtered_observer(client)
    if mode == "live":
        await observer.on_update(types.UpdateNewChannelMessage(reply, pts=10, pts_count=1))
    elif mode == "latest":
        assert await observer.synchronize_latest(channel) is None
    else:
        await observer.synchronize(channel, initial_limit=1)
    [post] = await post_service.list_posts()
    assert post.message_ids == (1, 2)
    assert post.pricing.base_price.amount_minor == "8000"
    assert post.pricing.effective_price.amount_minor == "6000"
    assert post.pricing.price_source.message_id == 100


async def test_live_price_album_is_one_event_and_known_sources_are_reconciled_after_restart(
    make_filtered_observer, post_service, photo_storage, channel, make_photo_message, make_message,
):
    replies = [
        make_photo_message(2, text="Теперь", grouped_id=456,
                           date=channel.date + timedelta(hours=1),
                           reply_to=types.MessageReplyHeader(reply_to_msg_id=1)),
        make_photo_message(3, text="60 €", grouped_id=456,
                           date=channel.date + timedelta(hours=1)),
    ]
    client = FakeTelegram(channel, [make_photo_message(1, text="Куртка 80 €"), *replies])
    observer = make_filtered_observer(client, photo_storage=photo_storage)
    await observer.on_update(types.UpdateNewChannelMessage(replies[1], pts=10, pts_count=1))
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "6000"
    assert len(await post_service.list_pricing_events(post.channel_id)) == 1
    client.download_media.assert_awaited_once()
    # Удаления ответа во время простоя обнаруживаются сверкой сохранённых source IDs.
    del client.messages[2]
    del client.messages[3]
    await make_filtered_observer(client).synchronize_history(channel, resume=True)
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "8000"
    [event] = await post_service.list_pricing_events(post.channel_id)
    assert not event.active


async def test_live_discount_edit_and_delete_revoke_effect_without_creating_a_listing(
    make_filtered_observer, post_service, channel, make_photo_message, make_message,
):
    promotion = make_message(2, "На всё скидка 20%", date=channel.date + timedelta(hours=1))
    client = FakeTelegram(channel, [make_photo_message(1, text="Куртка 100 €"), promotion])
    observer = make_filtered_observer(client)
    await observer.synchronize_history(channel)
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "8000"
    updated = make_message(2, "На всё скидка 30%", date=promotion.date,
                           edit_date=channel.date + timedelta(hours=2))
    client.messages[2] = updated
    await observer.on_update(types.UpdateEditChannelMessage(updated, pts=10, pts_count=1))
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "7000"
    del client.messages[2]
    await observer.on_update(types.UpdateDeleteChannelMessages(
        channel_id=channel.id, messages=[2], pts=11, pts_count=1,
    ))
    # Старое событие проверяется по текущему Telegram и не восстанавливает акцию.
    await observer.on_update(types.UpdateNewChannelMessage(promotion, pts=1, pts_count=1))
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "10000"
    assert post.pricing.discount is None


@pytest.mark.parametrize("mode", ["history", "live"])
async def test_numbered_album_cards_survive_restart_and_missed_shared_caption_edit(
    make_filtered_observer, post_service, photo_storage, channel, make_photo_message, mode,
):
    text = "1) Куртка L, 100 €\n2) Брюки M, 60 €"
    messages = [make_photo_message(
        message_id, text=text if message_id == 2 else "", grouped_id=123,
    ) for message_id in (1, 2, 3, 4)]
    client = FakeTelegram(channel, messages)
    observer = make_filtered_observer(client, photo_storage=photo_storage)
    if mode == "history":
        result = await observer.synchronize_history(channel)
        assert (result.posts_count, result.messages_count) == (2, 4)
    else:
        await observer.on_update(types.UpdateNewChannelMessage(messages[2], pts=10, pts_count=1))
    before = {card.item_number: card for card in await post_service.list_posts()}
    assert len(before) == 2 and all(len(card.photos) == 2 for card in before.values())
    assert all(photo.url for card in before.values() for photo in card.photos)
    client.download_media.assert_has_awaits([
        call(message.photo, file=bytes, thumb="x") for message in messages
    ])

    del client.messages[1]
    client.messages[2] = make_photo_message(
        2, text="1) Брюки M, 50 €", grouped_id=123,
        edit_date=channel.date + timedelta(hours=1),
    )
    restarted = make_filtered_observer(client, photo_storage=photo_storage)
    await restarted.synchronize_registered()
    [survivor] = await post_service.list_posts()
    assert survivor.id == before[2].id and survivor.item_number == 1
    assert survivor.photos == before[2].photos
    assert survivor.pricing.effective_price.amount_minor == "5000"
    removed = await post_service.get_by_id(before[1].id)
    assert removed.deleted and removed.data.processing.status == "skipped"
    source = await post_service.get_by_id(survivor.parent_id)
    assert source.source_url == survivor.source_url == removed.source_url
    assert source.source_url.endswith("/2")
    assert {card.id for card in source.items} == {card.id for card in before.values()}
    result = await restarted.synchronize_history(channel)
    assert (result.posts_count, result.messages_count) == (1, 3)
    assert await post_service.list_posts() == [survivor]
    assert photo_storage.upload_photo.await_count == 4
