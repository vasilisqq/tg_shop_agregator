"""The buyer-facing contract; never serialize the legacy Product model here."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from worker.schemas.catalog import CatalogQuery

PRODUCTS_ROUTE = "/api/v1/products"
PRODUCT_ROUTE = PRODUCTS_ROUTE + "/{post_id}"
PHOTO_ROUTE = PRODUCT_ROUTE + "/photos/{position}/{revision}"
TELEGRAM_ROUTE = PRODUCT_ROUTE + "/telegram/{action}"

type StorefrontPhotoSize = Literal["cover", "preview", "original"]


class StorefrontQuery(CatalogQuery):
    limit: int = Field(8, ge=1, le=24)


class StorefrontCard(BaseModel):
    id: UUID
    brand: str | None
    category: str | None
    price: str | None
    price_change: str | None
    size: list[str]
    sales: list[str]
    cover: str | None


class StorefrontPage(BaseModel):
    items: list[StorefrontCard]
    next_offset: int | None


class StorefrontDetail(BaseModel):
    card: StorefrontCard
    name: str | None
    description: str | None
    measures: str | None
    photos: list[str]
    can_contact: bool
    can_open_source: bool


class StorefrontCategory(BaseModel):
    id: int
    name: str
    parent_id: int | None
    sizes: list[str]
    brands: list[str]


class StorefrontFilters(BaseModel):
    categories: list[StorefrontCategory]
    brands: list[str]
