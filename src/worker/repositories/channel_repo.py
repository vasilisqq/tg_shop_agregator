from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from worker.database.models.channels import Channel


class ChannelRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def upsert(self, id, title: str, username: str):
        stmt = insert(Channel).values(id=id, title=title, username=username)
        stmt = stmt.on_conflict_do_update(
            index_elements=[Channel.id],
            set_={
                "title": stmt.excluded.title,
                "username": stmt.excluded.username,
                "is_active": True,
            },
        )
        await self.db.execute(stmt)

    async def get_channel_by_id(self, id):
        channel = await self.db.get(Channel, id)
        return channel

    async def disactivate_channel(self, channel_id):
        stmt = update(Channel).where(Channel.id == channel_id).values(is_active=False)
        await self.db.execute(stmt)

    async def change_watermark(self, channel_id: int, watermark: int):
        stmt = (
            update(Channel)
            .where(Channel.id == channel_id)
            .values(high_watermark=watermark)
        )
        await self.db.execute(stmt)
