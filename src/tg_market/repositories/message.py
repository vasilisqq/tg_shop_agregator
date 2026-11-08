from collections.abc import Collection
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from tg_market.db.models import Message, PostMessage


class MessageRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(
        self, channel_id: int, message_id: int, *, for_update: bool = False,
    ) -> Message | None:
        query = select(Message).options(joinedload(Message.photos)).where(
            Message.channel_id == channel_id, Message.message_id == message_id,
        )
        if for_update:
            query = query.with_for_update(of=Message)
        result = await self.session.execute(query)
        return result.unique().scalar_one_or_none()

    async def for_post(self, post_id: UUID) -> list[Message]:
        """Все связанные сообщения, включая маркеры удаления."""
        query = select(Message).options(joinedload(Message.photos)).join(PostMessage).where(
            PostMessage.post_id == post_id,
        )
        rows = await self.session.scalars(query.order_by(Message.message_id))
        return list(rows.unique())

    async def by_ids(self, channel_id: int, message_ids: Collection[int]) -> list[Message]:
        query = select(Message).options(joinedload(Message.photos)).where(
            Message.channel_id == channel_id, Message.message_id.in_(message_ids),
        ).order_by(Message.message_id)
        rows = await self.session.scalars(query)
        return list(rows.unique())

    async def unlinked_for_group(self, channel_id: int, grouped_id: int) -> list[int]:
        """Подхватить снимки альбома, полученные до первого сохранения публикации."""
        query = select(Message.message_id).outerjoin(PostMessage).where(
            Message.channel_id == channel_id,
            Message.grouped_id == grouped_id,
            PostMessage.post_id.is_(None),
        )
        return list(await self.session.scalars(query))

    async def for_group(self, channel_id: int, grouped_id: int) -> list[Message]:
        rows = await self.session.scalars(select(Message).options(joinedload(Message.photos)).where(
            Message.channel_id == channel_id, Message.grouped_id == grouped_id,
        ).order_by(Message.message_id))
        return list(rows.unique())

    async def active_ids(self, channel_id: int) -> list[int]:
        result = await self.session.scalars(select(Message.message_id).where(
            Message.channel_id == channel_id, Message.deleted.is_(False),
        ).order_by(Message.message_id))
        return list(result)

    async def list_recent(
        self, *, channel_id: int | None = None, limit: int = 20,
        include_deleted: bool = False,
    ) -> list[Message]:
        query = select(Message).options(
            joinedload(Message.channel), joinedload(Message.photos),
        ).order_by(
            Message.observed_at.desc(), Message.message_id.desc(),
        )
        if channel_id is not None:
            query = query.where(Message.channel_id == channel_id)
        if not include_deleted:
            query = query.where(Message.deleted.is_(False))
        rows = await self.session.scalars(query.limit(limit))
        return list(rows.unique())
