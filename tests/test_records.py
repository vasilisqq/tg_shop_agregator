import pytest
from telethon import types, utils

from tg_market.telegram.records import snapshot


def test_album_and_cross_peer_reply_keep_full_identity(channel, make_message):
    message = make_message(
        grouped_id=9007199254740993,
        reply_to=types.MessageReplyHeader(
            reply_to_msg_id=15, reply_to_top_id=12, reply_to_peer_id=types.PeerChannel(444)
        ),
        post_author="Подпись автора",
    )
    result = snapshot(message, channel, origin="history")
    assert result.payload["grouped_id"] == "9007199254740993"
    assert result.payload["reply_to"] == {
        "peer_id": str(utils.get_peer_id(types.PeerChannel(444))),
        "message_id": "15", "top_message_id": "12",
    }
    assert result.payload["parsed"]["contact_candidates"] == ["@seller"]


def test_photo_metadata_and_content_revision(channel, make_message):
    message = make_message(media=types.MessageMediaPhoto(photo=types.Photo(
        id=123, access_hash=456, file_reference=b"reference", date=channel.date,
        sizes=[types.PhotoSize(type="x", w=640, h=800, size=1000)], dc_id=2,
    )))
    first = snapshot(message, channel, origin="history")
    assert first.payload["media"]["sizes"] == [{"width": 640, "height": 800}]
    message.views = 100
    channel.username = None
    second = snapshot(message, channel, origin="reconcile")
    assert second.content_hash == first.content_hash
    assert second.payload["source_url"] == "https://t.me/c/1234567890/1"
    assert second.raw["media"]["photo"]["id"] == 123


def test_mismatched_message_peer_is_rejected(channel, make_message):
    with pytest.raises(ValueError, match="Peer"):
        snapshot(make_message(peer_id=types.PeerChannel(99)), channel, origin="live_new")
