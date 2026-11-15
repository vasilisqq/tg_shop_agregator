from telethon.tl.functions.channels import JoinChannelRequest, GetParticipantRequest
from telethon.tl.types import InputPeerSelf, Channel
from worker.db import get_db
from telethon import errors
from worker.repositories.channel_repo import ChannelRepository
from functools import wraps
from telethon.utils import get_peer_id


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
    async def join_channel(self, channel_username:str, *, repo):
        try:
            channel = await self.client.get_entity(channel_username)
            if not isinstance(channel,Channel):
                return "указан не канал"
            await self.client(
                GetParticipantRequest(
                    channel=channel,
                    participant=InputPeerSelf()))
            return "воркер уже подписан на этот канал"
        except ValueError:
            return "такого канала не существует"
        except errors.UserNotParticipantError:
            await self.client(JoinChannelRequest(channel))
            channel_id = get_peer_id(channel)
            await repo.create_channel(
                channel.id,                                 
                channel.title, 
                username=channel.username
            )
            return "воркер успешно подписался"