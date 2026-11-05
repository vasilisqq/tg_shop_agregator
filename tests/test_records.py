import pytest
from telethon import types

from tg_market.schemas import Message
from tg_market.telegram.records import deletion, snapshot


def test_message_schema_preserves_full_identity_in_json(channel, make_message):
    message = make_message(grouped_id=9007199254740993)
    result = snapshot(message, channel, origin="history")
    assert isinstance(result, Message)
    assert result.grouped_id == 9007199254740993
    serialized = result.model_dump(mode="json")
    assert serialized["grouped_id"] == "9007199254740993"
    restored = Message.model_validate_json(result.model_dump_json())
    assert restored.model_dump(mode="json") == serialized
    assert not {"raw", "payload", "origin", "pts", "read_started_at"} & serialized.keys()


def test_photo_metadata_and_source_reference(channel, make_message):
    message = make_message(media=types.MessageMediaPhoto(photo=types.Photo(
        id=123, access_hash=456, file_reference=b"reference", date=channel.date,
        sizes=[types.PhotoSize(type="x", w=640, h=800, size=1000)], dc_id=2,
    )))
    first = snapshot(message, channel, origin="history")
    assert first.photo.model_dump(mode="json") == {
        "id": "123", "sizes": [{"width": 640, "height": 800}], "url": None,
    }
    message.views = 100
    channel.username = None
    second = snapshot(message, channel, origin="reconcile")
    assert second.text == first.text
    assert second.photo == first.photo
    assert second.source_url == "https://t.me/c/1234567890/1"


def test_deletion_does_not_invent_a_telegram_timestamp():
    result = deletion(-1001234567890, 7, origin="live_delete", pts=20)
    assert result.deleted
    assert result.source_at is None
    assert result.observed_at.tzinfo is not None


def test_mismatched_message_peer_is_rejected(channel, make_message):
    with pytest.raises(ValueError, match="Peer"):
        snapshot(make_message(peer_id=types.PeerChannel(99)), channel, origin="live_new")
