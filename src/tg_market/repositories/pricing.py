from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.db.models import Message, Post, PostMessage, PricingEvent
from tg_market.schemas.pricing import Discount, PriceQuote
from tg_market.schemas.types import as_utc


class PricingRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(
        self, channel_id: int, message_id: int, grouped_id: int | None,
    ) -> PricingEvent | None:
        identity = PricingEvent.message_id == message_id
        if grouped_id is not None:
            identity = or_(identity, PricingEvent.grouped_id == grouped_id)
        return await self.session.scalar(select(PricingEvent).where(
            PricingEvent.channel_id == channel_id, PricingEvent.kind != "original", identity,
        ))

    async def for_message(self, channel_id: int, message_id: int) -> PricingEvent | None:
        source = await self.session.get(Message, (channel_id, message_id))
        if source is None:
            return None
        return await self.get(channel_id, message_id, source.grouped_id)

    async def sync(
        self, sources: Sequence[Message], *, kind: str,
        data: PriceQuote | Discount | None, post_id: UUID | None = None,
        target_message_id: int | None = None, target_item_number: int | None = None,
    ) -> PricingEvent | None:
        """Смена оформления/описания не меняет приоритет неизменного денежного факта."""
        first = sources[0]
        row = await self.session.scalar(select(PricingEvent).where(
            PricingEvent.kind == "original", PricingEvent.post_id == post_id,
        )) if kind == "original" else await self.get(
            first.channel_id, first.message_id, first.grouped_id,
        )
        if data is None:
            if row is not None:
                row.active = False
            return row
        payload = data.model_dump(mode="json")
        meaningful = {key: value for key, value in payload.items() if key != "raw"}
        previous = (Discount if row.kind == "discount" else PriceQuote).model_validate(
            row.data,
        ).model_dump(mode="json", exclude={"raw"}) if row else None
        changed = (
            row is None or not row.active or previous != meaningful or row.kind != kind
            or row.target_message_id != target_message_id
            or row.target_item_number != target_item_number
        )
        active = [source for source in sources if not source.deleted]
        evidence = [source for source in active if data.raw and data.raw in source.text] or active
        latest = max(evidence, key=lambda source: (
            as_utc(source.source_at or source.published_at or source.observed_at),
            source.message_id,
        ))
        first_seen = row is None
        if row is None:
            row = PricingEvent(
                channel_id=first.channel_id, message_id=first.message_id,
                grouped_id=first.grouped_id,
            )
            self.session.add(row)
        if changed:
            row.effective_at = latest.source_at or latest.published_at or latest.observed_at
            row.effective_pts = latest.last_pts if latest.last_origin.startswith("live") else None
            row.first_seen_edited = bool(
                first_seen and latest.published_at and latest.source_at
                and as_utc(latest.source_at) > as_utc(latest.published_at)
            )
        if row.kind != kind or row.target_message_id != target_message_id or (
            row.target_item_number != target_item_number
        ):
            row.post_id = None
        row.kind, row.data, row.active = kind, payload, True
        row.target_message_id = target_message_id
        row.target_item_number = target_item_number
        if post_id is not None:
            row.post_id = post_id
        await self.session.flush()
        return row

    async def resolve_target(
        self, channel_id: int, message_id: int, item_number: int | None = None,
    ) -> UUID | None:
        """Связь только по peer/ID; проверенный промежуточный ответ переживает удаление."""
        visited = set()
        for _ in range(10):
            if message_id in visited:
                return None
            visited.add(message_id)
            post_id = await self.session.scalar(select(PostMessage.post_id).where(
                PostMessage.channel_id == channel_id, PostMessage.message_id == message_id,
            ))
            if post_id is not None:
                source = await self.session.get(Post, post_id)
                if not source.is_container:
                    return post_id if item_number in (None, 1) else None
                if item_number is None or "unresolved_split" in source.split_issues:
                    return None
                return await self.session.scalar(select(Post.id).where(
                    Post.parent_id == post_id, Post.item_number == item_number,
                    Post.deleted.is_(False),
                ))
            parent = await self.for_message(channel_id, message_id)
            if parent is None or parent.kind != "reply":
                return None
            if parent.post_id is not None and item_number is None:
                return parent.post_id
            if parent.target_message_id is None:
                return None
            message_id = parent.target_message_id
        return None

    async def bind_pending(self, channel_id: int) -> None:
        # Превращение одиночной публикации в несколько товаров отзывает прежнюю
        # неуточнённую привязку. Уже связанные карточки переживают перенумерацию.
        containers = await self.session.scalars(select(PricingEvent).join(
            Post, PricingEvent.post_id == Post.id,
        ).where(
            PricingEvent.channel_id == channel_id, PricingEvent.kind == "reply",
            Post.is_container.is_(True),
        ))
        for row in containers:
            row.post_id = None
        pending = await self.session.scalars(select(PricingEvent).where(
            PricingEvent.channel_id == channel_id, PricingEvent.kind == "reply",
            PricingEvent.post_id.is_(None), PricingEvent.target_message_id.is_not(None),
        ).order_by(PricingEvent.message_id))
        for row in pending:
            row.post_id = await self.resolve_target(
                channel_id, row.target_message_id, row.target_item_number,
            )

    async def for_posts(
        self, post_ids: Sequence[UUID], channel_ids: set[int],
    ) -> list[PricingEvent]:
        rows = await self.session.scalars(select(PricingEvent).where(
            PricingEvent.active.is_(True),
            or_(PricingEvent.post_id.in_(post_ids), (
                (PricingEvent.kind == "discount") & PricingEvent.channel_id.in_(channel_ids)
            )),
        ))
        return list(rows)

    async def list_events(self, channel_id: int, *, limit: int = 100) -> list[PricingEvent]:
        rows = await self.session.scalars(select(PricingEvent).where(
            PricingEvent.channel_id == channel_id, PricingEvent.kind != "original",
        ).order_by(PricingEvent.effective_at.desc(), PricingEvent.message_id.desc()).limit(limit))
        return list(rows)
