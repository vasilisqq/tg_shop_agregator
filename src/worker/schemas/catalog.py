from datetime import datetime
from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

type Currency = Literal["RUB", "EUR", "USD", "BYN", "GBP", "KZT", "UAH"]
type CatalogSort = Literal["newest", "oldest", "price_asc", "price_desc"]


class ProductQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    q: str | None = Field(None, min_length=1, max_length=100)
    category_id: int | None = Field(None, ge=1, le=2**31 - 1)
    brand: str | None = Field(None, min_length=1, max_length=100)
    size: str | None = Field(None, min_length=1, max_length=32)
    channel: str | None = Field(None, pattern=r"^@?[A-Za-z0-9_]{1,64}$")
    on_sale: bool | None = None
    currency: Currency | None = None
    min_price: Decimal | None = Field(None, ge=0, max_digits=17, decimal_places=2)
    max_price: Decimal | None = Field(None, ge=0, max_digits=17, decimal_places=2)
    sort: CatalogSort = "newest"
    limit: int = Field(24, ge=1, le=100)
    offset: int = Field(0, ge=0, le=10_000)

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
