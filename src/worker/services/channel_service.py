import asyncio

from worker.db import get_db
from worker.exceptions import *
from worker.observer import Observer
from worker.repositories.channel_repo import ChannelRepository
from worker.services.telegram_client_service import TelegramClientService


class ChannelService:
    def __init__(self, db, client_service: TelegramClientService = None):
        self.db = db
        self.channel_repository = ChannelRepository(db)
        self.client_service = client_service

    async def join_channel(self, channel_username: str):
        channel = await self.client_service.join_channel(channel_username)
        await self.channel_repository.upsert(
            self.client_service.get_peer_id(channel),
            channel.title,
            channel.username,
        )
        observer = Observer(self.client_service)
        asyncio.create_task(observer.synchronize_channel(channel))

        return "Воркер успешно подписался"

    async def leave_channel(self, channel_username: str):
        channel = await self.client_service.leave_channel(channel_username)
        await self.channel_repository.disactivate_channel(
            self.client_service.get_peer_id(channel)
        )

        return "воркер отписался от канала"
    
    async def change_watermark(self, channel_id: int, message_id: int):
        await self.channel_repository.change_watermark(channel_id, message_id)
