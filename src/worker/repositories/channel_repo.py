from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import insert, select
from worker.database.models.channels import Channel 


class ChannelRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create_channel(self, id, title: str, *, username: str | None = None):
        if await self.get_channel_by_id(id):
            raise ValueError
        stmt = insert(Channel).values(id=id, title=title, username=username)
        await self.db.execute(stmt)


    async def get_channel_by_id(self, id):
        channel = await self.db.get(Channel, id)
        return channel