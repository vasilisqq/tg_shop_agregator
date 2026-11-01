from dataclasses import replace

import pytest
from telethon import types, utils

from tg_market.telegram.post import Post
from tg_market.telegram.records import deletion, snapshot


def test_post_combines_all_captions_in_message_order(channel, make_message):
    first = snapshot(make_message(3, "Куртка 2500 ₽", grouped_id=123), channel, origin="latest")
    second = snapshot(make_message(5, "Размер M", grouped_id=123), channel, origin="latest")
    third = snapshot(make_message(7, "", grouped_id=123), channel, origin="latest")

    post = Post.from_snapshots([third, first, second])

    assert post.text == "Куртка 2500 ₽\n\nРазмер M"
    assert post.message_ids == (3, 5, 7)
    assert post.snapshots == (first, second, third)
    assert first.payload["text"] == "Куртка 2500 ₽"
    assert second.payload["text"] == "Размер M"
    assert third.payload["text"] == ""


def test_single_photo_has_its_caption_and_source_reference(channel, make_message):
    channel.username = None
    message = make_message(9, "Куртка", media=types.MessageMediaPhoto(photo=types.Photo(
        id=9007199254740993, access_hash=456, file_reference=b"reference", date=channel.date,
        sizes=[types.PhotoSize(type="x", w=640, h=800, size=1000)], dc_id=2,
    )))

    post = Post.from_snapshots([snapshot(message, channel, origin="latest")])

    assert post.channel_id == utils.get_peer_id(channel)
    assert post.grouped_id is None
    assert post.text == "Куртка"
    assert post.message_ids == (9,)
    assert post.source_url == f"https://t.me/c/{channel.id}/9"
    assert len(post.photos) == 1
    assert post.photos[0].photo_id == 9007199254740993
    assert post.photos[0].message_id == 9
    assert post.photos[0].url is None


@pytest.mark.parametrize("invalid", ["channel", "album", "standalone", "duplicate", "deletion"])
def test_post_rejects_unrelated_or_invalid_snapshots(channel, make_message, invalid):
    grouped_id = None if invalid == "standalone" else 123
    first = snapshot(make_message(1, grouped_id=grouped_id), channel, origin="latest")
    second = snapshot(
        make_message(2, grouped_id=456 if invalid == "album" else grouped_id),
        channel, origin="latest",
    )
    if invalid == "channel":
        second = replace(second, channel_id=second.channel_id - 1)
    elif invalid == "duplicate":
        second = first
    elif invalid == "deletion":
        second = deletion(first.channel_id, 2, origin="reconcile")

    with pytest.raises(ValueError):
        Post.from_snapshots([first, second])


def test_post_requires_at_least_one_message():
    with pytest.raises(ValueError, match="хотя бы одно сообщение"):
        Post.from_snapshots([])
