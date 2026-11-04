from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Self

from telethon import types
from tg_market.telegram.post_photo import PostPhoto
from tg_market.db.models.message import Message

from queue import queue
from threading import Thread

queue_posts = Queue(maxsize=5)

def from_snapshots(snapshots: Sequence["ObservedEvent"]) -> Self:
    """Собрать публикацию, сохранив исходные снимки для записи через сервис."""
    items = tuple(sorted(snapshots, key=lambda item: item.message_id))
    if not items:
        raise ValueError("Для поста нужно хотя бы одно сообщение")
    if any(item.kind != "message_snapshot" or item.payload is None for item in items):
        raise ValueError("Пост собирается из снимков сообщений")

    first = items[0]
    grouped_id = first.payload["grouped_id"]
    if any(
        item.channel_id != first.channel_id or item.payload["grouped_id"] != grouped_id
        for item in items
    ):
        raise ValueError("Сообщения поста должны принадлежать одному каналу и альбому")
    if grouped_id is None and len(items) != 1:
        raise ValueError("Одиночный пост содержит ровно одно сообщение")
    if len({item.message_id for item in items}) != len(items):
        raise ValueError("Сообщения поста не должны повторяться")

    texts = []
    photos = []
    for item in items:
        payload = item.payload
        if payload["text"]:
            texts.append(payload["text"])
        media = payload["media"]
        if media and media["kind"] == "photo":
            photos.append(PostPhoto(photo_id=int(media["id"]), message_id=item.message_id))

    return cls(
        channel_id=first.channel_id,
        grouped_id=int(grouped_id) if grouped_id is not None else None,
        text="\n\n".join(texts),
        photos=tuple(photos),
        source_url=first.payload["source_url"],
        snapshots=items,
    )

def start_thread() -> None:
    Thread(target=from_messages, daemon=True).start()

def queue_put(items: list) -> None:
    queue_posts.put(items)

def from_messages():
    while True:
        items = tuple(queue_posts.get())
        if not items:
            raise ValueError("Для поста нужно хотя бы одно сообщение")
        first = items[0]
        grouped_id = first.grouped_id
        if grouped_id is None and len(items) != 1:
            raise ValueError("Одиночный пост содержит ровно одно сообщение")
        if len({item.id for item in items}) != len(items):
            raise ValueError("Сообщения поста не должны повторяться")

        text = first.message
        photos = []
        for item in items:
            media = item.media
            if media and media.photo:
                photos.append(PostPhoto(photo_id=int(media.photo.id), message_id=item.id))

        message = Message(
            channel_id=first.chat_id,
            last_message_id = items[-1].id,
            grouped_id=int(grouped_id) if grouped_id is not None else None,
            message_len = len(items),
            text=text,
            photos=tuple(photos)
        )
        #TODO функция добавления поста в базу данных
        queue_posts.task_done()

