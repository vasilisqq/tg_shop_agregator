from sqlalchemy import func, or_, select, update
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

    async def get_channel_by_id(self, id: int) -> Channel | None:
        channel = await self.db.get(Channel, id)
        return channel

    async def disactivate_channel(self, channel_id):
        stmt = (
            update(Channel)
            .where(Channel.id == channel_id)
            .values(is_active=False, live_enabled=False)
        )
        await self.db.execute(stmt)

    async def list_live(self) -> list[Channel]:
        return list(
            await self.db.scalars(
                select(Channel).where(Channel.is_active, Channel.live_enabled)
            )
        )

    async def enable_live(self, channel_id: int, start_id: int | None) -> bool:
        statement = (
            update(Channel)
            .where(Channel.id == channel_id, Channel.is_active)
            .values(
                live_enabled=True,
                sync_start_id=func.coalesce(Channel.sync_start_id, start_id),
            )
            .returning(Channel.id)
        )
        return await self.db.scalar(statement) is not None

    async def change_watermark(self, channel_id: int, watermark: int):
        # Only history calls this; an album expanding backwards must not move the cursor back.
        stmt = (
            update(Channel)
            .where(
                Channel.id == channel_id,
                or_(
                    Channel.high_watermark.is_(None), Channel.high_watermark < watermark
                ),
            )
            .values(high_watermark=watermark)
        )
        await self.db.execute(stmt)
