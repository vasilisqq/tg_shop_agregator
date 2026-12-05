import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

type Currency = Literal["RUB", "EUR", "USD", "BYN", "GBP", "KZT", "UAH"]
type CatalogSort = Literal["newest", "oldest", "price_asc", "price_desc"]
type PreviewStatus = Literal["active", "sold"]
type PreviewAction = Literal["seller", "channel"]
type PreviewPhotoSize = Literal["original", "preview"]
PreviewChannelId = Annotated[int, Field(ge=-(2**63), lt=0)]
MAX_CATALOG_OFFSET = 10_000


class CatalogQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    q: str | None = Field(None, min_length=1, max_length=100)
    category_id: int | None = Field(None, ge=1, le=2**31 - 1)
    brand: str | None = Field(None, min_length=1, max_length=100)
    size: str | None = Field(None, min_length=1, max_length=32)
    currency: Currency | None = None
    min_price: Decimal | None = Field(None, ge=0, max_digits=17, decimal_places=2)
    max_price: Decimal | None = Field(None, ge=0, max_digits=17, decimal_places=2)
    sort: CatalogSort = "newest"
    limit: int = Field(24, ge=1, le=100)
    offset: int = Field(0, ge=0, le=MAX_CATALOG_OFFSET)

    @field_validator("q", "brand", "size")
    @classmethod
    def validate_text_filter(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("Text filters cannot contain null characters")
        return value

    @model_validator(mode="after")
    def validate_price_range(self) -> Self:
        if self.currency is None and (
            self.sort in ("price_asc", "price_desc")
            or self.min_price is not None
            or self.max_price is not None
        ):
            raise ValueError("Price sorting and ranges require a currency")
        if (
            self.min_price is not None
            and self.max_price is not None
            and self.min_price > self.max_price
        ):
            raise ValueError("min_price cannot exceed max_price")
        return self


class ProductQuery(CatalogQuery):
    channel: str | None = Field(None, pattern=r"^@?[A-Za-z0-9_]{1,64}$")
    on_sale: bool | None = None


class CatalogCategory(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    parent_id: int | None


class CatalogChannel(BaseModel):
    username: str
    title: str


class CatalogPhoto(BaseModel):
    position: int
    url: str


class CatalogSale(BaseModel):
    value: str
    is_all: bool | None
    date_start: str | None
    date_end: str | None


class CatalogPriceEvent(BaseModel):
    kind: Literal["absolute", "delta"]
    value: str


class Product(BaseModel):
    id: UUID
    name: str | None
    brand: str | None
    description: str | None
    size: list[str] | None
    measures: str | None
    seller: str
    category: CatalogCategory | None
    base_price: str
    # A relative change is known, but the new final amount is not.
    price: str | None
    price_event: CatalogPriceEvent | None
    sales: list[CatalogSale]
    channel: CatalogChannel
    published_at: datetime | None
    source_url: str | None
    photos: list[CatalogPhoto]


class ProductPage(BaseModel):
    items: list[Product]
    limit: int
    offset: int
    has_more: bool


PREVIEW_LIMIT = 12
PREVIEW_ROUTE = "/api/v1/preview"
ACTIVE_PREVIEW_ROUTE = f"{PREVIEW_ROUTE}/active"
SOLD_PREVIEW_ROUTE = f"{PREVIEW_ROUTE}/sold"
PREVIEW_CHANNELS_ROUTE = f"{PREVIEW_ROUTE}/channels"
PREVIEW_DETAIL_ROUTE = f"{PREVIEW_ROUTE}/cards/{{post_id}}"
PREVIEW_ACTION_ROUTE = f"{PREVIEW_DETAIL_ROUTE}/telegram/{{action}}"
PREVIEW_PHOTO_ROUTE = "/api/v1/preview/photos/{post_id}/{position}"
PREVIEW_PHOTO_MAX_BYTES = 8 * 1024 * 1024
JPEG_START = b"\xff\xd8\xff"
_PREVIEW_PHOTOS = 10
_PREVIEW_PHOTO_PATH = re.compile(
    PREVIEW_PHOTO_ROUTE.format(
        post_id=r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})",
        position=r"([1-9][0-9]{0,9})",
    )
)
DISPLAY_CONTACT_PATTERN = r"@\w+|https?://|(?:t|wa)\.me/|(?:\d[\s().+\-]*){9}\d"
_CONTACT = re.compile(DISPLAY_CONTACT_PATTERN, re.IGNORECASE)
_PHOTO_AUTHORITY = re.compile(
    r"(?:[a-z0-9.-]+|\[[0-9a-f:]+\])(?::[0-9]{1,5})?", re.IGNORECASE | re.ASCII
)


def photo_origin(url: str) -> str | None:
    # Do not embed URLs with credentials or signed query strings in the panel.
    if len(url) > 2048 or any(ord(ch) <= 32 or ch in "\\?#" for ch in url):
        return None
    try:
        parts = urlsplit(url)
        if (
            parts.scheme in ("http", "https")
            and parts.hostname
            and _PHOTO_AUTHORITY.fullmatch(parts.netloc)
            and parts.port != 0
        ):
            return f"{parts.scheme}://{parts.netloc.lower()}"
    except ValueError:
        pass
    return None


def preview_photo_path(post_id: UUID, position: int) -> str:
    return PREVIEW_PHOTO_ROUTE.format(post_id=post_id, position=position)


def parse_preview_photo_path(path: str) -> tuple[UUID, int] | None:
    if (match := _PREVIEW_PHOTO_PATH.fullmatch(path)) and (
        position := int(match[2])
    ) <= 2**31 - 1:
        return UUID(match[1]), position
    return None


def preview_image_origin(url: str) -> str | None:
    return "'self'" if parse_preview_photo_path(url) is not None else photo_origin(url)


def display_text(value: str | None, seller: str, max_length: int = 200) -> str | None:
    contact = seller.strip().casefold()
    if (
        value is None
        or len(value) > max_length
        or not value.strip()
        or (contact and contact in value.casefold())
        or _CONTACT.search(value)
    ):
        return None
    return value


class PreviewCard(BaseModel):
    """Only display fields; no seller, source URL, channel metadata or caption."""

    model_config = ConfigDict(strict=True)

    id: UUID
    brand: str | None
    category: str | None
    price: str | None
    price_change: str | None
    size: list[str]
    measures: str | None
    sales: list[str]
    photos: list[CatalogPhoto] = Field(max_length=_PREVIEW_PHOTOS)
    status: PreviewStatus = "active"

    @classmethod
    def from_product(cls, card: Product, *, status: PreviewStatus = "active") -> Self:
        def display(value: str | None, max_length: int = 200) -> str | None:
            return display_text(value, card.seller, max_length)

        event = card.price_event
        return cls(
            id=card.id,
            brand=display(card.brand),
            category=display(card.category.name) if card.category else None,
            price=display(card.price),
            price_change=display(event.value)
            if event and event.kind == "delta"
            else None,
            size=[
                size for value in (card.size or [])[:12] if (size := display(value, 40))
            ],
            measures=display(card.measures, 2000),
            sales=(
                list(
                    dict.fromkeys(
                        value
                        for sale in card.sales[:8]
                        if (value := display(sale.value, 40))
                    )
                )
                if status == "active"
                else []
            ),
            photos=[
                photo
                for photo in card.photos
                if preview_image_origin(photo.url) is not None
            ][:_PREVIEW_PHOTOS],
            status=status,
        )


class PreviewPage(BaseModel):
    model_config = ConfigDict(strict=True)

    items: list[PreviewCard] = Field(max_length=PREVIEW_LIMIT)
    has_more: bool

    @classmethod
    def from_products(
        cls, page: ProductPage, *, status: PreviewStatus = "active"
    ) -> Self:
        return cls(
            items=[
                PreviewCard.from_product(product, status=status)
                for product in page.items
            ],
            has_more=page.has_more,
        )


class PreviewDetail(BaseModel):
    model_config = ConfigDict(strict=True)

    card: PreviewCard
    can_contact: bool
    can_open_source: bool


class PreviewChannel(BaseModel):
    model_config = ConfigDict(strict=True)

    id: PreviewChannelId
    title: str
    username: str
    live_enabled: bool


class PreviewChannels(BaseModel):
    model_config = ConfigDict(strict=True)

    items: list[PreviewChannel]
