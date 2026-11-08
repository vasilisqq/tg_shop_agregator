from datetime import UTC, datetime

from telethon import types, utils

from tg_market.schemas.message import Message
from tg_market.telegram.content import message_content


def utcnow() -> datetime:
    return datetime.now(UTC)


def snapshot(
    message, channel, *, origin: str = "history", pts=None, read_started_at=None,
) -> Message:
    """Преобразовать ответ Telethon в проверенный снимок без дублирования raw/payload."""
    if not isinstance(message.peer_id, types.PeerChannel):
        raise ValueError("Ожидается полное сообщение канала")
    channel_id = utils.get_peer_id(message.peer_id)
    # У сущности Telethon ID положительный, а в БД хранится полный peer ID вида -100….
    expected_id = channel.id
    if expected_id > 0:
        expected_id = utils.get_peer_id(types.PeerChannel(expected_id))
    if channel_id != expected_id:
        raise ValueError("Peer сообщения не совпадает с выбранным каналом")
    text, photos = message_content(message)
    reply = message.reply_to
    reply_id = reply.reply_to_msg_id if isinstance(reply, types.MessageReplyHeader) else None
    reply_peer = reply.reply_to_peer_id if reply_id else None

    return Message(
        channel_id=channel_id,
        message_id=message.id,
        published_at=message.date,
        reply_to_message_id=reply_id,
        reply_to_channel_id=utils.get_peer_id(reply_peer) if reply_peer else (
            channel_id if reply_id else None
        ),
        pricing_allowed=bool(message.post) and message.fwd_from is None,
        source_at=message.edit_date or message.date,
        observed_at=utcnow(),
        photos=[{
            "id": photo.id,
            "sizes": [
                {"width": size.w, "height": size.h}
                for size in photo.sizes
                if hasattr(size, "w") and hasattr(size, "h")
            ],
        } for photo in photos],
        text=text,
        grouped_id=message.grouped_id,
        origin=origin,
        pts=pts,
        read_started_at=read_started_at,
        channel_username=channel.username,
    )


def deletion(channel_id: int, message_id: int, *, origin: str, pts=None,
             read_started_at=None) -> Message:
    """Создать маркер удаления, даже если исходный снимок ещё не был получен."""
    return Message(
        channel_id=channel_id,
        message_id=message_id,
        deleted=True,
        origin=origin,
        pts=pts,
        read_started_at=read_started_at,
    )
