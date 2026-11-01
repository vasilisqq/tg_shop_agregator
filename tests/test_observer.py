import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from telethon import errors, types, utils

from tg_market.db.models import Event
from tg_market.telegram.observer import Observer, telegram_call
from tg_market.telegram.post import Post
from tg_market.telegram.records import snapshot


class FakeTelegram:
    def __init__(self, channel, messages=()):
        self.channel = channel
        self.messages = {message.id: message for message in messages}
        self.handler = None
        self.running = asyncio.Event()
        self.stopped = False

    async def get_entity(self, _channel):
        return self.channel

    async def get_messages(self, _channel, *, ids=None, limit=100, min_id=0, max_id=0, offset_id=0):
        if ids is not None:
            return [self.messages.get(message_id) for message_id in ids]
        return [
            message for message_id, message in sorted(self.messages.items(), reverse=True)
            if message_id > min_id
            and (not max_id or message_id < max_id)
            and (not offset_id or message_id < offset_id)
        ][:limit]

    def add_event_handler(self, callback, _builder):
        self.handler = callback

    def remove_event_handler(self, _callback, _builder):
        self.handler = None

    async def set_receive_updates(self, _value):
        assert self.handler is not None

    async def catch_up(self):
        pass

    async def run_until_disconnected(self):
        self.running.set()
        try:
            await asyncio.Future()
        finally:
            self.stopped = True


@pytest.fixture
def make_observer(channel, channel_service, message_service):
    def factory(client):
        return Observer(
            client, [channel], channel_service=channel_service, message_service=message_service,
        )
    return factory


@pytest.mark.parametrize("watermark", [None, 2])
async def test_latest_read_saves_one_parsed_post_and_preserves_history_checkpoint(
    make_observer, message_service, channel_service, database, channel, make_message, watermark,
):
    channel_id = utils.get_peer_id(channel)
    if watermark is not None:
        await channel_service.mark_synced(channel_id, watermark)
    client = FakeTelegram(channel, [make_message(message_id) for message_id in range(3, 6)])
    observer = make_observer(client)

    post = await observer.synchronize_latest(channel)
    await observer.synchronize_latest(channel)

    assert isinstance(post, Post)
    assert post.channel_id == channel_id
    assert post.grouped_id is None
    assert post.message_ids == (5,)
    assert post.text == "Куртка 2 500 ₽ @seller"
    assert post.photos == ()
    rows = await message_service.list_messages()
    assert [row["message_id"] for row in rows] == ["5"]
    assert rows[0]["revision"] == 1
    assert rows[0]["message"]["parsed"]["contact_candidates"] == ["@seller"]
    assert await channel_service.watermark(channel_id) == watermark
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Event)) == 1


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
    assert [row["message_id"] for row in rows] == ["2"]


async def test_empty_latest_read_preserves_saved_posts(
    make_observer, message_service, channel, make_message,
):
    await message_service.ingest(snapshot(make_message(), channel, origin="live_new", pts=1))
    observer = make_observer(FakeTelegram(channel))

    assert await observer.synchronize_latest(channel) is None

    rows = await message_service.list_messages()
    assert [row["message_id"] for row in rows] == ["1"]
    assert rows[0]["revision"] == 1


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
        return (await get_messages(*args, **kwargs))[:2]

    # Короткие страницы и пропуски ID не должны обрезать альбом.
    client.get_messages = short_page
    observer = make_observer(client)
    channel_id = utils.get_peer_id(channel)
    await channel_service.mark_synced(channel_id, 2)

    post = await observer.synchronize_latest(channel)
    await observer.synchronize_latest(channel)

    assert isinstance(post, Post)
    assert post.grouped_id == grouped_id
    assert post.message_ids == (3, 5, 7)
    assert post.text == (caption if caption_id is not None else "")
    assert [(photo.message_id, photo.photo_id) for photo in post.photos] == [
        (3, 103), (5, 105), (7, 107),
    ]
    assert all(photo.url is None for photo in post.photos)
    assert post.source_url == f"https://t.me/{channel.username}/3"
    rows = await message_service.list_messages()
    assert {int(row["message_id"]) for row in rows} == {3, 5, 7}
    for row in rows:
        message_id = int(row["message_id"])
        payload = row["message"]
        assert row["revision"] == 1
        assert payload["grouped_id"] == str(grouped_id)
        assert payload["media"]["kind"] == "photo"
        assert payload["media"]["id"] == str(100 + message_id)
        assert payload["text"] == (caption if message_id == caption_id else "")
        if message_id == caption_id:
            assert payload["parsed"]["contact_candidates"] == ["@seller"]
            assert payload["parsed"]["price_candidates"][0]["amount_minor"] == "250000"
        else:
            assert payload["parsed"]["contact_candidates"] == []
            assert payload["parsed"]["price_candidates"] == []
    assert await channel_service.watermark(channel_id) == 2
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Event)) == 3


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
    rows = {int(row["message_id"]): row for row in await message_service.list_messages(
        limit=300, include_deleted=True
    )}
    assert rows[5]["deleted"]
    assert rows[4]["message"]["parsed"]["price_candidates"][0]["amount_minor"] == "6000"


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
    assert (await message_service.list_messages(include_deleted=True))[0]["deleted"]


@pytest.mark.parametrize("failure", ["wrong_id", "incomplete", "access"])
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
        response = [None, make_message(99)] if failure == "wrong_id" else [None]
        client.get_messages = AsyncMock(return_value=response)
    with pytest.raises((RuntimeError, errors.ChannelPrivateError)):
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
    assert rows[0]["message"]["parsed"]["availability_signal"] == "sold"


async def test_callback_storage_failure_stops_observer(
    make_observer, message_service, channel, make_message, monkeypatch,
):
    client = FakeTelegram(channel)
    observer = make_observer(client)
    watcher = asyncio.create_task(observer.run(initial_limit=0, reconcile_interval=0))
    try:
        await asyncio.wait_for(client.running.wait(), timeout=3)
        monkeypatch.setattr(
            message_service, "ingest", AsyncMock(side_effect=RuntimeError("Storage failed")),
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
