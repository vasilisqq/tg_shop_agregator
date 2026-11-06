from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from telethon import types, utils

from tg_market.db.models import Message, PostMessage
from tg_market.repositories import MessageRepository, PostRepository
from tg_market.schemas import PostRead
from tg_market.telegram.post import Post
from tg_market.telegram.records import deletion, snapshot, utcnow


async def test_album_is_saved_once_and_schema_preserves_64_bit_ids(
    post_service, message_service, database, channel, make_message,
):
    grouped_id = 9007199254740993
    photo_id = 9007199254740995
    messages = [
        make_message(3, "Куртка", grouped_id=grouped_id),
        make_message(5, "Размер M", grouped_id=grouped_id, media=types.MessageMediaPhoto(
            photo=types.Photo(
                id=photo_id, access_hash=42, file_reference=b"ref", date=channel.date,
                sizes=[], dc_id=2,
            ),
        )),
    ]
    post = Post.from_messages(messages, channel, read_started_at=utcnow())
    await post_service.save(post)
    original = await post_service.get_for_message(post.channel_id, 3)
    await post_service.save(post)

    [saved] = await post_service.list_posts()
    assert isinstance(saved, PostRead)
    assert saved.id == original.id
    assert saved.message_ids == (3, 5)
    assert saved.last_message_id == 5
    assert saved.message_len == 2
    assert saved.text == "Куртка\n\nРазмер M"
    assert saved.photos[0].photo_id == photo_id
    assert saved.model_dump(mode="json")["grouped_id"] == str(grouped_id)
    assert saved.model_dump(mode="json")["photos"][0]["photo_id"] == str(photo_id)
    assert PostRead.model_validate_json(saved.model_dump_json()) == saved
    assert await message_service.active_ids(utils.get_peer_id(channel)) == [3, 5]
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Message)) == 2
        assert (await session.execute(select(
            PostMessage.message_id, PostMessage.post_id,
        ).order_by(PostMessage.message_id))).all() == [(3, saved.id), (5, saved.id)]


@pytest.mark.parametrize("invalid", ["missing", "duplicate", "channel"])
async def test_incomplete_reconciliation_cannot_save_a_partial_album(
    post_service, message_service, channel, make_message, invalid,
):
    post = Post.from_messages([
        make_message(2, grouped_id=123), make_message(5, grouped_id=123),
    ], channel)
    observations = list(post.snapshots)
    if invalid == "missing":
        observations.pop()
    elif invalid == "duplicate":
        observations[1] = observations[0]
    else:
        observations[1] = observations[1].model_copy(update={"channel_id": post.channel_id - 1})
    with pytest.raises(ValueError, match="все сообщения"):
        await post_service.save(post, observations=observations)
    assert await post_service.list_posts(include_deleted=True) == []
    assert await message_service.list_messages(include_deleted=True) == []


async def test_post_link_uses_current_channel_username_without_resaving(
    post_service, channel_service, channel, make_message,
):
    await post_service.save(Post.from_messages([make_message(2)], channel))
    channel_id = utils.get_peer_id(channel)
    original = await post_service.get_for_message(channel_id, 2)
    await channel_service.register(channel_id, channel.title, "renamed_market")
    renamed = await post_service.get_for_message(channel_id, 2)
    assert renamed.id == original.id
    assert renamed.source_url == "https://t.me/renamed_market/2"
    await channel_service.register(channel_id, channel.title, None)
    private = await post_service.get_for_message(channel_id, 2)
    assert private.source_url == f"https://t.me/c/{channel.id}/2"


async def test_post_failure_rolls_back_the_whole_album_and_links(
    post_service, database, channel, make_message, monkeypatch,
):
    link_messages = PostRepository.link_messages

    async def fail_after_insert(repository, post, message_ids):
        await link_messages(repository, post, message_ids)
        raise ConnectionError("Post write failed")

    monkeypatch.setattr(PostRepository, "link_messages", fail_after_insert)
    post = Post.from_messages([
        make_message(2, grouped_id=123), make_message(3, grouped_id=123),
    ], channel)
    with pytest.raises(ConnectionError, match="Post write failed"):
        await post_service.save(post)
    assert await post_service.list_posts(include_deleted=True) == []
    async with database.session() as session:
        for model in (Message, PostMessage):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_old_album_does_not_overwrite_newer_sources_or_restore_deleted_photos(
    post_service, message_service, channel, make_message,
):
    post = Post.from_messages([
        make_message(2, "Старая цена", grouped_id=123),
        make_message(3, "Размер M", grouped_id=123),
    ], channel)
    await post_service.save(post)
    channel_id = utils.get_peer_id(channel)
    await message_service.ingest(snapshot(
        make_message(2, "Новая цена", grouped_id=123,
                     edit_date=channel.date + timedelta(hours=1)),
        channel, origin="live_edit", pts=2,
    ))
    await message_service.ingest(deletion(channel_id, 3, origin="live_delete", pts=3))

    await post_service.save(post)

    [saved] = await post_service.list_posts()
    assert saved.message_ids == (2,)
    assert saved.last_message_id == 2
    assert saved.text == "Новая цена"
    await message_service.ingest(deletion(channel_id, 2, origin="live_delete", pts=4))
    assert await post_service.save(post) is None
    assert await post_service.list_posts() == []
    [deleted] = await post_service.list_posts(include_deleted=True)
    assert deleted.deleted
    assert deleted.id == saved.id
    assert deleted.message_ids == ()
    assert deleted.message_len == 0
    assert deleted.text == ""
    assert deleted.photos == ()
    assert await post_service.get_for_message(channel_id, 3) == deleted
    assert PostRead.model_validate_json(deleted.model_dump_json()) == deleted


async def test_photo_edit_and_last_member_deletion_keep_the_post_id(
    post_service, channel, make_message,
):
    def photo(photo_id):
        return types.MessageMediaPhoto(photo=types.Photo(
            id=photo_id, access_hash=42, file_reference=b"ref", date=channel.date,
            sizes=[], dc_id=2,
        ))

    post = Post.from_messages([
        make_message(3, "Первая подпись", grouped_id=123, media=photo(10)),
        make_message(7, "Вторая подпись", grouped_id=123, media=photo(20)),
    ], channel)
    await post_service.save(post)
    saved = await post_service.get_for_message(post.channel_id, 7)
    result, post_id = await post_service.capture(snapshot(
        make_message(7, "Новое фото", grouped_id=123, media=photo(30),
                     edit_date=channel.date + timedelta(hours=1)),
        channel, origin="live_edit", pts=2,
    ))
    assert result.applied
    assert post_id == saved.id
    edited = await post_service.get_for_message(post.channel_id, 3)
    assert edited.id == saved.id
    assert [item.photo_id for item in edited.photos] == [10, 30]
    assert edited.text == "Первая подпись\n\nНовое фото"

    removed = deletion(post.channel_id, 7, origin="live_delete", pts=3)
    result, post_id = await post_service.capture(removed)
    assert result.applied
    assert post_id == saved.id
    remaining = await post_service.get_for_message(post.channel_id, 7)
    assert remaining.id == saved.id
    assert remaining.message_ids == (3,)
    assert remaining.last_message_id == 3
    assert remaining.message_len == 1
    assert [item.photo_id for item in remaining.photos] == [10]
    assert remaining.last_update == removed.observed_at
    assert await post_service.get_for_message(post.channel_id, 5) is None
    assert await post_service.counts(post.channel_id) == (1, 1)


@pytest.mark.parametrize("all_deleted", [False, True])
async def test_deletion_before_first_save_retains_ownership_without_source_content(
    post_service, database, channel, make_message, all_deleted,
):
    post = Post.from_messages([
        make_message(2, "Подпись", grouped_id=123), make_message(5, "", grouped_id=123),
    ], channel)
    observations = [
        deletion(post.channel_id, item.message_id, origin="reconcile")
        if all_deleted or item.message_id == 5 else item
        for item in post.snapshots
    ]
    await post_service.save(post, observations=observations)
    saved = await post_service.get_for_message(post.channel_id, 5)
    assert saved.deleted == all_deleted
    assert saved.message_ids == (() if all_deleted else (2,))
    assert saved.message_len == (0 if all_deleted else 1)
    _, post_id = await post_service.capture(deletion(
        post.channel_id, 5, origin="live_delete", pts=2,
    ))
    assert post_id == saved.id
    async with database.session() as session:
        removed = await MessageRepository(session).get(post.channel_id, 5)
        assert removed.source_at is None
        assert removed.text == ""
        assert removed.photos == []

    # Ни запоздалый снимок, ни повтор удаления не создают новую публикацию.
    await post_service.save(post)
    _, post_id = await post_service.capture(deletion(
        post.channel_id, 2, origin="live_delete", pts=3,
    ))
    assert post_id == saved.id
    [deleted] = await post_service.list_posts(include_deleted=True)
    assert deleted.id == saved.id
    assert deleted.deleted
    assert deleted.message_ids == ()
    assert deleted.photos == ()
    assert deleted.text == ""
    assert await post_service.get_for_message(post.channel_id, 5) == deleted
    assert await post_service.counts(post.channel_id) == (0, 0)


@pytest.mark.parametrize("grouped_id", [None, 9007199254740993])
async def test_message_ownership_is_scoped_to_channel(
    post_service, channel_service, channel, make_message, grouped_id,
):
    other = types.Channel(
        id=channel.id + 1, title="Другой канал", username="other_market",
        photo=types.ChatPhotoEmpty(), date=channel.date, broadcast=True,
    )
    await channel_service.register(utils.get_peer_id(other), other.title, other.username)
    for source in (channel, other):
        await post_service.save(Post.from_messages([
            make_message(3, source.title, grouped_id=grouped_id,
                         peer_id=types.PeerChannel(source.id)),
        ], source))
    first = await post_service.get_for_message(utils.get_peer_id(channel), 3)
    second = await post_service.get_for_message(utils.get_peer_id(other), 3)
    assert first.id != second.id
    await post_service.save(Post.from_messages([make_message(8, "Отдельный пост")], channel))
    standalone = await post_service.get_for_message(first.channel_id, 8)
    assert standalone.id not in (first.id, second.id)

    _, post_id = await post_service.capture(deletion(
        first.channel_id, 3, origin="live_delete", pts=2,
    ))
    assert post_id == first.id
    deleted = await post_service.get_for_message(first.channel_id, 3)
    assert deleted.deleted and deleted.message_ids == ()
    assert await post_service.get_for_message(second.channel_id, 3) == second
    assert await post_service.get_for_message(first.channel_id, 8) == standalone


async def test_album_links_sources_seen_before_saving_and_late_members(
    post_service, message_service, channel, make_message,
):
    channel_id = utils.get_peer_id(channel)
    for message_id in (3, 4):
        await message_service.ingest(snapshot(
            make_message(message_id, f"Фото {message_id}", grouped_id=123),
            channel, origin="live_new", pts=message_id,
        ))
    await message_service.ingest(deletion(channel_id, 4, origin="live_delete", pts=5))
    await post_service.save(Post.from_messages([
        make_message(2, "Подпись", grouped_id=123),
    ], channel))
    saved = await post_service.get_for_message(channel_id, 4)
    assert saved.message_ids == (2, 3)

    _, post_id = await post_service.capture(snapshot(
        make_message(6, "Позднее фото", grouped_id=123), channel, origin="live_new", pts=6,
    ))
    assert post_id == saved.id
    updated = await post_service.get_for_message(channel_id, 6)
    assert updated.message_ids == (2, 3, 6)
    assert await post_service.get_for_message(channel_id, 4) == updated


async def test_live_refresh_failure_rolls_back_source_and_post(
    post_service, database, channel, make_message, monkeypatch,
):
    post = Post.from_messages([
        make_message(2, grouped_id=123), make_message(5, grouped_id=123),
    ], channel)
    await post_service.save(post)
    saved = await post_service.get_for_message(post.channel_id, 5)
    update = PostRepository.update

    def fail_after_update(row, data):
        update(row, data)
        raise ConnectionError("Refresh failed")

    monkeypatch.setattr(PostRepository, "update", staticmethod(fail_after_update))
    with pytest.raises(ConnectionError, match="Refresh failed"):
        await post_service.capture(deletion(post.channel_id, 5, origin="live_delete", pts=2))
    assert await post_service.get_for_message(post.channel_id, 5) == saved
    async with database.session() as session:
        assert not (await session.get(Message, (post.channel_id, 5))).deleted
        assert await session.scalar(select(func.count()).select_from(Message)) == 2


async def test_source_cannot_be_reassigned_to_another_post(
    post_service, message_service, channel, make_message,
):
    await post_service.save(Post.from_messages([
        make_message(2, "Первый альбом", grouped_id=123), make_message(3, "", grouped_id=123),
    ], channel))
    saved = await post_service.get_for_message(utils.get_peer_id(channel), 2)
    conflicting = Post.from_messages([
        make_message(2, "Другой альбом", grouped_id=456,
                     edit_date=channel.date + timedelta(hours=1)),
        make_message(4, "", grouped_id=456),
    ], channel)
    with pytest.raises(ValueError, match="уже принадлежит другой публикации"):
        await post_service.save(conflicting)
    assert await post_service.list_posts(include_deleted=True) == [saved]
    assert await message_service.active_ids(saved.channel_id) == [2, 3]


@pytest.mark.parametrize("invalid", ["channel", "source", "post", "duplicate"])
async def test_membership_constraints_reject_invalid_links(
    post_service, channel_service, database, channel, make_message, invalid,
):
    post = Post.from_messages([make_message(2)], channel)
    await post_service.save(post)
    saved = await post_service.get_for_message(post.channel_id, 2)
    other_channel = post.channel_id - 1
    await channel_service.register(other_channel, "Другой канал", None)
    async with database.transaction() as session:
        session.add(Message(
            channel_id=other_channel, message_id=2, observed_at=utcnow(), last_origin="history",
        ))
    values = {"channel_id": saved.channel_id, "message_id": 2, "post_id": saved.id}
    if invalid == "channel":
        values["channel_id"] = other_channel
    elif invalid == "source":
        values["message_id"] = 999
    elif invalid == "post":
        # A real source with no association, but a nonexistent publication.
        values.update(channel_id=other_channel, post_id=uuid4())
    with pytest.raises(IntegrityError):
        async with database.transaction() as session:
            session.add(PostMessage(**values))
            await session.flush()


async def test_rich_photo_edit_failure_rolls_back_photos_text_and_post(
    post_service, message_service, channel, make_rich_message, monkeypatch,
):
    post = Post.from_messages([make_rich_message(photo_ids=(10, 20))], channel)
    await post_service.save(post)
    saved = await post_service.get_for_message(post.channel_id, 1)
    [source] = await message_service.list_messages()
    update = PostRepository.update

    def fail_after_update(row, data):
        update(row, data)
        raise ConnectionError("Refresh failed")

    monkeypatch.setattr(PostRepository, "update", staticmethod(fail_after_update))
    edited = snapshot(make_rich_message(
        text="Новый текст", photo_ids=(20, 30), edit_date=channel.date + timedelta(hours=1),
    ), channel, origin="live_edit", pts=2)
    with pytest.raises(ConnectionError, match="Refresh failed"):
        await post_service.capture(edited)
    assert await post_service.get_for_message(post.channel_id, 1) == saved
    [unchanged] = await message_service.list_messages()
    assert unchanged == source
