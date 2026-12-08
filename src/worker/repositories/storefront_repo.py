"""Buyer reads: use the existing catalog's visibility, ordering and pricing."""

import re
from collections import defaultdict
from collections.abc import Iterator, Sequence
from decimal import Decimal
from functools import cache
from hashlib import blake2s
from unicodedata import normalize
from uuid import UUID

from sqlalchemy import (
    Nullable,
    Select,
    and_,
    case,
    false,
    func,
    literal_column,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only
from sqlalchemy.sql import ColumnElement, SQLColumnExpression

from worker.catalog_telegram import TelegramActions, seller_username
from worker.database.models import (
    Category,
    Channel,
    Message,
    Post,
    Publication,
    PublicationPhoto,
)
from worker.repositories.catalog_repo import (
    CatalogRepository,
    _CatalogRow,
    _photo_key,
    _PriceColumns,
)
from worker.schemas.catalog import (
    DISPLAY_CONTACT_PATTERN,
    MAX_CATALOG_OFFSET,
    Currency,
    display_text,
)
from worker.schemas.storefront import (
    PHOTO_ROUTE,
    StorefrontCard,
    StorefrontCategory,
    StorefrontDetail,
    StorefrontFilters,
    StorefrontPage,
    StorefrontPrice,
    StorefrontQuery,
)

_CARD_COLUMNS = (Post.id, Post.brand, Post.size, Post.seller)
_MAX_PHOTOS = 10  # Telegram album limit.
_TRIM = " \t\n\r\v\f\u00a0\u202f"
_DETAIL_LINK = re.compile(
    r"://|\b(?:tg|mailto|tel|s3):|\b(?:[a-z0-9-]+\.)+(?:[a-z]{2,63}|рф)\b",
    re.IGNORECASE,
)


def _search_text(value: SQLColumnExpression[str | None]) -> ColumnElement[str]:
    return func.replace(
        func.lower(func.normalize(value, literal_column("NFKC"))), "ё", "е"
    )


def _safe(
    value: SQLColumnExpression[str | None], limit: int = 200
) -> ColumnElement[bool]:
    # Don't let search or facet filtering match a contact in a mis-extracted field.
    seller = func.lower(func.btrim(Post.seller, _TRIM))
    return and_(
        func.length(value) <= limit,
        value.bool_op("!~*")(DISPLAY_CONTACT_PATTERN),
        or_(seller == "", func.strpos(func.lower(value), seller) == 0),
    )


def _unbranded() -> ColumnElement[bool]:
    return func.coalesce(func.btrim(Post.brand, _TRIM), "") == ""


def _revision(key: str) -> str:
    # Album positions can be reused; a saved link must not resolve to a replacement frame.
    return blake2s(key.encode(), digest_size=12).hexdigest()


def _detail_text(value: str | None, seller: str, limit: int) -> str | None:
    # These are optional extracted fields, never a fallback to the source caption.
    text = display_text(value, seller, limit)
    if text is None:
        return None
    normalized = normalize("NFKC", text)
    contact = normalize("NFKC", seller)
    if not display_text(normalized, contact, limit) or _DETAIL_LINK.search(normalized):
        return None
    if (username := seller_username(contact)) and re.search(
        rf"(?<!\w){re.escape(username)}(?!\w)", normalized, re.IGNORECASE
    ):
        return None
    return text


class StorefrontRepository(CatalogRepository):
    def __init__(
        self, db: AsyncSession, channel_ids: Sequence[int], photo_base: str = ""
    ):
        super().__init__(db, channel_ids, photo_base)

    def _search(self, query: str) -> Iterator[ColumnElement[bool]]:
        terms = re.findall(
            r"[^\W_]+", normalize("NFKC", query).lower().replace("ё", "е")
        )
        if not terms:
            yield false()
        for term in dict.fromkeys(terms):
            size = func.unnest(Post.size).column_valued("search_size")
            size_matches = (
                select(1)
                .where(
                    _safe(size, 40), _search_text(size).contains(term, autoescape=True)
                )
                .correlate(Post)
                .exists()
            )
            yield or_(
                size_matches,
                *(
                    and_(
                        _safe(value),
                        _search_text(value).contains(term, autoescape=True),
                    )
                    for value in (Post.name, Post.brand, Category.name)
                ),
            )

    def _category_filter(self, category_id: int) -> ColumnElement[bool]:
        branch = (
            select(Category.id)
            .where(Category.id == category_id)
            .cte("category_branch", recursive=True)
        )
        # UNION, not UNION ALL: a malformed cycle must not keep recursing.
        branch = branch.union(
            select(Category.id).join(branch, Category.parent_id == branch.c.id)
        )
        return Post.kind.in_(select(branch.c.id))

    def _brand_filter(self, value: str) -> ColumnElement[bool]:
        return and_(
            _safe(Post.brand, 100),
            func.lower(func.btrim(Post.brand, _TRIM)) == func.lower(value),
        )

    def _size_filter(self, value: str) -> ColumnElement[bool]:
        size = func.unnest(Post.size).column_valued("listed_size")
        return (
            select(1)
            .where(
                _safe(size, 32),
                func.lower(func.btrim(size, _TRIM)) == func.lower(value),
            )
            .correlate(Post)
            .exists()
        )

    def _comparison_amount(
        self, price: _PriceColumns, currency: Currency
    ) -> ColumnElement[Decimal | None]:
        return case((_safe(price.source), super()._comparison_amount(price, currency)))

    def _lots[*T](self, statement: Select[*T]) -> Select[*T]:
        return (
            statement.select_from(Post)
            .join(Publication, Publication.id == Post.publication_id)
            .join(Channel, Channel.id == Publication.channel_id)
            .where(self._visible())
        )

    async def filters(self) -> StorefrontFilters:
        rows = await self.db.execute(
            select(Category.id, Category.name, Nullable(Category.parent_id))
        )
        taxonomy = {id_: (name, parent_id) for id_, name, parent_id in rows}

        @cache
        def ancestry(category_id: int) -> dict[int, str]:
            # Only paths rooted at visible lots can contribute to the facets.
            path: dict[int, str] = {}
            current: int | None = category_id
            while current is not None and current in taxonomy:
                if current in path:
                    return {}  # A cyclic branch has no selectable path.
                name, parent_id = taxonomy[current]
                path[current] = name
                current = parent_id
            return path

        result = await self.db.stream(
            self._lots(
                select(Post.kind, Post.brand, Post.size, Post.seller, _unbranded())
            ).distinct()
        )
        categories: dict[int, str] = {}
        brands: dict[str, str] = {}
        branch_brands: dict[int, set[str]] = defaultdict(set)
        unbranded_branches: set[int] = set()
        has_unbranded = False
        direct_sizes: dict[int, dict[str, str]] = defaultdict(dict)

        def add(choices: dict[str, str], text: str) -> str:
            key = text.lower()
            choices[key] = min(choices.get(key, text), text)
            return key

        async for kind, brand, values, seller, unbranded in result:
            has_unbranded |= unbranded
            label = display_text(brand, seller, 100)
            brand_key = add(brands, label.strip()) if label else None
            if kind is None:
                continue
            for id_, name in ancestry(kind).items():
                if id_ > 0 and id_ not in categories and display_text(name, seller):
                    categories[id_] = name
                if brand_key is not None:
                    branch_brands[id_].add(brand_key)
                if unbranded:
                    unbranded_branches.add(id_)
            for value in (values or [])[:12]:
                if size := display_text(value, seller, 32):
                    add(direct_sizes[kind], size.strip())

        sizes: dict[int, dict[str, str]] = defaultdict(dict)
        for kind, choices in direct_sizes.items():
            for ancestor in ancestry(kind):
                if ancestor in categories:
                    for size in choices.values():
                        add(sizes[ancestor], size)

        return StorefrontFilters(
            categories=[
                StorefrontCategory(
                    id=id_,
                    name=name,
                    parent_id=next(
                        (
                            ancestor
                            for ancestor in ancestry(id_)
                            if ancestor != id_ and ancestor in categories
                        ),
                        None,
                    ),
                    sizes=sorted(sizes[id_].values()),
                    brands=[brands[key] for key in sorted(branch_brands[id_])],
                    has_unbranded=id_ in unbranded_branches,
                )
                for id_, name in sorted(
                    categories.items(), key=lambda entry: (entry[1].lower(), entry[0])
                )
            ],
            brands=sorted(brands.values(), key=str.lower),
            has_unbranded=has_unbranded,
        )

    def _photo_statement(self):
        sibling = aliased(Post)
        has_other_lots = (
            select(1)
            .where(sibling.publication_id == Publication.id, sibling.id != Post.id)
            .correlate(Publication, Post)
            .exists()
        )
        return (
            self._lots(
                select(Post.id, PublicationPhoto.position, PublicationPhoto.s3_key)
            )
            .join(PublicationPhoto, PublicationPhoto.publication_id == Publication.id)
            .join(
                Message,
                and_(
                    Message.publication_id == Publication.id,
                    Message.id == PublicationPhoto.message_id,
                ),
            )
            .where(
                Message.deleted.is_(False),
                or_(
                    PublicationPhoto.post_id == Post.id,
                    and_(
                        PublicationPhoto.post_id.is_(None),
                        Publication.text_type.is_distinct_from("multiple_clothes"),
                        ~has_other_lots,
                    ),
                ),
            )
        )

    async def _photo_paths(self, ids: list[UUID], limit: int) -> dict[UUID, list[str]]:
        if not ids:
            return {}
        photos: dict[UUID, list[str]] = defaultdict(list)
        rows = await self.db.execute(
            self._photo_statement()
            .where(Post.id.in_(ids))
            .order_by(PublicationPhoto.position)
        )
        for id_, position, raw_key in rows:
            if len(photos[id_]) < limit and (
                key := _photo_key(self.photo_base, raw_key)
            ):
                photos[id_].append(
                    PHOTO_ROUTE.format(
                        post_id=id_, position=position, revision=_revision(key)
                    )
                )
        return photos

    async def photo_key(
        self, post_id: UUID, position: int, revision: str
    ) -> str | None:
        row = (
            await self.db.execute(
                self._photo_statement().where(
                    Post.id == post_id,
                    PublicationPhoto.position == position,
                )
            )
        ).one_or_none()
        key = _photo_key(self.photo_base, row[2]) if row else None
        return key if key and _revision(key) == revision else None

    async def _cards(
        self, rows: Sequence[_CatalogRow], photos: dict[UUID, list[str]]
    ) -> list[StorefrontCard]:
        sales = await self._sales_for(rows)
        cards = []
        for post, _, channel, category, kind, value, price, amount, currency in rows:
            seller = post.seller
            price_label = display_text(price, seller)
            normalized_price = (
                StorefrontPrice(amount=amount, currency=currency)
                if price_label is not None
                and amount is not None
                and currency is not None
                else None
            )
            if normalized_price is not None:
                price_label = normalized_price.display()
            lot_sales = [
                *sales.get((channel.id, post.id), []),
                *sales.get((channel.id, None), []),
            ]
            first_photo = next(iter(photos.get(post.id, [])), None)
            cards.append(
                StorefrontCard(
                    id=post.id,
                    brand=display_text(post.brand, seller),
                    category=display_text(category.name, seller) if category else None,
                    price=price_label,
                    price_value=normalized_price,
                    price_change=display_text(value, seller)
                    if kind == "delta"
                    else None,
                    size=[
                        s
                        for item in (post.size or [])[:12]
                        if (s := display_text(item, seller, 40))
                    ],
                    sales=list(
                        dict.fromkeys(
                            label
                            for sale in lot_sales[:8]
                            if (label := display_text(sale.value, seller, 40))
                        )
                    ),
                    cover=f"{first_photo}?size=cover" if first_photo else None,
                )
            )
        return cards

    async def page(self, query: StorefrontQuery) -> StorefrontPage:
        statement = self._list_statement(query, load_photos=False).options(
            load_only(*_CARD_COLUMNS, raiseload=True)
        )
        if query.unbranded:
            statement = statement.where(_unbranded())
        result = (await self.db.execute(statement)).all()
        rows = result[: query.limit]
        photos = await self._photo_paths([row[0].id for row in rows], 1)
        next_offset = query.offset + query.limit
        return StorefrontPage(
            items=await self._cards(rows, photos),
            next_offset=next_offset
            if len(result) > query.limit and next_offset <= MAX_CATALOG_OFFSET
            else None,
        )

    async def detail(self, post_id: UUID) -> StorefrontDetail | None:
        statement, _ = self._product_query(load_photos=False)
        row = (
            await self.db.execute(
                statement.where(Post.id == post_id).options(
                    load_only(
                        *_CARD_COLUMNS,
                        Post.name,
                        Post.description,
                        Post.measures,
                        raiseload=True,
                    )
                )
            )
        ).one_or_none()
        if row is None:
            return None
        photos = await self._photo_paths([post_id], _MAX_PHOTOS)
        (card,) = await self._cards([row], photos)
        actions = await self.telegram_actions(post_id)
        post = row[0]
        return StorefrontDetail(
            card=card,
            name=_detail_text(post.name, post.seller, 200),
            description=_detail_text(post.description, post.seller, 2000),
            measures=display_text(post.measures, post.seller, 2000),
            photos=photos.get(post_id, []),
            can_contact=actions.seller is not None,
            can_open_source=actions.channel is not None,
        )

    async def telegram_actions(self, post_id: UUID) -> TelegramActions:
        return await self._telegram_actions(post_id, status="active", public_only=True)
