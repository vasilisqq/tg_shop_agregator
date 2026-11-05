from collections.abc import Sequence
from typing import TYPE_CHECKING, Self

from pydantic import Field
from telethon import types

from tg_market.schemas.message import Message
from tg_market.schemas.post import PostData
from tg_market.schemas.types import as_utc
from tg_market.telegram.records import snapshot
from tg_market.telegram.references import message_url

if TYPE_CHECKING:
    from tg_market.db.models import Message as StoredMessage


def post_fields(items: Sequence["Message | StoredMessage"], *, username: str | None = None) -> dict:
    """Собрать поля из непустого набора активных снимков или сообщений, упорядоченных по ID."""
    first = items[0]
    grouped_id = first.grouped_id
    if any(
        item.channel_id != first.channel_id or item.grouped_id != grouped_id
        for item in items
    ):
        raise ValueError("Сообщения поста должны принадлежать одному каналу и альбому")

    # Подпись может находиться в любой части альбома; сохраняем все тексты и порядок фото.
    return {
        "channel_id": first.channel_id,
        "last_message_id": items[-1].message_id,
        "grouped_id": grouped_id,
        "message_ids": tuple(item.message_id for item in items),
        "message_len": len(items),
        "text": "\n\n".join(item.text for item in items if item.text),
        "photos": [
            {"photo_id": item.photo_id, "message_id": item.message_id, "url": item.photo_url}
            for item in items if item.photo_id is not None
        ],
        "source_url": message_url(first.channel_id, first.message_id, username),
        "last_update": max(as_utc(item.source_at or item.observed_at) for item in items),
    }


class Post(PostData):
    """Публикация со снимками Telegram для атомарного сохранения через сервис."""

    # Снимки нужны сервису записи и исключаются из публичного JSON.
    snapshots: tuple[Message, ...] = Field(exclude=True, repr=False)

    @classmethod
    def from_snapshots(cls, snapshots: Sequence[Message]) -> Self:
        """Собрать текст и фотографии в порядке исходных сообщений."""
        items = tuple(sorted(snapshots, key=lambda item: item.message_id))
        if not items:
            raise ValueError("Для поста нужно хотя бы одно сообщение")
        if any(item.deleted for item in items):
            raise ValueError("Пост собирается из активных снимков сообщений")
        # Общие проверки состава, границы и фотографий выполняет PostData.
        return cls(**post_fields(items, username=items[0].channel_username), snapshots=items)

    @classmethod
    def from_messages(
        cls, messages: Sequence[types.Message], channel, *, origin: str = "history",
        read_started_at=None,
    ) -> Self:
        return cls.from_snapshots([
            snapshot(message, channel, origin=origin, read_started_at=read_started_at)
            for message in messages
        ])
