from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.db.models import Message


class MessageRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(
        self, channel_id: int, message_id: int, *, for_update: bool = False,
    ) -> Message | None:
        return await self.session.get(
            Message, (channel_id, message_id), with_for_update=for_update,
        )

    def add(self, message: Message) -> None:
        self.session.add(message)

    async def active_ids(self, channel_id: int) -> list[int]:
        result = await self.session.scalars(select(Message.message_id).where(
            Message.channel_id == channel_id, Message.deleted.is_(False),
        ).order_by(Message.message_id))
        return list(result)

    async def list_recent(
        self, *, channel_id: int | None = None, limit: int = 20,
        include_deleted: bool = False,
    ) -> list[Message]:
        query = select(Message).order_by(Message.observed_at.desc(), Message.message_id.desc())
        if channel_id is not None:
            query = query.where(Message.channel_id == channel_id)
        if not include_deleted:
            query = query.where(Message.deleted.is_(False))
        rows = await self.session.scalars(query.limit(limit))
        return list(rows)
