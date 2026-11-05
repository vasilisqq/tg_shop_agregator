from collections.abc import Collection
from datetime import datetime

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
            Post.channel_id == channel_id, Post.grouped_id == grouped_id,
        )
        return await self.session.scalar(query.with_for_update())

    @staticmethod
    def _values(post: PostData) -> dict:
        return {
            "channel_id": post.channel_id, "grouped_id": post.grouped_id,
            "text": post.text, "last_update": post.last_update, "deleted": False,
        }

    async def get_or_create(self, post: PostData) -> Post:
        """Сохранить тот же UUID при повторном чтении одиночного поста или альбома."""
        row = await self.get(post.channel_id, post.last_message_id, post.grouped_id)
        if row is not None:
            return row
        statement = insert(self.session, Post).values(**self._values(post))
        row = await self.session.scalar(statement.on_conflict_do_nothing(
            index_elements=["channel_id", "grouped_id"],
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
        row.text = ""
        row.last_update = observed_at

    async def link_messages(self, post: Post, message_ids: Collection[int]) -> None:
        """Закрепить каждый ID за единственным постом без переназначения чужих сообщений."""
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
                Message.message_id, Message.deleted, Message.photo_id, Message.photo_url,
                raiseload=True,
            ),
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

    async def list_recent(
        self, *, channel_id: int | None = None, limit: int = 20,
        include_deleted: bool = False,
    ) -> list[Post]:
        query = select(Post).order_by(Post.last_update.desc(), Post.id.desc())
        if channel_id is not None:
            query = query.where(Post.channel_id == channel_id)
        if not include_deleted:
            query = query.where(Post.deleted.is_(False))
        result = await self.session.scalars(self._with_messages(query.limit(limit)))
        return list(result.unique())

    async def counts(self, channel_id: int) -> tuple[int, int]:
        """Число активных публикаций и входящих в них сообщений."""
        result = await self.session.execute(select(
            func.count(func.distinct(Post.id)), func.count(Message.message_id),
        ).select_from(Post).join(PostMessage).join(Message).where(
            Post.channel_id == channel_id, Post.deleted.is_(False), Message.deleted.is_(False),
        ))
        posts, messages = result.one()
        return posts, messages
