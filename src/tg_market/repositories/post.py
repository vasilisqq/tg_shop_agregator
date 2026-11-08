from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from tg_market.db.models import Channel, Message, Post, PostMessage
from tg_market.repositories._sql import insert
from tg_market.schemas.post import PostData


class PostRepository:
    """Запросы и связи публикаций; фиксацией транзакций управляет вызывающий сервис."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(
        self, channel_id: int, message_id: int, grouped_id: int | None,
    ) -> Post | None:
        # Одиночный пост определяется постоянной связью, альбом — ID группы внутри канала.
        if grouped_id is None:
            row = await self.get_for_message(channel_id, message_id, for_update=True)
            if row is not None and row.grouped_id is not None:
                raise ValueError("Сообщение уже принадлежит другой публикации")
            return row
        query = select(Post).where(
            Post.channel_id == channel_id, Post.grouped_id == grouped_id, Post.parent_id.is_(None),
        )
        return await self.session.scalar(query.with_for_update())

    @staticmethod
    def _values(post: PostData) -> dict:
        return {
            "channel_id": post.channel_id, "grouped_id": post.grouped_id,
            "last_update": post.last_update, "deleted": False,
        }

    async def get_or_create(self, post: PostData) -> Post:
        """Сохранить тот же UUID при повторном чтении одиночного поста или альбома."""
        row = await self.get(post.channel_id, post.last_message_id, post.grouped_id)
        if row is not None:
            return row
        statement = insert(self.session, Post).values(**self._values(post))
        row = await self.session.scalar(statement.on_conflict_do_nothing(
            index_elements=["channel_id", "grouped_id"],
            index_where=Post.parent_id.is_(None),
        ).returning(Post))
        if row is None:
            row = await self.get(post.channel_id, post.last_message_id, post.grouped_id)
        if row is None:
            raise ValueError("Сообщение уже принадлежит другой публикации")
        return row

    @classmethod
    def update(cls, row: Post, post: PostData) -> None:
        for key, value in cls._values(post).items():
            setattr(row, key, value)

    @staticmethod
    def mark_deleted(row: Post, observed_at: datetime) -> None:
        # UUID и связи сохраняются; граница и ссылка вычисляются из известных сообщений.
        row.deleted = True
        row.last_update = observed_at

    async def link_messages(self, post: Post, message_ids: Collection[int]) -> None:
        """Закрепить каждый ID за единственным постом без переназначения чужих сообщений."""
        if post.parent_id is not None:
            raise ValueError("Исходные сообщения закрепляются за родительской публикацией")
        ids = sorted(set(message_ids))
        await self.session.execute(insert(self.session, PostMessage).values([
            {"channel_id": post.channel_id, "message_id": message_id, "post_id": post.id}
            for message_id in ids
        ]).on_conflict_do_nothing(index_elements=["channel_id", "message_id"]))
        # ON CONFLICT допускает повтор своей связи; проверка ниже выявляет чужого владельца.
        linked = await self.session.scalar(select(func.count()).select_from(PostMessage).where(
            PostMessage.channel_id == post.channel_id, PostMessage.message_id.in_(ids),
            PostMessage.post_id == post.id,
        ))
        if linked != len(ids):
            raise ValueError("Сообщение уже принадлежит другой публикации")

    @staticmethod
    def _with_messages(query):
        # Один SELECT сохраняет согласованность агрегата и его состава при конкурентной правке.
        return query.options(
            joinedload(Post.messages).load_only(
                Message.message_id, Message.deleted, Message.text, raiseload=True,
            ).joinedload(Message.photos),
            joinedload(Post.parent).joinedload(Post.messages).load_only(
                Message.message_id, Message.deleted, Message.text, raiseload=True,
            ).joinedload(Message.photos),
            joinedload(Post.channel).load_only(Channel.username, raiseload=True),
        )

    async def get_for_message(
        self, channel_id: int, message_id: int, *, for_update: bool = False,
        with_messages: bool = False,
    ) -> Post | None:
        query = select(Post).join(PostMessage).where(
            PostMessage.channel_id == channel_id, PostMessage.message_id == message_id,
        )
        if for_update:
            query = query.with_for_update(of=Post)
        if with_messages:
            query = self._with_messages(query)
        result = await self.session.execute(query)
        return result.unique().scalar_one_or_none()

    async def get_by_id(self, post_id: UUID) -> Post | None:
        result = await self.session.execute(self._with_messages(select(Post).where(
            Post.id == post_id,
        )))
        return result.unique().scalar_one_or_none()

    async def children(self, parent_id: UUID) -> list[Post]:
        query = select(Post).where(Post.parent_id == parent_id).order_by(Post.item_number, Post.id)
        result = await self.session.scalars(query.with_for_update(of=Post))
        return list(result.unique())

    async def family(self, parent_id: UUID) -> list[Post]:
        # Исходник и пункты должны принадлежать одной редакции даже при READ COMMITTED.
        query = select(Post).where(
            (Post.id == parent_id) | (Post.parent_id == parent_id),
        ).order_by(Post.item_number, Post.id)
        result = await self.session.scalars(self._with_messages(query).execution_options(
            populate_existing=True,
        ))
        return list(result.unique())

    async def list_recent(
        self, *, channel_id: int | None = None, limit: int = 20,
        include_deleted: bool = False,
    ) -> list[Post]:
        query = select(Post).where(Post.is_container.is_(False)).order_by(
            Post.last_update.desc(), func.coalesce(Post.parent_id, Post.id).desc(),
            Post.item_number, Post.id.desc(),
        )
        if channel_id is not None:
            query = query.where(Post.channel_id == channel_id)
        if not include_deleted:
            query = query.where(Post.deleted.is_(False))
        result = await self.session.scalars(self._with_messages(query.limit(limit)))
        return list(result.unique())

    async def counts(self, channel_id: int) -> tuple[int, int]:
        """Карточки считаются отдельно; общее исходное сообщение учитывается один раз."""
        posts = select(func.count()).select_from(Post).where(
            Post.channel_id == channel_id, Post.deleted.is_(False), Post.is_container.is_(False),
        ).scalar_subquery()
        messages = select(func.count()).select_from(Post).join(PostMessage).join(Message).where(
            Post.channel_id == channel_id, Post.deleted.is_(False), Message.deleted.is_(False),
        ).scalar_subquery()
        result = await self.session.execute(select(posts, messages))
        return tuple(result.one())
