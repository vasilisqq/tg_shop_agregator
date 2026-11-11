from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.db.models import Message, Post, PricingEvent
from tg_market.parsing.numbered import reply_item
from tg_market.parsing.pricing import channel_discount, price_quote
from tg_market.repositories.channel import ChannelRepository
from tg_market.repositories.pricing import PricingRepository
from tg_market.schemas.message import Message as MessageData
from tg_market.schemas.pricing import (
    ChannelDiscount,
    Discount,
    PostPricing,
    PriceQuote,
    PricingEventRead,
    PricingReference,
)
from tg_market.schemas.product import Price
from tg_market.schemas.types import as_utc
from tg_market.telegram.references import message_url


@dataclass(frozen=True)
class Supplement:
    kind: str
    data: PriceQuote | Discount
    target_message_id: int | None = None
    target_item_number: int | None = None


class PricingService:
    def __init__(self, timezone: str):
        self.zone = ZoneInfo(timezone)

    def supplement(self, sources: Sequence[Message | MessageData]) -> Supplement | None:
        active = [source for source in sources if not source.deleted]
        if not active or not all(source.pricing_allowed for source in active):
            return None
        targets = {
            (source.reply_to_channel_id or source.channel_id, source.reply_to_message_id)
            for source in sources if source.reply_to_message_id is not None
        }
        if any(channel_id != active[0].channel_id for channel_id, _ in targets):
            return None
        text = "\n\n".join(source.text for source in active if source.text)
        published_at = min(
            as_utc(source.published_at or source.source_at or source.observed_at)
            for source in active
        )
        discount = channel_discount(
            text, published_at, self.zone,
            allow_implicit_cancel=not any(source.reply_to_message_id for source in sources),
        )
        if discount is not None:
            return Supplement("discount", discount)
        if not targets:
            return None
        item_number, price_text, item_issues = reply_item(text)
        quote = PriceQuote(raw=text, issues=item_issues) if item_issues else price_quote(
            price_text, reply=True,
        )
        if quote is None:
            return None
        if len(targets) != 1:
            return Supplement("reply", quote.model_copy(update={
                "issues": ("conflicting_targets",),
            }))
        return Supplement("reply", quote, next(iter(targets))[1], item_number)

    async def sync_supplement(
        self, session: AsyncSession, sources: Sequence[Message],
    ) -> PricingEvent | None:
        first = sources[0]
        repository = PricingRepository(session)
        previous = await repository.get(first.channel_id, first.message_id, first.grouped_id)
        parsed = self.supplement(sources)
        if parsed is None and (previous is None or previous.kind == "original"):
            return None
        row = await repository.sync(
            sources, kind=parsed.kind if parsed else previous.kind,
            data=parsed.data if parsed else None,
            target_message_id=parsed.target_message_id if parsed else None,
            target_item_number=parsed.target_item_number if parsed else None,
        )
        await repository.bind_pending(first.channel_id)
        return row

    @staticmethod
    async def sync_original(
        session: AsyncSession, post: Post, sources: Sequence[Message], *, bind: bool = True,
    ) -> None:
        text = post.item["text"] if post.parent_id is not None else "\n\n".join(
            source.text for source in sources if not source.deleted and source.text
        )
        await PricingRepository(session).sync(
            sources, kind="original", data=(price_quote(text) or PriceQuote())
            if not post.deleted and not post.is_container else None, post_id=post.id,
        )
        if bind:
            await PricingRepository(session).bind_pending(post.channel_id)

    @staticmethod
    def _reference(event: PricingEvent, username: str | None) -> PricingReference:
        return PricingReference(
            channel_id=event.channel_id, message_id=event.message_id, kind=event.kind,
            source_url=message_url(event.channel_id, event.message_id, username),
            effective_at=event.effective_at,
        )

    @classmethod
    def _discount(cls, event: PricingEvent, username: str | None, now: datetime) -> ChannelDiscount:
        terms = Discount.model_validate(event.data)
        starts_at = max(terms.starts_at, as_utc(event.effective_at))
        if not event.active:
            status = "revoked"
        elif {"invalid_discount_window", "unresolved_start"} & set(terms.issues):
            status = "unresolved"
        elif starts_at > now:
            status = "upcoming"
        elif terms.end_kind == "resolved" and terms.ends_at is not None and terms.ends_at <= now:
            status = "expired"
        elif terms.issues or terms.end_kind == "unresolved":
            status = "unresolved"
        elif terms.kind == "cancelled":
            status = "cancelled"
        else:
            status = "active"
        return ChannelDiscount(source=cls._reference(event, username), terms=terms, status=status)

    @staticmethod
    def _order(event: PricingEvent):
        effective_at = as_utc(event.effective_at)
        # Заранее объявленная акция получает приоритет с начала действия, не публикации.
        starts_at = max(effective_at, Discount.model_validate(event.data).starts_at) \
            if event.kind == "discount" else effective_at
        return starts_at, effective_at, event.effective_pts or 0, event.message_id

    @classmethod
    def _calculate(cls, post: Post, events: Sequence[PricingEvent], now: datetime) -> PostPricing:
        if post.is_container:
            return PostPricing(issues=("multiple_products", *post.split_issues))
        if "unresolved_split" in post.split_issues:
            return PostPricing(issues=tuple(post.split_issues))
        prices = sorted((event for event in events if event.post_id == post.id), key=cls._order)
        base = next((event for event in prices if event.kind == "original"), None)
        base_price = (
            PriceQuote.model_validate(base.data).as_price() if base else Price(kind="unknown")
        )
        completed = post.data.get("processing", {}).get("status") == "done"
        if completed and base is None:
            base_price = Price.model_validate(post.data.get("price", {"kind": "unknown"}))
        if post.deleted:
            return PostPricing(base_price=base_price)
        if completed and post.data.get("classification") != "product":
            return PostPricing(base_price=base_price, issues=("non_product",))
        currency = base_price.currency if base_price.kind == "fixed" \
            and not base_price.alternatives else None
        currency_source = None
        effective, source, issues = base_price, None, []
        for event in prices:
            quote = PriceQuote.model_validate(event.data)
            source = cls._reference(event, post.channel.username)
            effective = base_price if event.kind == "original" else quote.as_price(currency)
            issues = list(quote.issues)
            if quote.amount_minor is not None and effective.kind == "unknown" and not issues:
                issues.append("unknown_currency")
            if effective.kind == "fixed" and (quote.currency or event.kind == "original"):
                # Ответ без валюты однозначен только после одной явной валюты лота.
                currency = effective.currency if not effective.alternatives else None
                currency_source = source if currency else None
        winner = prices[-1] if prices else None
        if winner is not None:
            for other in prices[:-1]:
                if PriceQuote.model_validate(other.data).model_dump(exclude={"raw"}) == (
                    PriceQuote.model_validate(winner.data).model_dump(exclude={"raw"})
                ):
                    continue
                tied = as_utc(other.effective_at) == as_utc(winner.effective_at)
                if (
                    tied and (other.effective_pts is None or winner.effective_pts is None)
                    or winner.first_seen_edited and other.message_id > winner.message_id
                ):
                    issues.append("source_conflict")
                    effective = Price(kind="unknown")
                    break
        discounts = [event for event in events if event.kind == "discount"
                     and event.channel_id == post.channel_id]
        started = [event for event in discounts if cls._order(event)[0] <= now]
        # Истекшая новая акция не включает обратно прежнюю бессрочную скидку.
        latest = max(started, key=cls._order, default=None)
        if latest is None and discounts:
            latest = min(discounts, key=cls._order)
        discount = cls._discount(latest, post.channel.username, now) if latest else None
        explicit_after_discount = bool(
            winner and latest and winner.kind == "reply" and cls._order(winner) > cls._order(latest)
        )
        if discount and not explicit_after_discount:
            if discount.status == "unresolved":
                issues.extend(discount.terms.issues or ("unresolved_discount",))
                effective = Price(kind="unknown")
            elif discount.status == "active" and effective.kind == "fixed":
                terms = discount.terms
                if terms.kind == "amount" and not any(
                    amount.currency == terms.currency for amount in effective.amounts
                ):
                    issues.append("discount_currency_mismatch")
                if not issues:
                    amounts = []
                    for quoted in effective.amounts:
                        amount = Decimal(quoted.amount_minor)
                        if terms.kind == "percent":
                            amount *= (100 - Decimal(terms.percent)) / 100
                        elif quoted.currency == terms.currency:
                            amount -= Decimal(terms.amount_minor)
                        rounded = max(0, int(amount.quantize(Decimal(1), ROUND_HALF_UP)))
                        amounts.append(quoted.model_copy(update={"amount_minor": str(rounded)}))
                    effective = effective.model_copy(update={
                        "amount_minor": amounts[0].amount_minor, "alternatives": tuple(amounts[1:]),
                    })
                    discount = discount.model_copy(update={"applied": True})
        return PostPricing(
            base_price=base_price, effective_price=effective, price_source=source,
            currency_source=currency_source, discount=discount, issues=tuple(dict.fromkeys(issues)),
        )

    async def for_posts(
        self, session: AsyncSession, posts: Sequence[Post], now: datetime,
    ) -> list[PostPricing]:
        if not posts:
            return []
        events = await PricingRepository(session).for_posts(
            [post.id for post in posts], {post.channel_id for post in posts},
        )
        return [self._calculate(post, events, as_utc(now)) for post in posts]

    async def list_events(
        self, session: AsyncSession, channel_id: int, *, limit: int = 100,
        now: datetime | None = None,
    ) -> list[PricingEventRead]:
        channel = await ChannelRepository(session).get(channel_id)
        if channel is None:
            return []
        rows = await PricingRepository(session).list_events(channel_id, limit=limit)
        result = []
        for row in rows:
            quote = PriceQuote.model_validate(row.data) if row.kind == "reply" else None
            result.append(PricingEventRead(
                source=self._reference(row, channel.username), active=row.active,
                post_id=row.post_id,
                target_message_id=row.target_message_id, target_item_number=row.target_item_number,
                price=quote,
                discount=self._discount(row, channel.username, as_utc(now or datetime.now(UTC)))
                if row.kind == "discount" else None,
                issues=(*quote.issues, *(("unresolved_target",) if row.post_id is None else ()))
                if quote else (),
            ))
        return result
