import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime

from telethon import types, utils

from tg_market.parsing.text import parse_text


def utcnow() -> datetime:
    return datetime.now(UTC)


def digest(value) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class ObservedEvent:
    channel_id: int
    message_id: int
    kind: str
    origin: str
    raw: dict
    payload: dict | None = None
    source_at: datetime | None = None
    pts: int | None = None
    content_hash: str | None = None
    read_started_at: datetime | None = None
    observed_at: datetime = field(default_factory=utcnow)

    @property
    def key(self) -> str:
        return digest([
            self.channel_id, self.message_id, self.kind, self.origin, self.pts, self.raw,
            self.read_started_at.isoformat() if self.read_started_at else None,
        ])


def snapshot(message, channel, *, origin: str, pts=None, read_started_at=None) -> ObservedEvent:
    if not isinstance(message, types.Message) or not isinstance(message.peer_id, types.PeerChannel):
        raise ValueError("Ожидается полное сообщение канала")
    if message.peer_id.channel_id != channel.id:
        raise ValueError("Peer сообщения не совпадает с выбранным каналом")
    channel_id = utils.get_peer_id(message.peer_id)
    reply = message.reply_to
    reply_to = None
    if isinstance(reply, types.MessageReplyHeader):
        peer = reply.reply_to_peer_id or message.peer_id
        reply_to = {
            "peer_id": str(utils.get_peer_id(peer)),
            "message_id": str(reply.reply_to_msg_id) if reply.reply_to_msg_id else None,
            "top_message_id": str(reply.reply_to_top_id) if reply.reply_to_top_id else None,
        }
    media = None
    if message.photo:
        media = {
            "kind": "photo",
            "id": str(message.photo.id),
            "sizes": [
                {"width": size.w, "height": size.h}
                for size in message.photo.sizes
                if hasattr(size, "w") and hasattr(size, "h")
            ],
        }
    elif message.document:
        media = {
            "kind": "document",
            "id": str(message.document.id),
            "mime_type": message.document.mime_type,
            "size": message.document.size,
        }
    elif message.media:
        media = {"kind": type(message.media).__name__}

    username = getattr(channel, "username", None)
    source_url = (
        f"https://t.me/{username}/{message.id}"
        if username else f"https://t.me/c/{channel.id}/{message.id}"
    )
    raw = json.loads(message.to_json())
    payload = {
        "channel_id": str(channel_id),
        "message_id": str(message.id),
        "grouped_id": str(message.grouped_id) if message.grouped_id is not None else None,
        "published_at": message.date.isoformat(),
        "edited_at": message.edit_date.isoformat() if message.edit_date else None,
        "sender_peer_id": str(utils.get_peer_id(message.from_id)) if message.from_id else None,
        "author_signature": message.post_author,
        "text": message.message or "",
        "reply_to": reply_to,
        "media": media,
        "views": message.views,
        "source_url": source_url,
        "parsed": parse_text(message.message or "", message.entities),
    }
    content = {key: value for key, value in payload.items() if key not in {"views", "source_url"}}
    content["entities"] = raw.get("entities")
    content["reply_markup"] = raw.get("reply_markup")
    return ObservedEvent(
        channel_id=channel_id,
        message_id=message.id,
        kind="message_snapshot",
        origin=origin,
        raw=raw,
        payload=payload,
        source_at=message.edit_date or message.date,
        pts=pts,
        content_hash=digest(content),
        read_started_at=read_started_at,
    )


def deletion(channel_id: int, message_id: int, *, origin: str, pts=None,
             raw=None, read_started_at=None) -> ObservedEvent:
    return ObservedEvent(
        channel_id=channel_id,
        message_id=message_id,
        kind="message_deleted",
        origin=origin,
        pts=pts,
        raw=raw or {"channel_id": str(channel_id), "message_id": str(message_id), "deleted": True},
        read_started_at=read_started_at,
    )
