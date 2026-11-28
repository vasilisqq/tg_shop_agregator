import asyncio
from typing import Literal

from telethon.tl import types as tl
from telethon.tl.functions.messages import GetRichMessageRequest
from telethon.tl.patched import Message as TelegramMessage
from telethon.utils import get_peer_id

from worker.exceptions import SyncStartError
from worker.llm import analyze_images, analyze_text, analyze_type
from worker.repositories.channel_repo import ChannelRepository
from worker.schemas.messages import MessageSnap
from worker.services.message_service import MessageService
from worker.services.post_service import PostService
from worker.services.telegram_client_service import TelegramClientService


class Observer:
    def __init__(self, client_service: TelegramClientService):
        self.client_service = client_service
        self.client = client_service.get_client()
        self.posts_semaphore = asyncio.Semaphore(5)

    async def get_sync_offset(
        self, channel_id: int, from_message_id: int | None
    ) -> int:
        from worker.db import get_db

        async with get_db() as session:
            saved = await ChannelRepository(session).get_channel_by_id(channel_id)
            if saved is None or not saved.is_active:
                raise SyncStartError("Сначала подключи канал: /join @username.")
            watermark = saved.high_watermark

        if watermark is not None:
            if from_message_id is not None:
                raise SyncStartError(
                    "Для продолжения используй /sync без начального поста."
                )
            return watermark
        if from_message_id is None:
            raise SyncStartError("Укажи начальный пост: /sync @username 1500.")
        if not 1 <= from_message_id <= 2**31 - 1:
            raise SyncStartError("Некорректный ID начального поста.")
        return from_message_id - 1

    async def synchronize_channel(
        self, channel: tl.Channel, *, from_message_id: int | None = None
    ) -> None:
        channel_id = get_peer_id(channel)
        offset_id = await self.get_sync_offset(channel_id, from_message_id)
        peer = await self.client.get_input_entity(channel)
        album: list[MessageSnap] = []
        found_post = False
        async for message in self.client.iter_messages(
            peer, reverse=True, offset_id=offset_id
        ):
            if not isinstance(message, TelegramMessage):
                continue
            # An explicit start can land in the middle of the first album.
            if (
                not found_post
                and from_message_id is not None
                and offset_id > 0
                and message.grouped_id is not None
            ):
                earlier = await self._album_prefix(peer, message)
                album = [
                    await self._snapshot(item, channel_id, peer) for item in earlier
                ]
            found_post = True

            if album and message.grouped_id != album[0].grouped_id:
                await self.make_post(album)
                album = []

            snapshot = await self._snapshot(message, channel_id, peer)
            if snapshot.grouped_id is None:
                await self.make_post([snapshot])
            else:
                album.append(snapshot)

        if album:
            await self.make_post(album)
        if not found_post and from_message_id == 1:
            await self._advance_watermark(channel_id, 0)

    async def _album_prefix(
        self, peer: tl.TypeInputPeer, first_message: TelegramMessage
    ) -> list[TelegramMessage]:
        earlier: list[TelegramMessage] = []
        async for message in self.client.iter_messages(
            peer, reverse=False, offset_id=first_message.id
        ):
            if not isinstance(message, TelegramMessage):
                continue
            if message.grouped_id != first_message.grouped_id:
                break
            earlier.append(message)
        earlier.reverse()
        return earlier

    async def _snapshot(
        self, message: TelegramMessage, channel_id: int, peer: tl.TypeInputPeer
    ) -> MessageSnap:
        rich = message.rich_message
        if rich is not None and rich.part:
            result = await self.client(GetRichMessageRequest(peer=peer, id=message.id))
            rich = next(
                (
                    item.rich_message
                    for item in getattr(result, "messages", ())
                    if isinstance(item, TelegramMessage) and item.id == message.id
                ),
                None,
            )
            if rich is None or rich.part:
                raise RuntimeError(f"Не получен полный Rich Message {message.id}")

        text = message.text or message.raw_text or ""
        if rich is not None:
            rich_caption, images = _parse_rich(rich)
            text = rich_caption or text
        else:
            media = message.media
            images = (
                [media]
                if isinstance(media, tl.MessageMediaPhoto)
                and isinstance(media.photo, tl.Photo)
                else []
            )

        return MessageSnap(
            id=message.id,
            channel_id=channel_id,
            grouped_id=message.grouped_id,
            text=text,
            images=images,
            published_at=message.date,
        )

    async def _advance_watermark(self, channel_id: int, message_id: int) -> None:
        from worker.db import get_db

        async with get_db() as session:
            await ChannelRepository(session).change_watermark(channel_id, message_id)

    async def make_post(self, messages: list[MessageSnap]) -> None:
        if not messages:
            return

        async with self.posts_semaphore:
            text = "\n".join(
                message.text
                for message in messages
                if message.text and message.text.strip()
            )
            if text:
                category = (await analyze_type(text)).text_type
                if category == "cloth_description":
                    await self.analyze_clothes_description(text, category, messages)
                    return

            # Пока сохраняем только cloth_description с текстом.
            await self._advance_watermark(messages[0].channel_id, messages[-1].id)

    async def analyze_clothes_description(
        self,
        text: str,
        message_category: Literal["cloth_description"],
        messages: list[MessageSnap],
    ) -> None:
        from worker.db import get_db
        from worker.s3 import s3_put_image

        analyzed_text = await analyze_text(text, message_category)
        medias = await asyncio.gather(
            *(
                self.client_service.download_image(photo)
                for msg in messages
                for photo in msg.images
            )
        )
        analyzed_images = await analyze_images(medias)
        await asyncio.gather(
            *(
                asyncio.to_thread(
                    s3_put_image,
                    media.bytes,
                    messages[0].channel_id,
                    messages[0].id,
                    media.image_id,
                )
                for media in medias
            )
        )
        async with get_db() as session:
            post_service = PostService(session)
            message_service = MessageService(session)

            post_id = await post_service.create_post(
                messages[0].channel_id,
                analyzed_images.clothes_type,
                analyzed_text,
            )
            for message in messages:
                await message_service.create_message(
                    message.id, message.channel_id, post_id
                )
            await ChannelRepository(session).change_watermark(
                messages[0].channel_id, messages[-1].id
            )

    async def analyze_price(self, text, message_category):
        analyzed_text = await analyze_text(text, message_category)
        return analyzed_text


def _rich_text(node: tl.TypeRichText | str | None) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, tl.TextConcat):
        return "".join(_rich_text(part) for part in node.texts)
    if isinstance(node, tl.TextUrl):
        label = _rich_text(node.text)
        return f"{label} ({node.url})" if label and label != node.url else node.url
    return _rich_text(getattr(node, "text", None)) if node is not None else ""


def _parse_rich(rich: tl.RichMessage) -> tuple[str, list[tl.MessageMediaPhoto]]:
    photos = {photo.id: photo for photo in rich.photos if isinstance(photo, tl.Photo)}
    images: list[tl.MessageMediaPhoto] = []
    lines: list[str] = []

    def add(node: tl.TypeRichText | str | None) -> None:
        if text := _rich_text(node).strip():
            lines.append(text)

    def walk(block) -> None:
        add(getattr(block, "title", None))
        add(getattr(block, "text", None))

        if isinstance(block, tl.PageBlockPhoto):
            if (photo := photos.get(block.photo_id)) is not None:
                images.append(tl.MessageMediaPhoto(photo=photo, spoiler=block.spoiler))
        elif isinstance(block, tl.PageBlockCover):
            walk(block.cover)

        for field in ("blocks", "items"):
            for child in getattr(block, field, ()):
                walk(child)

        caption = getattr(block, "caption", None)
        if isinstance(caption, tl.PageCaption):
            add(caption.text)
            add(caption.credit)
        else:
            add(caption)

    for block in rich.blocks:
        walk(block)

    return "\n".join(lines), images
