import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime

from telethon import types, utils

from tg_market.parsing.text import parse_text
from tg_market.schemas.message import Message

def utcnow() -> datetime:
    return datetime.now(UTC)


def digest(value) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def snapshot(message, channel) -> Message:
    """Нормализовать сообщение Telegram, сохранив исходный ответ для журнала."""
    if not isinstance(message.peer_id, types.PeerChannel):
        raise ValueError("Ожидается полное сообщение канала")
    channel_id = utils.get_peer_id(message.peer_id)
    # У сущности Telethon ID положительный, а в БД хранится полный peer ID вида -100….
    expected_id = channel.id
    if expected_id > 0:
        expected_id = utils.get_peer_id(types.PeerChannel(expected_id))
    if channel_id != expected_id:
        raise ValueError("Peer сообщения не совпадает с выбранным каналом")
    media = None
    if message.photo:
        media = {
            "id": str(message.photo.id),
            "sizes": [
                {"width": size.w, "height": size.h}
                for size in message.photo.sizes
                if hasattr(size, "w") and hasattr(size, "h")
            ],
        }

    return Message(
        channel_id=channel_id,
        message_id=message.id,
        source_at=message.edit_date or message.date,
        observed_at=utcnow(),
        photo=media,
        text=message.message or None,
        grouped_id=message.grouped_id or None
    )


def deletion(channel_id: int, message_id: int, *, origin: str, pts=None,
             raw=None, read_started_at=None) -> ObservedEvent:
    """Создать маркер удаления, даже если исходный снимок ещё не был получен."""
    return ObservedEvent(
        channel_id=channel_id,
        message_id=message_id,
        kind="message_deleted",
        origin=origin,
        pts=pts,
        raw=raw or {"channel_id": str(channel_id), "message_id": str(message_id), "deleted": True},
        read_started_at=read_started_at,
    )
