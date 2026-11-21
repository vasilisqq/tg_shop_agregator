import base64
import io

from telethon import TelegramClient, errors
from telethon.tl.functions.channels import (
    GetParticipantRequest,
    JoinChannelRequest,
    LeaveChannelRequest,
)
from telethon.tl.types import Channel, InputPeerSelf
from telethon.utils import get_peer_id

from worker.exceptions import *
from worker.schemas.image import ImageSnap


class TelegramClientService:
    def __init__(self, client: TelegramClient):
        self.client = client

    async def check_connection(self):
        if self.client is None:
            return "Сессия не авторизована"
        try:
            me = await self.client.get_me()
            if me is not None:
                return f"Сессия: id -  {me.id} username - {(me.username or '')}"
            return "Сессия не авторизована"
        except:
            return "Ошибка доступа к сессии telegram (сам сервис в порядке)"

    async def download_image(self, media):
        buffer = io.BytesIO()
        await self.client.download_media(media, file=buffer)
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
        return ImageSnap(bytes=buffer, base64=photo_url, image_id=media.photo.id)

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
                    channel=channel,
                    participant=InputPeerSelf(),
                )
            )
            return True

        except errors.UserNotParticipantError:
            return False

    async def join_channel(self, channel_username: str):
        channel = await self.get_channel(channel_username)
        is_subscribed = await self.is_subscribed(channel)

        if is_subscribed:
            raise AlreadySubscribedError("Воркер уже подписан на этот канал")

        try:
            await self.client(JoinChannelRequest(channel))
            return channel

        except errors.RPCError as e:
            raise TelegramOperationError(f"Не удалось вступить в канал: {e}") from e

    async def leave_channel(self, channel_username: str):
        channel = await self.get_channel(channel_username)
        is_subscribed = await self.is_subscribed(channel)

        if is_subscribed:
            await self.client(LeaveChannelRequest(channel))

        return channel

    def get_peer_id(self, channel: Channel):
        return get_peer_id(channel)

    def get_client(self):
        return self.client
