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
    """Наблюдение для журнала и выбора актуальной версии сообщения."""

    channel_id: int
    message_id: int
    kind: str
    origin: str
    raw: dict
    payload: dict | None = None
    # Дата создания или последней правки по часам Telegram.
    source_at: datetime | None = None
    pts: int | None = None
    content_hash: str | None = None
    # Начало RPC нужно, чтобы заметить конкурентную правку во время чтения.
    read_started_at: datetime | None = None
    observed_at: datetime = field(default_factory=utcnow)

    @property
    def key(self) -> str:
        # observed_at исключён: повтор доставки live-события не создаёт запись в журнале.
        # read_started_at отличает новую сверку от повтора уже обработанного ответа.
        return digest([
            self.channel_id, self.message_id, self.kind, self.origin, self.pts, self.raw,
            self.read_started_at.isoformat() if self.read_started_at else None,
        ])


def snapshot(message, channel, *, origin: str, pts=None, read_started_at=None) -> ObservedEvent:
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

    source_url = (
        f"https://t.me/{channel.username}/{message.id}"
        if channel.username else f"https://t.me/c/{message.peer_id.channel_id}/{message.id}"
    )
    raw = json.loads(message.to_json())
    payload = {
        "channel_id": str(channel_id),
        "message_id": str(message.id),
        "grouped_id": str(message.grouped_id) if message.grouped_id is not None else None,
        "text": message.message or "",
        "reply_to": reply_to,
        "media": media,
        "views": message.views,
        "parsed": parse_text(message.message or "", message.entities),
        "source_url": source_url,
        "message": message.message or "",
    }
    # Рост просмотров и смена username канала не создают новую ревизию содержимого.
    content = {key: value for key, value in payload.items() if key not in {"views", "source_url"}}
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
