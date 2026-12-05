import re
from collections import defaultdict
from collections.abc import Collection, Iterator, Sequence
from urllib.parse import quote, urlsplit
from uuid import UUID

from sqlalchemy import (
    Nullable,
    Numeric,
    Row,
    Text,
    and_,
    case,
    cast,
    func,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload
from sqlalchemy.sql import ColumnElement

from worker.catalog_telegram import TelegramActions
from worker.database.models import (
    Category,
    Channel,
    Message,
    Post,
    PriceEvent,
    Publication,
    PublicationPhoto,
)
from worker.schemas.catalog import (
    CatalogCategory,
    CatalogChannel,
    CatalogPhoto,
    CatalogPriceEvent,
    CatalogQuery,
    CatalogSale,
    Currency,
    PreviewChannel,
    PreviewStatus,
    Product,
    ProductPage,
    ProductQuery,
    preview_photo_path,
)

_CURRENCIES: dict[Currency, str] = {
    "RUB": r"(?:RUB|₽|руб\.?)",
    "EUR": r"(?:EUR|€)",
    "USD": r"(?:USD|US\$)",
    "BYN": r"BYN",
    "GBP": r"GBP",
    "KZT": r"(?:KZT|₸)",
    "UAH": r"(?:UAH|₴)",
}
_NUMBER = (
    r"((?:[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3}){1,4}|[0-9]{1,15})"
    r"(?:[.,][0-9]{1,2})?)"
)
type _CatalogRow = Row[
    Post, Publication, Channel, Category | None, str | None, str | None, str | None
]


def _amount(price: ColumnElement[str | None], currency: Currency) -> ColumnElement:
    # Match the entire price in one currency. A range, multiple amounts or a delta isn't sortable.
    token, ws = _CURRENCIES[currency], r"[[:space:]]*"
    suffix = func.regexp_match(
        price, f"^{ws}{_NUMBER}{ws}{token}{ws}$", "i", type_=ARRAY(Text)
    )[1]
    prefix = func.regexp_match(
        price, f"^{ws}{token}{ws}{_NUMBER}{ws}$", "i", type_=ARRAY(Text)
    )[1]
    text = func.coalesce(suffix, prefix)
    return cast(
        func.replace(func.translate(text, " \u00a0\u202f", ""), ",", "."),
        Numeric(17, 2),
    )


def _sale_conditions(source: type[Publication]) -> tuple:
    now = func.now()
    return (
        PriceEvent.kind == "sale",
        source.published_at <= now,
        source.messages.any(Message.deleted.is_(False)),
        or_(PriceEvent.starts_at.is_(None), PriceEvent.starts_at <= now),
        or_(PriceEvent.ends_at.is_(None), PriceEvent.ends_at >= now),
    )


def _photo_key(base: str, key: str) -> str | None:
    if base and key.startswith(base + "/"):
        key = key[len(base) + 1 :]
    if (
        len(key) > 1024
        or "://" in key
        or any(part in ("", ".", "..") for part in key.split("/"))
    ):
        return None
    return key


def _sold_lot() -> ColumnElement[bool]:
    # Only a sale or full source deletion can deactivate a lot. A sold lot has a
    # surviving source; missing/deleted sources aren't evidence of a sale.
    return and_(
        Post.active.is_(False), Publication.messages.any(Message.deleted.is_(False))
    )


class CatalogRepository:
    def __init__(
        self,
        db: AsyncSession,
        channel_ids: Collection[int],
        photo_base: str,
        *,
        panel: bool = False,
    ):
        self.db = db
        self.channel_ids = tuple(channel_ids)
        self.photo_base = photo_base.rstrip("/")
        self._panel = panel

    def _visible_channel(self, *, include_joined: bool = False) -> ColumnElement[bool]:
        active = Channel.is_active.is_(True)
        if self._panel:
            return active if include_joined else and_(active, Channel.live_enabled)
        # Joining or syncing a channel is not consent to publish its catalog.
        return and_(active, Channel.live_enabled, Channel.id.in_(self.channel_ids))

    async def list_preview_channels(self) -> list[PreviewChannel]:
        rows = await self.db.execute(
            select(Channel.id, Channel.title, Channel.username, Channel.live_enabled)
            .where(self._visible_channel(include_joined=True))
            .order_by(func.lower(Channel.title), Channel.id)
        )
        return [
            PreviewChannel(id=id_, title=title, username=username, live_enabled=live)
            for id_, title, username, live in rows
        ]

    def _visible(self, status: PreviewStatus | None = "active"):
        if status is None:
            lots = or_(Post.active, _sold_lot())
        elif status == "sold":
            lots = _sold_lot()
        else:
            lots = Post.active
        return and_(self._visible_channel(), lots)

    def _product_query(
        self, status: PreviewStatus | None = "active", *, load_photos: bool = True
    ):
        source = aliased(Publication)
        # A lateral join picks one surviving event for this lot, without replacing the base price.
        latest = (
            select(PriceEvent.kind, PriceEvent.value)
            .join(source, source.id == PriceEvent.source_publication_id)
            .where(
                PriceEvent.post_id == Post.id,
                PriceEvent.kind.in_(("absolute", "delta")),
                source.channel_id == Publication.channel_id,
                source.published_at.is_not(None),
                source.messages.any(Message.deleted.is_(False)),
                or_(
                    Post.price_changed_at.is_(None),
                    # A direct base price edit wins even if an event has exactly the same timestamp.
                    source.published_at > Post.price_changed_at,
                ),
            )
            .order_by(
                source.published_at.desc(), source.first_message_id.desc().nulls_last()
            )
            .limit(1)
            .correlate(Post, Publication)
            .lateral("latest_price_event")
        )
        price = case(
            (latest.c.kind == "delta", None),
            (latest.c.kind == "absolute", latest.c.value),
            else_=Post.price,
        ).label("price")
        statement = (
            select(
                Post,
                Publication,
                Channel,
                Nullable(Category),
                latest.c.kind,
                latest.c.value,
                price,
            )
            .select_from(Post)
            .join(Publication, Post.publication_id == Publication.id)
            .join(Channel, Channel.id == Publication.channel_id)
            .outerjoin(Category, Category.id == Post.kind)
            .outerjoin(latest, true())
            .where(self._visible(status))
        )
        if load_photos:
            statement = statement.options(selectinload(Publication.photos))
        return statement, price

    def _search(self, query: str) -> Iterator[ColumnElement[bool]]:
        for term in query.split():
            yield or_(
                Post.name.icontains(term, autoescape=True),
                Post.brand.icontains(term, autoescape=True),
                Post.description.icontains(term, autoescape=True),
                Category.name.icontains(term, autoescape=True),
            )

    def _category_filter(self, category_id: int) -> ColumnElement[bool]:
        return Post.kind == category_id

    def _brand_filter(self, value: str) -> ColumnElement[bool]:
        return func.lower(Post.brand) == func.lower(value)

    def _size_filter(self, value: str) -> ColumnElement[bool]:
        size = func.unnest(Post.size).column_valued("listed_size")
        return (
            select(1)
            .where(func.lower(size) == func.lower(value))
            .correlate(Post)
            .exists()
        )

    def _comparison_amount(
        self, price: ColumnElement[str | None], currency: Currency
    ) -> ColumnElement:
        return _amount(price, currency)

    def _list_statement(
        self,
        query: CatalogQuery,
        *,
        load_photos: bool = True,
        status: PreviewStatus = "active",
        channel_id: int | None = None,
    ):
        statement, price = self._product_query(status, load_photos=load_photos)
        if channel_id is not None:
            statement = statement.where(Channel.id == channel_id)
        if query.q is not None:
            statement = statement.where(*self._search(query.q))
        if query.category_id is not None:
            statement = statement.where(self._category_filter(query.category_id))
        if query.brand is not None:
            statement = statement.where(self._brand_filter(query.brand))
        if query.size is not None:
            statement = statement.where(self._size_filter(query.size))
        if isinstance(query, ProductQuery) and query.channel is not None:
            statement = statement.where(
                func.lower(Channel.username) == query.channel.removeprefix("@").lower()
            )
        if isinstance(query, ProductQuery) and query.on_sale is not None:
            # Sales are separate from the effective price and use their own time bounds.
            source = aliased(Publication)
            on_sale = (
                select(1)
                .select_from(PriceEvent)
                .join(source, source.id == PriceEvent.source_publication_id)
                .where(
                    source.channel_id == Channel.id,
                    or_(PriceEvent.channel_wide, PriceEvent.post_id == Post.id),
                    *_sale_conditions(source),
                )
                .correlate(Post, Channel)
                .exists()
            )
            statement = statement.where(on_sale if query.on_sale else ~on_sale)
        if query.currency is not None:
            amount = self._comparison_amount(price, query.currency)
            statement = statement.where(amount.is_not(None))
            if query.min_price is not None:
                statement = statement.where(amount >= query.min_price)
            if query.max_price is not None:
                statement = statement.where(amount <= query.max_price)
            if query.sort == "price_asc":
                statement = statement.order_by(amount.asc())
            elif query.sort == "price_desc":
                statement = statement.order_by(amount.desc())
        date_order = (
            Publication.published_at.asc()
            if query.sort == "oldest"
            else Publication.published_at.desc()
        )
        statement = statement.order_by(
            date_order.nulls_last(), Publication.id, Post.position, Post.id
        )
        # Fetch one extra row to detect a next page without a separate COUNT statement.
        return statement.offset(query.offset).limit(query.limit + 1)

    async def list_products(
        self,
        query: ProductQuery,
        *,
        private_photos: bool = False,
        status: PreviewStatus = "active",
        channel_id: int | None = None,
    ) -> ProductPage:
        result = await self.db.execute(
            self._list_statement(query, status=status, channel_id=channel_id)
        )
        rows = result.all()
        return ProductPage(
            items=await self._products(
                rows[: query.limit], private_photos=private_photos
            ),
            limit=query.limit,
            offset=query.offset,
            has_more=len(rows) > query.limit,
        )

    async def get_product(self, post_id: UUID) -> Product | None:
        statement, _ = self._product_query()
        rows = (await self.db.execute(statement.where(Post.id == post_id))).all()
        products = await self._products(rows)
        return products[0] if products else None

    async def get_preview_product(
        self, post_id: UUID, *, private_photos: bool
    ) -> tuple[Product, PreviewStatus] | None:
        statement, _ = self._product_query(None)
        row = (await self.db.execute(statement.where(Post.id == post_id))).one_or_none()
        if row is None:
            return None
        (product,) = await self._products([row], private_photos=private_photos)
        return product, "active" if row[0].active else "sold"

    async def get_preview_actions(self, post_id: UUID) -> TelegramActions:
        return await self._telegram_actions(post_id, status=None)

    async def _telegram_actions(
        self, post_id: UUID, *, status: PreviewStatus | None, public_only: bool = False
    ) -> TelegramActions:
        # An album's original first message can be gone while the lot survives.
        message_id = (
            select(func.min(Message.id))
            .where(Message.publication_id == Publication.id, Message.deleted.is_(False))
            .correlate(Publication)
            .scalar_subquery()
        )
        row = (
            await self.db.execute(
                select(
                    Post.active, Post.seller, Channel.id, Channel.username, message_id
                )
                .select_from(Post)
                .join(Publication, Post.publication_id == Publication.id)
                .join(Channel, Channel.id == Publication.channel_id)
                .where(Post.id == post_id, self._visible(status))
            )
        ).one_or_none()
        if row is None:
            return TelegramActions(channel=None, seller=None)
        active, contact, channel_id, username, surviving_id = row
        return TelegramActions.from_listing(
            peer_id=channel_id,
            channel=username,
            message_id=surviving_id,
            contact=contact if active else None,
            public_only=public_only,
        )

    async def get_preview_photo_key(self, post_id: UUID, position: int) -> str | None:
        # Recheck visibility and lot ownership at read time, not just when rendering HTML.
        key = await self.db.scalar(
            select(PublicationPhoto.s3_key)
            .select_from(Post)
            .join(Publication, Post.publication_id == Publication.id)
            .join(Channel, Channel.id == Publication.channel_id)
            .join(PublicationPhoto, PublicationPhoto.publication_id == Publication.id)
            .join(
                Message,
                and_(
                    Message.publication_id == Publication.id,
                    Message.id == PublicationPhoto.message_id,
                ),
            )
            .where(
                self._visible(None),
                Post.id == post_id,
                PublicationPhoto.position == position,
                Message.deleted.is_(False),
                or_(
                    Publication.text_type.is_distinct_from("multiple_clothes"),
                    PublicationPhoto.post_id == post_id,
                ),
            )
        )
        return _photo_key(self.photo_base, key) if key is not None else None

    async def list_categories(self) -> list[CatalogCategory]:
        used = (
            select(Post.kind)
            .join(Publication, Publication.id == Post.publication_id)
            .join(Channel, Channel.id == Publication.channel_id)
            .where(self._visible(), Post.kind.is_not(None))
        )
        categories = await self.db.scalars(
            select(Category)
            .where(Category.id.in_(used))
            .order_by(Category.name, Category.id)
        )
        return [CatalogCategory.model_validate(category) for category in categories]

    def _photo_href(
        self, post_id: UUID, photo: PublicationPhoto, private_photos: bool
    ) -> str | None:
        key = _photo_key(self.photo_base, photo.s3_key)
        if key is None:
            return None
        if private_photos:
            return preview_photo_path(post_id, photo.position)
        if urlsplit(self.photo_base).scheme in ("http", "https"):
            return f"{self.photo_base}/{quote(key, safe='/')}"
        return None

    async def _sales_for(
        self, rows: Sequence[_CatalogRow]
    ) -> dict[tuple[int, UUID | None], list[CatalogSale]]:
        if not rows:
            return {}
        ids = {row[0].id for row in rows}
        channels = {row[2].id for row in rows}
        sale_rows = await self.db.execute(
            select(PriceEvent, Publication.channel_id)
            .join(Publication, Publication.id == PriceEvent.source_publication_id)
            .where(
                Publication.channel_id.in_(channels),
                or_(PriceEvent.channel_wide, PriceEvent.post_id.in_(ids)),
                *_sale_conditions(Publication),
            )
            .order_by(
                Publication.published_at.desc(),
                Publication.first_message_id.desc().nulls_last(),
            )
        )
        sales: dict[tuple[int, UUID | None], list[CatalogSale]] = defaultdict(list)
        # The None key represents a channel-wide sale, not an unresolved per-lot sale.
        for sale, channel_id in sale_rows:
            sales[channel_id, sale.post_id].append(
                CatalogSale(
                    value=sale.value,
                    is_all=sale.is_all,
                    date_start=sale.date_start,
                    date_end=sale.date_end,
                )
            )
        return sales

    async def _products(
        self, rows: Sequence[_CatalogRow], *, private_photos: bool = False
    ) -> list[Product]:
        sales = await self._sales_for(rows)
        products = []
        for post, publication, channel, category, kind, value, price in rows:
            username = channel.username.removeprefix("@")
            source_url = (
                f"https://t.me/{username}/{publication.first_message_id}"
                if re.fullmatch(r"[a-zA-Z0-9_]+", username)
                and publication.first_message_id is not None
                else None
            )
            photo_list = [
                CatalogPhoto(position=photo.position, url=url)
                for photo in publication.photos
                if publication.text_type != "multiple_clothes"
                or photo.post_id == post.id
                if (url := self._photo_href(post.id, photo, private_photos)) is not None
            ]
            products.append(
                Product(
                    id=post.id,
                    name=post.name,
                    brand=post.brand,
                    description=post.description,
                    size=post.size,
                    measures=post.measures,
                    seller=post.seller,
                    category=CatalogCategory.model_validate(category)
                    if category is not None
                    else None,
                    base_price=post.price,
                    price=price,
                    price_event=CatalogPriceEvent(kind=kind, value=value)
                    if kind in ("absolute", "delta") and value is not None
                    else None,
                    sales=[
                        *sales.get((channel.id, post.id), []),
                        *sales.get((channel.id, None), []),
                    ],
                    channel=CatalogChannel(username=username, title=channel.title),
                    published_at=publication.published_at,
                    source_url=source_url,
                    photos=photo_list,
                )
            )
        return products
