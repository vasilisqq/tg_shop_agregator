"""The buyer-facing contract; never serialize the legacy Product model here."""

from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, Field, field_serializer, model_validator

from worker.schemas.catalog import CatalogQuery, Currency

PRODUCTS_ROUTE = "/api/v1/products"
PRODUCT_ROUTE = PRODUCTS_ROUTE + "/{post_id}"
PHOTO_ROUTE = PRODUCT_ROUTE + "/photos/{position}/{revision}"
TELEGRAM_ROUTE = PRODUCT_ROUTE + "/telegram/{action}"

type StorefrontPhotoSize = Literal["cover", "preview", "original"]

_CURRENCY_SYMBOLS: dict[Currency, str] = {
    "RUB": "₽",
    "EUR": "€",
    "USD": "$",
    "BYN": "BYN",
    "GBP": "£",
    "KZT": "₸",
    "UAH": "₴",
}


class StorefrontQuery(CatalogQuery):
    limit: int = Field(8, ge=1, le=24)
    unbranded: bool = False

    @model_validator(mode="after")
    def validate_brand_mode(self) -> Self:
        if self.unbranded and self.brand is not None:
            raise ValueError("brand and unbranded cannot be combined")
        return self


class StorefrontPrice(BaseModel):
    amount: Decimal = Field(ge=0, max_digits=17, decimal_places=2)
    currency: Currency

    @field_serializer("amount", when_used="json")
    def numeric_amount(self, amount: Decimal) -> int | float:
        whole = int(amount)
        return whole if whole == amount else float(amount)

    def display(self) -> str:
        whole, fraction = f"{self.amount:,.2f}".split(".")
        amount = whole.replace(",", "\u00a0")
        if fraction != "00":
            amount += f",{fraction}"
        return f"{amount}\u00a0{_CURRENCY_SYMBOLS[self.currency]}"


class StorefrontCard(BaseModel):
    id: UUID
    brand: str | None
    category: str | None
    # Display label, including a safe fallback for unrecognized prices.
    price: str | None
    price_value: StorefrontPrice | None = None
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
