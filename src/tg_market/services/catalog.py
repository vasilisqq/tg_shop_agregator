import base64
import hashlib
import json
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from tg_market.config import settings
from tg_market.db.database import Database
from tg_market.db.models import Post
from tg_market.repositories.catalog import CatalogRepository
from tg_market.schemas.catalog import (
    CatalogChannel,
    CatalogPage,
    CatalogProduct,
    CatalogProductDetail,
)
from tg_market.schemas.pricing import PostPricing
from tg_market.schemas.types import UTCDateTime, as_utc
from tg_market.services.pricing import PricingService


class CatalogCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    published_at: UTCDateTime
    id: UUID
    scope: str


class CatalogService:
    def __init__(self, database: Database):
        self.database = database
        self.pricing = PricingService(settings.pricing_timezone)

    @staticmethod
    def _product(row: Post, published_at: datetime, pricing: PostPricing) -> CatalogProductDetail:
        data = row.data if row.data.get("processing", {}).get("status") == "done" else {}
        first_line = next((line.strip() for line in row.text.splitlines() if line.strip()), "Вещь")
        title = " ".join((data.get("title") or first_line).split())
        if len(title) > 120:
            title = title[:117].rstrip() + "…"
        price, base = pricing.effective_price, pricing.base_price
        base_amounts = {amount.currency: int(amount.amount_minor) for amount in base.amounts}
        discounted = (
            price.kind == base.kind == "fixed" and any(
                amount.currency in base_amounts
                and int(amount.amount_minor) < base_amounts[amount.currency]
                for amount in price.amounts
            )
        )
        dates = [as_utc(row.last_update)]
        if pricing.price_source is not None:
            dates.append(pricing.price_source.effective_at)
        if pricing.discount is not None and pricing.discount.applied:
            dates.append(pricing.discount.source.effective_at)
        return CatalogProductDetail(
            id=row.id, title=title, description=data.get("description"), size=data.get("size"),
            price=price, original_price=base if discounted else None,
            photos=row.photos, channel=CatalogChannel.model_validate(row.channel),
            source_url=row.source_url, source_text=row.text,
            published_at=published_at, updated_at=max(dates),
        )

    async def list_products(
        self, *, q: str = "", channel_id: int | None = None,
        limit: int = 24, cursor: str | None = None,
    ) -> CatalogPage:
        q = " ".join(q.lower().replace("ё", "е").split())
        scope = hashlib.sha256(json.dumps([q, channel_id]).encode()).hexdigest()[:24]
        before = None
        if cursor is not None:
            try:
                decoded = base64.b64decode(
                    cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True,
                )
                position = CatalogCursor.model_validate_json(decoded)
                if position.scope != scope:
                    raise ValueError("Фильтры курсора изменились")
            except ValueError as exc:
                raise ValueError("Некорректный курсор каталога. Обновите список товаров.") from exc
            before = (position.published_at, position.id)
        async with self.database.session() as session:
            rows = await CatalogRepository(session).list_products(
                q=q, channel_id=channel_id, limit=limit + 1, before=before,
            )
            page = rows[:limit]
            prices = await self.pricing.for_posts(
                session, [row for row, _ in page], datetime.now(UTC),
            )
            products = [self._product(row, date, pricing)
                        for (row, date), pricing in zip(page, prices, strict=True)]
            next_cursor = None
            if len(rows) > limit:
                row, date = page[-1]
                position = CatalogCursor(published_at=date, id=row.id, scope=scope)
                next_cursor = base64.urlsafe_b64encode(
                    position.model_dump_json().encode(),
                ).decode().rstrip("=")
            return CatalogPage(
                items=[CatalogProduct(**product.model_dump(exclude={"source_text"}))
                       for product in products],
                next_cursor=next_cursor,
            )

    async def get_product(self, post_id: UUID) -> CatalogProductDetail | None:
        async with self.database.session() as session:
            result = await CatalogRepository(session).get_product(post_id)
            if result is None:
                return None
            row, date = result
            [pricing] = await self.pricing.for_posts(session, [row], datetime.now(UTC))
            return self._product(row, date, pricing)

    async def list_channels(self) -> list[CatalogChannel]:
        async with self.database.session() as session:
            rows = await CatalogRepository(session).list_channels()
            return [CatalogChannel.model_validate(row) for row in rows]
