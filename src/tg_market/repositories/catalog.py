from datetime import datetime
from uuid import UUID

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from tg_market.db.models import Channel, Message, Post, PostMessage


class CatalogRepository:
    """Чтение карточек по дате оригинала, включая отдельные пункты альбомов."""

    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _visible():
        classification = Post.data["classification"].as_string()
        return and_(
            Post.deleted.is_(False), Post.is_container.is_(False),
            or_(classification.is_(None), classification == "product"),
            ~cast(Post.split_issues, String).contains("unresolved_split"),
        )

    @classmethod
    def _query(cls):
        dates = select(
            PostMessage.post_id,
            func.min(func.coalesce(
                Message.published_at, Message.source_at, Message.observed_at,
            )).label("published_at"),
        ).join(Message).group_by(PostMessage.post_id).subquery()
        query = select(Post, dates.c.published_at).join(
            dates, dates.c.post_id == func.coalesce(Post.parent_id, Post.id),
        ).where(cls._visible()).options(
            joinedload(Post.messages).joinedload(Message.photos),
            joinedload(Post.parent).joinedload(Post.messages).joinedload(Message.photos),
            joinedload(Post.channel),
        )
        return query, dates.c.published_at

    @staticmethod
    def _matches(column, term: str):
        normalized = func.replace(func.lower(func.coalesce(column, "")), "ё", "е")
        return normalized.contains(term, autoescape=True)

    async def list_products(
        self, *, q: str, channel_id: int | None, limit: int,
        before: tuple[datetime, UUID] | None,
    ) -> list[tuple[Post, datetime]]:
        query, published_at = self._query()
        if channel_id is not None:
            query = query.where(Post.channel_id == channel_id)
        for term in q.split():
            # У пункта ищем только его собственный текст: соседние товары не совпадают.
            query = query.where(or_(
                *(self._matches(Post.data[field].as_string(), term)
                  for field in ("title", "description", "size")),
                self._matches(Post.item["text"].as_string(), term),
                and_(Post.parent_id.is_(None), Post.messages.any(and_(
                    Message.deleted.is_(False), self._matches(Message.text, term),
                ))),
            ))
        if before is not None:
            date, post_id = before
            query = query.where(or_(
                published_at < date, and_(published_at == date, Post.id < post_id),
            ))
        rows = await self.session.execute(query.order_by(
            published_at.desc(), Post.id.desc(),
        ).limit(limit))
        return [(row, date) for row, date in rows.unique()]

    async def get_product(self, post_id: UUID) -> tuple[Post, datetime] | None:
        query, _ = self._query()
        result = await self.session.execute(query.where(Post.id == post_id))
        row = result.unique().one_or_none()
        return (row[0], row[1]) if row is not None else None

    async def list_channels(self) -> list[Channel]:
        result = await self.session.scalars(select(Channel).join(Post).where(
            self._visible(),
        ).distinct().order_by(Channel.title, Channel.id))
        return list(result)
