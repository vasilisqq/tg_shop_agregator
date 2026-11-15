from functools import wraps

from telethon import errors
from telethon.tl.functions.channels import (
    GetParticipantRequest,
    JoinChannelRequest,
    LeaveChannelRequest,
)
from telethon.tl.types import Channel, InputPeerSelf
from telethon.utils import get_peer_id

from worker.db import get_db
from worker.exceptions import *
from worker.repositories.channel_repo import ChannelRepository

import asyncio
from worker.observer import synchronize_channel

def with_channel_repo(func):
    @wraps(func)
    async def wrapper(self, *args, **kwargs):
        async with get_db() as session:
            repo = ChannelRepository(session)
            return await func(
                self,
                *args,
                repo=repo,
                **kwargs,
            )

    return wrapper


class ChannelService:
    def __init__(self, client):
        self.client = client

    @with_channel_repo
    async def join_channel(self, channel_username: str, *, repo):
        try:
            channel = await self.client.get_entity(channel_username)
        except ValueError:
            raise ChannelNotFoundError("Канал не найден")

        if not isinstance(channel, Channel):
            raise NotAChannelError("Указан не канал")

        try:
            await self.client(
                GetParticipantRequest(channel=channel, participant=InputPeerSelf())
            )
            raise AlreadySubscribedError("Воркер уже подписан на этот канал")
        except errors.UserNotParticipantError:
            try:
                await self.client(JoinChannelRequest(channel))

            except errors.RPCError as e:
                raise TelegramOperationError(f"Не удалось вступить в канал: {e}") from e

        await repo.upsert(
            get_peer_id(channel),
            channel.title,
            channel.username,
        )
        asyncio.create_task(synchronize_channel(self.client, channel))
        return "Воркер успешно подписался"

    @with_channel_repo
    async def leave_channel(self, channel_username: str, *, repo):
        try:
            channel = await self.client.get_entity(channel_username)
            if not isinstance(channel, Channel):
                return "указан не канал"
            await self.client(
                GetParticipantRequest(channel=channel, participant=InputPeerSelf())
            )
            await self.client(LeaveChannelRequest(channel))
            channel_id = get_peer_id(channel)
            await repo.disactivate_channel(channel_id)
            return "воркер отписался от канала"
        except ValueError:
            return "такого канала не существует"
        except errors.UserNotParticipantError:
            return "воркер не был подписал на этот канал"
