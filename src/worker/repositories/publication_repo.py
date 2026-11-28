from collections.abc import Collection
from datetime import datetime
from typing import NamedTuple
from uuid import UUID, uuid4

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from worker.database.models import Message, Publication, PublicationPhoto


class PublicationSource(NamedTuple):
    first_message_id: int
    grouped_id: int | None
    versions: dict[int, datetime | None]


class PublicationRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self,
        channel_id: int,
        first_message_id: int,
        grouped_id: int | None,
        published_at: datetime | None,
        text_type: str,
        *,
        pricing_checked: bool = False,
    ) -> UUID | None:
        stmt = (
            insert(Publication)
            .values(
                id=uuid4(),
                channel_id=channel_id,
                first_message_id=first_message_id,
                grouped_id=grouped_id,
                published_at=published_at,
                text_type=text_type,
                pricing_checked=pricing_checked,
            )
            .on_conflict_do_nothing()
            .returning(Publication.id)
        )
        return await self.db.scalar(stmt)

    def add_photos(self, photos: list[PublicationPhoto]) -> None:
        self.db.add_all(photos)

    async def find(
        self, channel_id: int, ids: Collection[int], grouped_id: int | None
    ) -> Publication | None:
        source = Publication.messages.any(Message.id.in_(ids))
        if grouped_id is not None:
            source = or_(source, Publication.grouped_id == grouped_id)
        result = await self.db.scalars(
            select(Publication)
            .where(Publication.channel_id == channel_id, source)
            .options(
                selectinload(Publication.messages),
                selectinload(Publication.posts),
                selectinload(Publication.photos),
            )
        )
        return result.one_or_none()

    async def list_sources(
        self, channel_id: int, after_id: int, *, limit: int
    ) -> list[PublicationSource]:
        statement = (
            select(Publication)
            .where(
                Publication.channel_id == channel_id,
                Publication.first_message_id > after_id,
                Publication.messages.any(Message.deleted.is_(False)),
            )
            .order_by(Publication.first_message_id)
            .limit(limit)
            .options(selectinload(Publication.messages))
        )
        return [
            PublicationSource(
                publication.first_message_id,
                publication.grouped_id,
                {m.id: m.edit_date for m in publication.messages if not m.deleted},
            )
            for publication in await self.db.scalars(statement)
            if publication.first_message_id is not None
        ]
