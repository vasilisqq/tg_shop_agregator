import base64
import io
from dataclasses import dataclass, field
from time import perf_counter

from telethon import TelegramClient, errors
from telethon.tl import types as tl
from telethon.tl.functions.channels import (
    GetMessagesRequest,
    GetParticipantRequest,
    JoinChannelRequest,
    LeaveChannelRequest,
)
from telethon.tl.patched import Message as TelegramMessage
from telethon.tl.types import Channel, InputPeerSelf
from telethon.utils import get_input_channel, get_peer_id

from worker.exceptions import (
    AlreadySubscribedError,
    ChannelNotFoundError,
    NotAChannelError,
    TelegramOperationError,
)
from worker.observability import EventLogger, elapsed_ms
from worker.schemas.image import ImageSnap

log = EventLogger(__name__)


@dataclass(slots=True)
class ChannelMessages:
    messages: dict[int, TelegramMessage] = field(default_factory=dict)
    deleted_ids: set[int] = field(default_factory=set)


def _input_channel(
    peer: Channel | tl.TypeInputPeer,
) -> tl.InputChannel | tl.InputChannelFromMessage:
    channel = get_input_channel(peer)
    if not isinstance(channel, (tl.InputChannel, tl.InputChannelFromMessage)):
        raise TypeError("Ожидался Telegram-канал")
    return channel


class TelegramClientService:
    def __init__(self, client: TelegramClient):
        self.client = client

    async def check_connection(self):
        if self.client is None:
            log.warning("telegram.ping", outcome="unavailable", reason="no_client")
            return "Сессия не авторизована"
        started = perf_counter()
        try:
            me = await self.client.get_me()
            if isinstance(me, tl.User):
                log.info(
                    "telegram.ping", outcome="ready", elapsed_ms=elapsed_ms(started)
                )
                return f"Сессия: id -  {me.id} username - {(me.username or '')}"
            log.warning("telegram.ping", outcome="unavailable", reason="not_authorized")
            return "Сессия не авторизована"
        except (errors.RPCError, OSError, ValueError) as error:
            log.warning(
                "telegram.ping",
                outcome="unavailable",
                error_type=type(error).__name__,
                elapsed_ms=elapsed_ms(started),
            )
            return "Ошибка доступа к сессии telegram (сам сервис в порядке)"

    async def download_image(self, media: tl.MessageMediaPhoto) -> ImageSnap:
        assert isinstance(media.photo, tl.Photo)
        started = perf_counter()
        photo_id = media.photo.id
        buffer = io.BytesIO()
        try:
            # Telethon supports raw media despite the narrower MessageLike annotation.
            await self.client.download_media(media, file=buffer)  # pyright: ignore[reportArgumentType]
        except Exception as error:
            log.warning(
                "telegram.photo",
                outcome="failed",
                photo_id=photo_id,
                error_type=type(error).__name__,
                elapsed_ms=elapsed_ms(started),
            )
            raise
        buffer.seek(0)
        image = buffer.getvalue()
        # 1. Получаем чистую Base64-строку без переносов \n
        raw_b64 = (
            base64.b64encode(image)
            .decode("utf-8")
            .replace("\n", "")
            .replace("\r", "")
            .strip()
        )

        # 2. Формируем валидный Data URL
        photo_url = f"data:image/jpeg;base64,{raw_b64}"
        log.debug(
            "telegram.photo",
            outcome="downloaded",
            photo_id=photo_id,
            bytes=len(image),
            elapsed_ms=elapsed_ms(started),
        )
        return ImageSnap(bytes=image, base64=photo_url, image_id=photo_id)

    async def fetch_channel_messages(
        self, peer: tl.TypeInputPeer, ids: tuple[int, ...]
    ) -> ChannelMessages:
        batch = ChannelMessages()
        if not ids:
            return batch
        try:
            result = await self.client(
                GetMessagesRequest(
                    _input_channel(peer), [tl.InputMessageID(id_) for id_ in ids]
                )
            )
        except errors.MessageIdsEmptyError:
            return batch
        if not isinstance(
            result,
            (
                tl.messages.ChannelMessages,
                tl.messages.Messages,
                tl.messages.MessagesSlice,
            ),
        ):
            return batch

        channel_id = get_peer_id(peer)
        requested = set(ids)
        # An omitted result is not evidence of deletion; require an explicit empty message for the ID.
        for message in result.messages:
            if message.id not in requested:
                continue
            if (
                message.peer_id is not None
                and get_peer_id(message.peer_id) != channel_id
            ):
                continue
            if isinstance(message, tl.MessageEmpty):
                batch.deleted_ids.add(message.id)
            elif isinstance(message, TelegramMessage):
                batch.messages[message.id] = message
        return batch

    async def get_channel(self, channel_username: str):
        try:
            entity = await self.client.get_entity(channel_username)

            if not isinstance(entity, Channel):
                raise NotAChannelError("Указан не канал")

            return entity

        except ValueError:
            raise ChannelNotFoundError("Канал не найден")

    async def is_subscribed(self, channel: Channel):
        try:
            await self.client(
                GetParticipantRequest(
                    channel=_input_channel(channel),
                    participant=InputPeerSelf(),
                )
            )
            return True

        except errors.UserNotParticipantError:
            return False

    async def join_channel(self, channel_username: str):
        channel = await self.get_channel(channel_username)
        channel_id = get_peer_id(channel)
        is_subscribed = await self.is_subscribed(channel)

        if is_subscribed:
            log.info(
                "telegram.join",
                outcome="skipped",
                reason="already_subscribed",
                channel_id=channel_id,
            )
            raise AlreadySubscribedError("Воркер уже подписан на этот канал")

        try:
            await self.client(JoinChannelRequest(_input_channel(channel)))
        except errors.RPCError as error:
            log.warning(
                "telegram.join",
                outcome="failed",
                channel_id=channel_id,
                error_type=type(error).__name__,
            )
            raise TelegramOperationError("Не удалось вступить в канал") from error
        log.info("telegram.join", outcome="subscribed", channel_id=channel_id)
        return channel

    async def leave_channel(self, channel_username: str):
        channel = await self.get_channel(channel_username)
        is_subscribed = await self.is_subscribed(channel)

        if is_subscribed:
            await self.client(LeaveChannelRequest(_input_channel(channel)))
        log.info(
            "telegram.leave",
            channel_id=get_peer_id(channel),
            outcome="unsubscribed" if is_subscribed else "skipped",
            reason=None if is_subscribed else "not_subscribed",
        )

        return channel

    def get_peer_id(self, channel: Channel):
        return get_peer_id(channel)

    def get_client(self):
        return self.client
