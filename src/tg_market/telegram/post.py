from collections.abc import Sequence
from typing import TYPE_CHECKING, Self

from pydantic import Field
from telethon import types

from tg_market.schemas.post import PostData
from tg_market.schemas.types import as_utc
from tg_market.schemas.message import Message
from tg_market.telegram.records import ObservedEvent, snapshot



def post_fields(items: Sequence["Message"]) -> dict:
    """Собрать поля из непустого набора активных снимков или сообщений, упорядоченных по ID."""
    first = items[0]
    grouped_id = first.grouped_id
    if any(
        item.channel_id != first.channel_id or item.grouped_id != grouped_id
        for item in items
    ):
        raise ValueError("Сообщения поста должны принадлежать одному каналу и альбому")

    # Подпись может находиться в любой части альбома; сохраняем все тексты и порядок фото.
    text = first.text
    for item in items:
        if item.photo:
            #TODO сохранить фото в s3 по пути channel_id/message_id или channel_id/grouped_id/message_id

    return {
        "channel_id": first.channel_id,
        "grouped_id": grouped_id,
        "text": text,
        "last_update": max(as_utc(item.source_at or item.observed_at) for item in items),
        "messages": items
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
        # Общие проверки состава, границы и фотографий выполняет PostData.
        return cls(**post_fields(items), snapshots=items)

    @classmethod
    def from_messages(
        cls, messages: Sequence[types.Message], channel, *, origin: str = "history",
        read_started_at=None,
    ) -> Self:
        return cls.from_snapshots([
            snapshot(message, channel, origin=origin, read_started_at=read_started_at)
            for message in messages
        ])
