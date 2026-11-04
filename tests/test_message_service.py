import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from telethon import utils

from tg_market.db.models import Event
from tg_market.services import MessageService
from tg_market.telegram.records import deletion, snapshot, utcnow


async def test_journal_is_idempotent_and_edit_order_is_monotonic(
    message_service, database, channel, make_message,
):
    first = snapshot(make_message(), channel, origin="live_new", pts=10)
    assert (await message_service.ingest(first)).applied
    assert (await message_service.ingest(first)).reason == "duplicate"
    edited = snapshot(make_message(text="Теперь 60 € @seller"), channel, origin="live_edit", pts=12)
    assert (await message_service.ingest(edited)).applied
    old = snapshot(make_message(text="Старая версия"), channel, origin="live_edit", pts=11)
    assert (await message_service.ingest(old)).reason == "older_pts"
    rows = await message_service.list_messages()
    assert rows[0]["message"]["text"] == "Теперь 60 € @seller"
    assert rows[0]["revision"] == 2
    async with database.session() as session:
        journal = {event.id: (event.applied, event.reason)
                   for event in await session.scalars(select(Event))}
        assert journal == {
            first.key: (True, "created"),
            edited.key: (True, "updated"),
            old.key: (False, "older_pts"),
        }


async def test_deletion_is_peer_scoped_and_prevents_resurrection(
    message_service, channel_service, channel, make_message,
):
    primary = utils.get_peer_id(channel)
    secondary = -1000000000444
    await channel_service.register(secondary, "Другой канал", None)
    first = snapshot(make_message(), channel, origin="live_new", pts=1)
    await message_service.ingest(replace(first, channel_id=secondary))
    await message_service.ingest(deletion(primary, 1, origin="live_delete", pts=3))
    assert (await message_service.ingest(first)).reason == "tombstone"
    assert len(await message_service.list_messages()) == 1
    rows = await message_service.list_messages(channel_id=primary, include_deleted=True)
    assert rows[0]["deleted"] and rows[0]["message"] is None


async def test_read_race_can_be_retried(message_service, channel, make_message):
    now = utcnow()
    live = replace(
        snapshot(make_message(text="Live"), channel, origin="live_new", pts=2),
        observed_at=now + timedelta(seconds=2),
    )
    await message_service.ingest(live)
    read = replace(
        snapshot(make_message(text="Canonical"), channel, origin="reconcile", read_started_at=now),
        observed_at=now + timedelta(seconds=3),
    )
    assert (await message_service.ingest(read)).needs_reconcile
    assert (await message_service.list_messages())[0]["message"]["text"] == "Live"
    retry = replace(
        read, read_started_at=now + timedelta(seconds=4), observed_at=now + timedelta(seconds=5)
    )
    assert (await message_service.ingest(retry)).applied
    assert (await message_service.list_messages())[0]["message"]["text"] == "Canonical"


async def test_canonical_read_fences_queued_same_second_edits(
    message_service, channel, make_message,
):
    await message_service.ingest(snapshot(make_message(), channel, origin="live_new", pts=10))
    canonical = snapshot(make_message(), channel, origin="reconcile", read_started_at=utcnow())
    assert (await message_service.ingest(canonical)).reason == "unchanged"
    queued = snapshot(make_message(text="Queued old text"), channel, origin="live_edit", pts=11)
    result = await message_service.ingest(queued)
    assert result.needs_reconcile
    assert (await message_service.list_messages())[0]["revision"] == 1
    assert (await message_service.list_messages())[0]["message"]["text"] == make_message().message


async def test_view_refresh_does_not_create_a_content_revision(
    message_service, channel, make_message,
):
    await message_service.ingest(snapshot(
        make_message(views=10), channel, origin="live_new", pts=10,
    ))
    result = await message_service.ingest(snapshot(
        make_message(views=20), channel, origin="reconcile", read_started_at=utcnow()
    ))
    assert result.reason == "refreshed"
    assert (await message_service.list_messages())[0]["revision"] == 1
    assert (await message_service.list_messages())[0]["message"]["views"] == 20


async def test_older_snapshot_cannot_replace_newer_edit(message_service, channel, make_message):
    edited = make_message(text="New", edit_date=channel.date + timedelta(hours=1))
    await message_service.ingest(snapshot(edited, channel, origin="live_edit", pts=20))
    old = snapshot(make_message(), channel, origin="history", read_started_at=utcnow())
    assert (await message_service.ingest(old)).reason == "older_source"
    assert (await message_service.list_messages())[0]["message"]["text"] == "New"


async def test_failed_write_rolls_back_journal_and_snapshot(
    message_service, database, channel, make_message,
):
    unknown = replace(
        snapshot(make_message(), channel, origin="live_new"), channel_id=-1000000000999
    )
    with pytest.raises(IntegrityError):
        await message_service.ingest(unknown)
    assert await message_service.list_messages(include_deleted=True) == []
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Event)) == 0


async def test_failure_after_flush_rolls_back_both_repositories(
    message_service, database, channel, make_message, monkeypatch,
):
    await message_service.ingest(snapshot(make_message(), channel, origin="live_new", pts=1))

    ingest = message_service.ingest_in_session

    async def fail_after_flush(session, item):
        await ingest(session, item)
        await session.flush()
        raise RuntimeError("Failed after flushing the event and snapshot")

    monkeypatch.setattr(message_service, "ingest_in_session", fail_after_flush)
    edited = snapshot(make_message(text="Changed"), channel, origin="live_edit", pts=2)
    with pytest.raises(RuntimeError, match="after flushing"):
        await message_service.ingest(edited)

    rows = await message_service.list_messages()
    assert rows[0]["revision"] == 1
    assert rows[0]["message"]["text"] == make_message().message
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Event)) == 1


async def test_services_share_write_serialization(
    message_service, database, channel, make_message,
):
    second_service = MessageService(database)
    await asyncio.gather(
        message_service.ingest(snapshot(make_message(), channel, origin="live_new", pts=1)),
        second_service.ingest(deletion(
            utils.get_peer_id(channel), 1, origin="live_delete", pts=2,
        )),
    )
    rows = await message_service.list_messages(include_deleted=True)
    assert len(rows) == 1
    assert rows[0]["deleted"]
    assert await message_service.active_ids(utils.get_peer_id(channel)) == []
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Event)) == 2
