from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.db.database import Database
from tg_market.db.models import Post as StoredPost
from tg_market.repositories import ChannelRepository, MessageRepository, PostRepository
from tg_market.schemas.message import Message
from tg_market.schemas.post import PostData, PostRead
from tg_market.schemas.types import as_utc
from tg_market.services.message import IngestResult, MessageService
from tg_market.telegram.post import Post, post_fields


class PostChangedDuringRead(RuntimeError):
    """Публикацию нужно перечитать перед повторной попыткой сохранения."""


class PostService:
    """Сохранять публикацию и постоянные связи с исходными сообщениями как одно целое."""

    def __init__(self, database: Database):
        self.database = database
        self.messages = MessageService(database)

    async def save(
        self, post: Post, *, observations: Sequence[Message] | None = None,
    ) -> PostData | None:
        """Атомарно сохранить публикацию и её исходные сообщения."""
        items = post.snapshots if observations is None else observations
        # Каждому выбранному ID соответствует снимок или подтверждённое удаление.
        if (
            len(items) != post.message_len
            or {item.message_id for item in items} != set(post.message_ids)
            or any(item.channel_id != post.channel_id for item in items)
        ):
            raise ValueError("Сверка должна содержать все сообщения выбранного поста")
        async with self.database.transaction() as session:
            # В PostgreSQL блокировка канала упорядочивает запись постов между процессами.
            await ChannelRepository(session).get(post.channel_id, for_update=True)
            for item in items:
                result = await self.messages.ingest_in_session(session, item)
                if result.needs_reconcile:
                    # Откатится весь альбом, включая уже применённые сообщения.
                    raise PostChangedDuringRead("Публикация изменилась во время чтения")
            # Источники должны попасть в БД до создания ссылающихся на них связей.
            await session.flush()
            posts = PostRepository(session)
            row = await posts.get_or_create(post)
            message_ids = set(post.message_ids)
            if post.grouped_id is not None:
                # Live-снимки могут прийти до того, как история впервые соберёт этот альбом.
                message_ids.update(await MessageRepository(session).unlinked_for_group(
                    post.channel_id, post.grouped_id,
                ))
            # Включаем ID из исходного чтения даже при удалении до первого сохранения.
            await posts.link_messages(row, message_ids)
            # Собираем из принятых версий: старый снимок не должен вернуть удалённое фото.
            return await self._refresh(session, row)

    async def capture(
        self, item: Message, *, create_post: bool = False,
    ) -> tuple[IngestResult, UUID | None]:
        """Применить событие и обновить либо создать публикацию одной транзакцией."""
        async with self.database.transaction() as session:
            await ChannelRepository(session).get(item.channel_id, for_update=True)
            result = await self.messages.ingest_in_session(session, item)
            await session.flush()
            posts = PostRepository(session)
            row = await posts.get_for_message(item.channel_id, item.message_id, for_update=True)
            if row is None:
                # Используем принятую версию источника: поздняя правка не должна вернуть
                # старый текст или создать пост из уже удалённого сообщения.
                source = await MessageRepository(session).get(item.channel_id, item.message_id)
                grouped_id = source.grouped_id
                if grouped_id is not None:
                    row = await posts.get(item.channel_id, item.message_id, grouped_id)
                if row is None:
                    if not create_post or source.deleted:
                        return result, None
                    row = await posts.get_or_create(PostData(**post_fields([source])))
                message_ids = {item.message_id}
                if grouped_id is not None:
                    message_ids.update(await MessageRepository(session).unlinked_for_group(
                        item.channel_id, grouped_id,
                    ))
                await posts.link_messages(row, message_ids)
            await self._refresh(session, row)
            return result, row.id

    @staticmethod
    async def _refresh(session: AsyncSession, row: StoredPost) -> PostData | None:
        """Пересобрать публикацию только из принятых версий её сообщений."""
        posts = PostRepository(session)
        sources = await MessageRepository(session).for_post(row.id)
        active = [source for source in sources if not source.deleted]
        if not active:
            posts.mark_deleted(row, max(as_utc(source.observed_at) for source in sources))
            return None
        channel = await ChannelRepository(session).get(row.channel_id)
        values = post_fields(active, username=channel.username)
        # Удаление части альбома тоже меняет пост, даже без правок оставшихся сообщений.
        values["last_update"] = max([
            values["last_update"],
            *(as_utc(source.observed_at) for source in sources if source.deleted),
        ])
        post = PostData(**values)
        if post.grouped_id != row.grouped_id:
            raise ValueError("Telegram изменил принадлежность сообщения альбому")
        posts.update(row, post)
        return post

    async def get_for_message(self, channel_id: int, message_id: int) -> PostRead | None:
        """Найти публикацию по любому её сообщению, в том числе уже удалённому."""
        async with self.database.session() as session:
            row = await PostRepository(session).get_for_message(
                channel_id, message_id, with_messages=True,
            )
            return PostRead.model_validate(row) if row is not None else None

    async def list_posts(
        self, *, channel_id: int | None = None, limit: int = 20,
        include_deleted: bool = False,
    ) -> list[PostRead]:
        async with self.database.session() as session:
            rows = await PostRepository(session).list_recent(
                channel_id=channel_id, limit=limit, include_deleted=include_deleted,
            )
            return [PostRead.model_validate(row) for row in rows]

    async def counts(self, channel_id: int) -> tuple[int, int]:
        async with self.database.session() as session:
            return await PostRepository(session).counts(channel_id)
