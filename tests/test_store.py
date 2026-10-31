import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from telethon import utils

from tg_market.db.models import Base, Event
from tg_market.db.store import migrate
from tg_market.telegram.records import deletion, snapshot, utcnow


async def test_journal_is_idempotent_and_edit_order_is_monotonic(store, channel, make_message):
    first = snapshot(make_message(), channel, origin="live_new", pts=10)
    assert (await store.save(first)).applied
    assert (await store.save(first)).reason == "duplicate"
    edited = snapshot(make_message(text="Теперь 60 € @seller"), channel, origin="live_edit", pts=12)
    assert (await store.save(edited)).applied
    old = snapshot(make_message(text="Старая версия"), channel, origin="live_edit", pts=11)
    assert (await store.save(old)).reason == "older_pts"
    rows = await store.messages()
    assert rows[0]["message"]["text"] == "Теперь 60 € @seller"
    assert rows[0]["revision"] == 2
    async with store.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Event)) == 3


async def test_deletion_is_peer_scoped_and_prevents_resurrection(store, channel, make_message):
    primary = utils.get_peer_id(channel)
    secondary = -1000000000444
    await store.save_channel(secondary, "Другой канал", None)
    first = snapshot(make_message(), channel, origin="live_new", pts=1)
    await store.save(replace(first, channel_id=secondary))
    await store.save(deletion(primary, 1, origin="live_delete", pts=3))
    assert (await store.save(first)).reason == "tombstone"
    assert len(await store.messages()) == 1
    rows = await store.messages(channel_id=primary, include_deleted=True)
    assert rows[0]["deleted"] and rows[0]["message"] is None


async def test_read_race_can_be_retried(store, channel, make_message):
    now = utcnow()
    live = replace(
        snapshot(make_message(text="Live"), channel, origin="live_new", pts=2),
        observed_at=now + timedelta(seconds=2),
    )
    await store.save(live)
    read = replace(
        snapshot(make_message(text="Canonical"), channel, origin="reconcile", read_started_at=now),
        observed_at=now + timedelta(seconds=3),
    )
    assert (await store.save(read)).needs_reconcile
    assert (await store.messages())[0]["message"]["text"] == "Live"
    retry = replace(
        read, read_started_at=now + timedelta(seconds=4), observed_at=now + timedelta(seconds=5)
    )
    assert (await store.save(retry)).applied
    assert (await store.messages())[0]["message"]["text"] == "Canonical"


async def test_canonical_read_fences_queued_same_second_edits(store, channel, make_message):
    await store.save(snapshot(make_message(), channel, origin="live_new", pts=10))
    canonical = snapshot(make_message(), channel, origin="reconcile", read_started_at=utcnow())
    assert (await store.save(canonical)).reason == "unchanged"
    queued = snapshot(make_message(text="Queued old text"), channel, origin="live_edit", pts=11)
    result = await store.save(queued)
    assert result.needs_reconcile
    assert (await store.messages())[0]["revision"] == 1
    assert (await store.messages())[0]["message"]["text"] == make_message().message


async def test_view_refresh_does_not_create_a_content_revision(store, channel, make_message):
    await store.save(snapshot(make_message(views=10), channel, origin="live_new", pts=10))
    result = await store.save(snapshot(
        make_message(views=20), channel, origin="reconcile", read_started_at=utcnow()
    ))
    assert result.reason == "refreshed"
    assert (await store.messages())[0]["revision"] == 1
    assert (await store.messages())[0]["message"]["views"] == 20


async def test_older_snapshot_cannot_replace_newer_edit(store, channel, make_message):
    edited = make_message(text="New", edit_date=channel.date + timedelta(hours=1))
    await store.save(snapshot(edited, channel, origin="live_edit", pts=20))
    old = snapshot(make_message(), channel, origin="history", read_started_at=utcnow())
    assert (await store.save(old)).reason == "older_source"
    assert (await store.messages())[0]["message"]["text"] == "New"


async def test_failed_write_rolls_back_journal_and_snapshot(store, channel, make_message):
    unknown = replace(
        snapshot(make_message(), channel, origin="live_new"), channel_id=-1000000000999
    )
    with pytest.raises(IntegrityError):
        await store.save(unknown)
    assert await store.messages(include_deleted=True) == []
    async with store.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Event)) == 0


async def test_migrations_are_repeatable_and_match_metadata(store, database_settings):
    await asyncio.to_thread(migrate, database_settings)
    async with store.engine.connect() as connection:
        differences = await connection.run_sync(
            lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata)
        )
    assert differences == []
