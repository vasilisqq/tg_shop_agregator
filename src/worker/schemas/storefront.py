"""The buyer-facing contract; never serialize the legacy Product model here."""

from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from worker.schemas.catalog import CatalogQuery

PRODUCTS_ROUTE = "/api/v1/products"
PRODUCT_ROUTE = PRODUCTS_ROUTE + "/{post_id}"
PHOTO_ROUTE = PRODUCT_ROUTE + "/photos/{position}/{revision}"
TELEGRAM_ROUTE = PRODUCT_ROUTE + "/telegram/{action}"

type StorefrontPhotoSize = Literal["cover", "preview", "original"]


class StorefrontQuery(CatalogQuery):
    limit: int = Field(8, ge=1, le=24)
    unbranded: bool = False

    @model_validator(mode="after")
    def validate_brand_mode(self) -> Self:
        if self.unbranded and self.brand is not None:
            raise ValueError("brand and unbranded cannot be combined")
        return self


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
    has_unbranded: bool


class StorefrontFilters(BaseModel):
    categories: list[StorefrontCategory]
    brands: list[str]
    has_unbranded: bool
