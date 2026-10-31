import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from telethon import errors, types, utils

from tg_market.telegram.observer import Observer, telegram_call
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


async def test_restart_recovers_whole_gap_and_rechecks_old_posts(store, channel, make_message):
    client = FakeTelegram(channel, [make_message(i) for i in range(1, 6)])
    observer = Observer(client, store, [channel])
    channel_id = utils.get_peer_id(channel)
    await observer.synchronize(channel, initial_limit=2)
    assert await store.message_ids(channel_id) == [4, 5]
    assert await store.watermark(channel_id) == 5

    client.messages.update({i: make_message(i) for i in range(6, 241)})
    client.messages[4] = make_message(4, "Теперь 60 €", edit_date=channel.date + timedelta(hours=1))
    del client.messages[5]
    restarted = Observer(client, store, [channel])
    await restarted.on_update(
        types.UpdateNewChannelMessage(client.messages[240], pts=240, pts_count=1)
    )
    assert await store.watermark(channel_id) == 5
    await restarted.synchronize(channel, initial_limit=2)

    assert await store.message_ids(channel_id) == [4, *range(6, 241)]
    assert await store.watermark(channel_id) == 240
    rows = {int(row["message_id"]): row for row in await store.messages(
        limit=300, include_deleted=True
    )}
    assert rows[5]["deleted"]
    assert rows[4]["message"]["parsed"]["price_candidates"][0]["amount_minor"] == "6000"


async def test_interrupted_scan_keeps_watermark(store, channel, make_message, monkeypatch):
    client = FakeTelegram(channel, [make_message(i) for i in range(3, 221)])
    observer = Observer(client, store, [channel])
    channel_id = utils.get_peer_id(channel)
    await store.mark_synced(channel_id, 2)
    original = client.get_messages

    async def interrupt(*args, **kwargs):
        if kwargs.get("offset_id"):
            raise ConnectionError("Disconnected during pagination")
        return await original(*args, **kwargs)

    monkeypatch.setattr(client, "get_messages", interrupt)
    with pytest.raises(ConnectionError):
        await observer.synchronize(channel, initial_limit=2)
    assert await store.watermark(channel_id) == 2
    monkeypatch.setattr(client, "get_messages", original)
    await observer.synchronize(channel, initial_limit=2)
    assert await store.message_ids(channel_id) == list(range(3, 221))
    assert await store.watermark(channel_id) == 220


async def test_peerless_delete_cannot_delete_channel_messages(store, channel, make_message):
    observer = Observer(FakeTelegram(channel), store, [channel])
    await observer.on_update(types.UpdateNewChannelMessage(make_message(), pts=1, pts_count=1))
    await observer.on_update(types.UpdateDeleteMessages(messages=[1], pts=2, pts_count=1))
    await observer.on_update(types.UpdateDeleteChannelMessages(
        channel_id=999, messages=[1], pts=2, pts_count=1
    ))
    assert len(await store.messages()) == 1
    await observer.on_update(types.UpdateDeleteChannelMessages(
        channel_id=channel.id, messages=[1], pts=3, pts_count=1
    ))
    assert await store.messages() == []
    assert (await store.messages(include_deleted=True))[0]["deleted"]


@pytest.mark.parametrize("failure", ["wrong_id", "incomplete", "access"])
async def test_invalid_reconcile_response_never_becomes_deletion(
    store, channel, make_message, failure
):
    client = FakeTelegram(channel)
    observer = Observer(client, store, [channel])
    for message_id in (1, 2):
        await store.save(snapshot(make_message(message_id), channel, origin="live_new", pts=1))
    if failure == "access":
        client.get_messages = AsyncMock(side_effect=errors.ChannelPrivateError(request=None))
    else:
        response = [None, make_message(99)] if failure == "wrong_id" else [None]
        client.get_messages = AsyncMock(return_value=response)
    with pytest.raises((RuntimeError, errors.ChannelPrivateError)):
        await observer.reconcile_ids(channel, [1, 2])
    assert len(await store.messages()) == 2


async def test_reconcile_retries_when_live_edit_arrives_during_read(store, channel, make_message):
    original = make_message()
    edited = make_message(text="Продано", edit_date=channel.date + timedelta(hours=1))
    client = FakeTelegram(channel)
    observer = Observer(client, store, [channel])
    await store.save(snapshot(original, channel, origin="live_new", pts=1))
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
    assert (await store.messages())[0]["message"]["parsed"]["availability_signal"] == "sold"


async def test_callback_storage_failure_stops_observer(store, channel, make_message, monkeypatch):
    client = FakeTelegram(channel)
    observer = Observer(client, store, [channel])
    watcher = asyncio.create_task(observer.run(initial_limit=0, reconcile_interval=0))
    try:
        await asyncio.wait_for(client.running.wait(), timeout=3)
        monkeypatch.setattr(store, "save", AsyncMock(side_effect=RuntimeError("Storage failed")))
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
