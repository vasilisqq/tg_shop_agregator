from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.config import settings
from tg_market.db.database import Database
from tg_market.db.models import Post as StoredPost
from tg_market.repositories import ChannelRepository, MessageRepository, PostRepository
from tg_market.repositories.extraction import ExtractionRepository
from tg_market.repositories.pricing import PricingRepository
from tg_market.schemas.message import Message
from tg_market.schemas.post import PostData, PostRead
from tg_market.schemas.pricing import PricingEventRead
from tg_market.schemas.types import as_utc
from tg_market.services.message import IngestResult, MessageService
from tg_market.services.pricing import PricingService
from tg_market.services.splitting import refresh_split
from tg_market.telegram.post import Post, post_fields


class PostChangedDuringRead(RuntimeError):
    """Публикацию нужно перечитать перед повторной попыткой сохранения."""


class PostService:
    """Сохранять публикацию и постоянные связи с исходными сообщениями как одно целое."""

    def __init__(self, database: Database, *, pricing_timezone: str | None = None):
        self.database = database
        self.messages = MessageService(database)
        self.pricing = PricingService(pricing_timezone or settings.pricing_timezone)

    async def save(
        self, post: Post, *, observations: Sequence[Message] | None = None,
        post_filter: Callable[[PostData], str | None] | None = None,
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
            row = await posts.get(post.channel_id, post.last_message_id, post.grouped_id)
            message_ids = set(post.message_ids)
            if post.grouped_id is not None:
                # Live-снимки могут прийти до того, как история впервые соберёт этот альбом.
                message_ids.update(await MessageRepository(session).unlinked_for_group(
                    post.channel_id, post.grouped_id,
                ))
            if row is None:
                sources = await MessageRepository(session).by_ids(post.channel_id, message_ids)
                if await self.pricing.sync_supplement(session, sources) is not None:
                    return None
                if post_filter is not None:
                    active = [source for source in sources if not source.deleted]
                    if not active or post_filter(PostData(**post_fields(active))) is not None:
                        # Отбор использует принятые версии, а откат убирает и исходные
                        # сообщения/фото: отклонённый пост не оставляет записей в БД.
                        await session.rollback()
                        return None
                row = await posts.get_or_create(post)
            # Включаем ID из исходного чтения даже при удалении до первого сохранения.
            await posts.link_messages(row, message_ids)
            # Собираем из принятых версий: старый снимок не должен вернуть удалённое фото.
            return await self._refresh(session, row)

    async def has_post(self, channel_id: int, message_id: int, grouped_id: int | None) -> bool:
        """Известная публикация продолжает получать правки, включая «Продано»."""
        async with self.database.session() as session:
            return await PostRepository(session).get(channel_id, message_id, grouped_id) is not None

    async def is_pricing_publication(self, items: Sequence[Message]) -> bool:
        """Проверить роль до фильтра новых товаров и до загрузки фотографий."""
        if not items:
            return False
        first = items[0]
        async with self.database.session() as session:
            posts = PostRepository(session)
            if await posts.get_for_message(first.channel_id, first.message_id) is not None:
                return False
            if first.grouped_id is not None and await posts.get(
                first.channel_id, first.message_id, first.grouped_id,
            ) is not None:
                return False
            repository = PricingRepository(session)
            previous = await repository.get(first.channel_id, first.message_id, first.grouped_id)
            if previous is None:
                previous = await repository.for_message(first.channel_id, first.message_id)
            if previous is not None and previous.kind != "original":
                return True
        return self.pricing.supplement(items) is not None

    async def unresolved_price_target(
        self, channel_id: int, message_id: int, grouped_id: int | None,
    ) -> int | None:
        async with self.database.session() as session:
            row = await PricingRepository(session).get(channel_id, message_id, grouped_id)
            if row is not None and row.active and row.kind == "reply" and row.post_id is None:
                if row.target_message_id is not None and (
                    await PostRepository(session).get_for_message(channel_id, row.target_message_id)
                ) is not None:
                    return None
                return row.target_message_id
            return None

    async def capture(
        self, item: Message, *, create_post: bool = False,
    ) -> tuple[IngestResult, UUID | None]:
        """Применить событие и обновить либо создать публикацию одной транзакцией."""
        async with self.database.transaction() as session:
            await ChannelRepository(session).get(item.channel_id, for_update=True)
            # результат обработки поста
            result = await self.messages.ingest_in_session(session, item)
            await session.flush()
            posts = PostRepository(session)
            # получаем пост
            row = await posts.get_for_message(item.channel_id, item.message_id, for_update=True)
            if row is None:
                # Используем принятую версию источника: поздняя правка не должна вернуть
                # старый текст или создать пост из уже удалённого сообщения.
                source = await MessageRepository(session).get(item.channel_id, item.message_id)
                grouped_id = source.grouped_id
                if grouped_id is not None:
                    row = await posts.get(item.channel_id, item.message_id, grouped_id)
                if row is None:
                    sources = await MessageRepository(session).for_group(
                        item.channel_id, grouped_id,
                    ) if grouped_id is not None else [source]
                    supplement = await self.pricing.sync_supplement(session, sources)
                    if supplement is not None:
                        return result, supplement.post_id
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
            if await refresh_split(session, row, sources, None):
                return None
            await PricingService.sync_original(session, row, sources)
            await ExtractionRepository(session).refresh(row, "", datetime.now(UTC))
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
        if await refresh_split(session, row, sources, post):
            return post
        await PricingService.sync_original(session, row, sources)
        await ExtractionRepository(session).refresh(row, post.text, datetime.now(UTC))
        return post

    async def get_for_message(
        self, channel_id: int, message_id: int, *, now: datetime | None = None,
    ) -> PostRead | None:
        """Найти публикацию по любому её сообщению, в том числе уже удалённому."""
        async with self.database.session() as session:
            row = await PostRepository(session).get_for_message(
                channel_id, message_id, with_messages=True,
            )
            if row is None:
                return None
            return await self._read_post(session, row, now or datetime.now(UTC))

    async def get_by_id(self, post_id: UUID, *, now: datetime | None = None) -> PostRead | None:
        """Прочитать отдельную карточку либо родительский пост по постоянному UUID."""
        async with self.database.session() as session:
            row = await PostRepository(session).get_by_id(post_id)
            if row is None:
                return None
            return await self._read_post(session, row, now or datetime.now(UTC))

    async def _read_post(
        self, session: AsyncSession, row: StoredPost, now: datetime,
    ) -> PostRead:
        family = await PostRepository(session).family(row.id) if row.is_container else []
        children = [child for child in family if child.parent_id == row.id]
        prices = await self.pricing.for_posts(session, [row, *children], now)
        items = tuple(PostRead.model_validate(child).model_copy(update={"pricing": price})
                      for child, price in zip(children, prices[1:], strict=True))
        return PostRead.model_validate(row).model_copy(update={
            "pricing": prices[0], "items": items,
        })

    async def list_posts(
        self, *, channel_id: int | None = None, limit: int = 20,
        include_deleted: bool = False, now: datetime | None = None,
    ) -> list[PostRead]:
        async with self.database.session() as session:
            rows = await PostRepository(session).list_recent(
                channel_id=channel_id, limit=limit, include_deleted=include_deleted,
            )
            prices = await self.pricing.for_posts(session, rows, now or datetime.now(UTC))
            return [PostRead.model_validate(row).model_copy(update={"pricing": pricing})
                    for row, pricing in zip(rows, prices, strict=True)]

    async def list_pricing_events(
        self, channel_id: int, *, limit: int = 100, now: datetime | None = None,
    ) -> list[PricingEventRead]:
        async with self.database.session() as session:
            return await self.pricing.list_events(session, channel_id, limit=limit, now=now)

    async def counts(self, channel_id: int) -> tuple[int, int]:
        async with self.database.session() as session:
            return await PostRepository(session).counts(channel_id)

    async def reprocess(self, post_id: UUID) -> bool:
        """Запросить новый разбор текущего текста, например после исчерпания повторов API."""
        async with self.database.transaction() as session:
            row = await session.get(StoredPost, post_id, with_for_update=True)
            if row is None or row.deleted or row.is_container or (
                "unresolved_split" in row.split_issues
            ):
                return False
            if row.parent_id is not None:
                text = row.item["text"]
            else:
                sources = await MessageRepository(session).for_post(row.id)
                text = "\n\n".join(
                    source.text for source in sources if not source.deleted and source.text
                )
            if not text.strip():
                return False
            await ExtractionRepository(session).refresh(row, text, datetime.now(UTC), force=True)
            return True
