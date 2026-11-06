import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from telethon import utils

from tg_market.db.models import Message, MessagePhoto
from tg_market.services import MessageService
from tg_market.telegram.records import deletion, snapshot, utcnow


async def test_state_is_idempotent_and_edit_order_is_monotonic(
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
    assert rows[0].text == "Теперь 60 € @seller"
    assert rows[0].pts == 12
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Message)) == 1


async def test_deletion_is_peer_scoped_and_prevents_resurrection(
    message_service, channel_service, channel, make_message,
):
    primary = utils.get_peer_id(channel)
    secondary = -1000000000444
    await channel_service.register(secondary, "Другой канал", None)
    first = snapshot(make_message(), channel, origin="live_new", pts=1)
    await message_service.ingest(first.model_copy(update={"channel_id": secondary}))
    await message_service.ingest(deletion(primary, 1, origin="live_delete", pts=3))
    assert (await message_service.ingest(first)).reason == "tombstone"
    assert len(await message_service.list_messages()) == 1
    rows = await message_service.list_messages(channel_id=primary, include_deleted=True)
    assert rows[0].deleted
    assert rows[0].source_at is None
    assert rows[0].text == ""
    assert rows[0].photos == ()


async def test_read_race_can_be_retried(message_service, channel, make_message):
    now = utcnow()
    live = snapshot(make_message(text="Live"), channel, origin="live_new", pts=2).model_copy(
        update={"observed_at": now + timedelta(seconds=2)},
    )
    await message_service.ingest(live)
    read = snapshot(
        make_message(text="Canonical"), channel, origin="reconcile", read_started_at=now,
    ).model_copy(update={"observed_at": now + timedelta(seconds=3)})
    assert (await message_service.ingest(read)).needs_reconcile
    assert (await message_service.list_messages())[0].text == "Live"
    retry = read.model_copy(update={
        "read_started_at": now + timedelta(seconds=4), "observed_at": now + timedelta(seconds=5),
    })
    assert (await message_service.ingest(retry)).applied
    assert (await message_service.list_messages())[0].text == "Canonical"


async def test_canonical_read_fences_queued_same_second_edits(
    message_service, channel, make_message,
):
    await message_service.ingest(snapshot(make_message(), channel, origin="live_new", pts=10))
    canonical = snapshot(make_message(), channel, origin="reconcile", read_started_at=utcnow())
    assert (await message_service.ingest(canonical)).reason == "unchanged"
    queued = snapshot(make_message(text="Queued old text"), channel, origin="live_edit", pts=11)
    result = await message_service.ingest(queued)
    assert result.needs_reconcile
    assert (await message_service.list_messages())[0].text == make_message().message


async def test_view_refresh_does_not_change_message_content(
    message_service, channel, make_message,
):
    await message_service.ingest(snapshot(
        make_message(views=10), channel, origin="live_new", pts=10,
    ))
    result = await message_service.ingest(snapshot(
        make_message(views=20), channel, origin="reconcile", read_started_at=utcnow()
    ))
    assert result.reason == "unchanged"
    assert (await message_service.list_messages())[0].text == make_message().message


async def test_older_snapshot_cannot_replace_newer_edit(message_service, channel, make_message):
    edited = make_message(text="New", edit_date=channel.date + timedelta(hours=1))
    await message_service.ingest(snapshot(edited, channel, origin="live_edit", pts=20))
    old = snapshot(make_message(), channel, origin="history", read_started_at=utcnow())
    assert (await message_service.ingest(old)).reason == "older_source"
    assert (await message_service.list_messages())[0].text == "New"


async def test_failed_write_does_not_leave_a_snapshot(
    message_service, database, channel, make_message,
):
    unknown = snapshot(make_message(), channel, origin="live_new").model_copy(
        update={"channel_id": -1000000000999},
    )
    with pytest.raises(IntegrityError):
        await message_service.ingest(unknown)
    assert await message_service.list_messages(include_deleted=True) == []
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Message)) == 0


async def test_failure_after_flush_rolls_back_content_and_ordering_state(
    message_service, database, channel, make_message, monkeypatch,
):
    await message_service.ingest(snapshot(make_message(), channel, origin="live_new", pts=1))

    ingest = message_service.ingest_in_session

    async def fail_after_flush(session, item):
        await ingest(session, item)
        await session.flush()
        raise RuntimeError("Failed after flushing the snapshot")

    monkeypatch.setattr(message_service, "ingest_in_session", fail_after_flush)
    edited = snapshot(make_message(text="Changed"), channel, origin="live_edit", pts=2)
    with pytest.raises(RuntimeError, match="after flushing"):
        await message_service.ingest(edited)

    rows = await message_service.list_messages()
    assert rows[0].pts == 1
    assert rows[0].text == make_message().message
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Message)) == 1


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
    assert rows[0].deleted
    assert await message_service.active_ids(utils.get_peer_id(channel)) == []
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Message)) == 1


async def test_unchanged_live_delivery_does_not_remove_canonical_read_fence(
    message_service, channel, make_message,
):
    await message_service.ingest(snapshot(make_message(), channel, origin="live_new", pts=10))
    await message_service.ingest(snapshot(
        make_message(text="Актуальная подпись"), channel,
        origin="reconcile", read_started_at=utcnow(),
    ))
    await message_service.ingest(snapshot(
        make_message(text="Актуальная подпись"), channel, origin="live_edit", pts=11,
    ))
    result = await message_service.ingest(snapshot(
        make_message(text="Запоздалая подпись"), channel, origin="live_edit", pts=12,
    ))
    assert result.needs_reconcile
    assert (await message_service.list_messages())[0].text == "Актуальная подпись"


async def test_unchanged_content_still_advances_pts_for_reordered_deliveries(
    message_service, channel, make_message,
):
    now = utcnow()
    first = snapshot(make_message(), channel, origin="live_new", pts=10).model_copy(
        update={"observed_at": now + timedelta(seconds=1)},
    )
    newer = snapshot(make_message(), channel, origin="live_edit", pts=12).model_copy(
        update={"observed_at": now},
    )
    await message_service.ingest(first)
    await message_service.ingest(newer)
    stale = snapshot(make_message(text="Старая подпись"), channel, origin="live_edit", pts=11)
    assert (await message_service.ingest(stale)).reason == "older_pts"
    saved = (await message_service.list_messages())[0]
    assert saved.text == make_message().message
    assert saved.pts == 12


async def test_photo_url_backfills_a_duplicate_and_survives_caption_edits(
    message_service, channel, make_photo_message,
):
    item = snapshot(make_photo_message(photo_id=10), channel, origin="live_new", pts=1)
    await message_service.ingest(item)
    url = f"https://photos.example.com/{item.channel_id}/1/10.jpg"
    uploaded = item.model_copy(update={"photos": (item.photos[0].model_copy(update={"url": url}),)})

    assert (await message_service.ingest(uploaded)).reason == "duplicate"
    assert (await message_service.list_messages())[0].photos[0].url == url

    edited = snapshot(make_photo_message(
        photo_id=10, text="Новая подпись", edit_date=channel.date + timedelta(hours=1),
    ), channel, origin="live_edit", pts=2)
    await message_service.ingest(edited)
    [saved] = await message_service.list_messages()
    assert saved.text == "Новая подпись"
    assert saved.photos[0].id == 10
    assert saved.photos[0].url == url
    assert saved.pts == 2 and saved.origin == "live_edit"


@pytest.mark.parametrize("uploaded", [False, True])
async def test_photo_replacement_never_reuses_another_photos_url(
    message_service, database, channel, make_photo_message, make_message, uploaded,
):
    first = snapshot(make_photo_message(photo_id=10), channel, origin="live_new", pts=1)
    first = first.model_copy(update={"photos": (first.photos[0].model_copy(update={
        "url": f"https://photos.example.com/{first.channel_id}/1/10.jpg",
    }),)})
    await message_service.ingest(first)
    replacement = snapshot(make_photo_message(
        photo_id=20, edit_date=channel.date + timedelta(hours=1),
    ), channel, origin="live_edit", pts=2)
    url = f"https://photos.example.com/{first.channel_id}/1/20.jpg" if uploaded else None
    replacement = replacement.model_copy(update={
        "photos": (replacement.photos[0].model_copy(update={"url": url}),),
    })
    await message_service.ingest(replacement)

    # Запоздалое завершение загрузки старой фотографии не меняет новую версию.
    assert not (await message_service.ingest(first)).applied
    [saved] = await message_service.list_messages()
    assert saved.photos[0].id == 20
    assert saved.photos[0].url == url

    await message_service.ingest(snapshot(make_message(
        text="Теперь без фотографии", edit_date=channel.date + timedelta(hours=2),
    ), channel, origin="live_edit", pts=3))
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(MessagePhoto)) == 0


async def test_multiple_photos_version_order_and_preserve_urls_by_identity(
    message_service, database, channel, make_rich_message,
):
    first = snapshot(make_rich_message(photo_ids=(10, 20, 30)), channel, origin="live_new", pts=1)
    await message_service.ingest(first)
    uploaded = first.model_copy(update={"photos": tuple(
        photo.model_copy(update={"url": f"https://photos.example.com/{photo.id}.jpg"})
        for photo in first.photos
    )})
    assert (await message_service.ingest(uploaded)).reason == "duplicate"

    reordered = snapshot(
        make_rich_message(photo_ids=(30, 10, 20)), channel, origin="live_edit", pts=2,
    )
    assert (await message_service.ingest(reordered)).reason == "updated"
    [saved] = await message_service.list_messages()
    assert [(photo.id, photo.url) for photo in saved.photos] == [
        (30, "https://photos.example.com/30.jpg"),
        (10, "https://photos.example.com/10.jpg"),
        (20, "https://photos.example.com/20.jpg"),
    ]

    replacement = snapshot(make_rich_message(
        text="Новая подпись", photo_ids=(30, 10, 40),
    ), channel, origin="live_edit", pts=3)
    assert (await message_service.ingest(replacement)).applied
    # Поздняя загрузка удалённого из сообщения фото не возвращает его в состав.
    assert (await message_service.ingest(uploaded)).reason == "older_pts"
    [saved] = await message_service.list_messages()
    assert saved.text == "Новая подпись"
    assert [(photo.id, photo.url) for photo in saved.photos] == [
        (30, "https://photos.example.com/30.jpg"),
        (10, "https://photos.example.com/10.jpg"),
        (40, None),
    ]
    async with database.session() as session:
        rows = await session.execute(select(MessagePhoto.id, MessagePhoto.position).order_by(
            MessagePhoto.position,
        ))
        assert rows.all() == [(30, 0), (10, 1), (40, 2)]

    await message_service.ingest(deletion(first.channel_id, 1, origin="live_delete", pts=4))
    assert (await message_service.ingest(replacement)).reason == "tombstone"
    [deleted] = await message_service.list_messages(include_deleted=True)
    assert deleted.deleted and deleted.photos == saved.photos
