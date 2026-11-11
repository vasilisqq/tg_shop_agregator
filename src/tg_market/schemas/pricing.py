from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from tg_market.schemas.product import Currency, Price, PriceAmount
from tg_market.schemas.types import TelegramID, UTCDateTime


class PriceQuote(BaseModel):
    """Денежный факт; ответ без валюты может унаследовать её только у своего лота."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    amount_minor: str | None = Field(default=None, pattern=r"^(0|[1-9][0-9]{0,18})$")
    currency: Currency | None = None
    currency_inheritable: bool = False
    on_request: bool = False
    raw: str | None = None
    issues: tuple[str, ...] = ()
    alternatives: tuple[PriceAmount, ...] = ()

    def as_price(self, currency: Currency | None = None) -> Price:
        currency = self.currency or (currency if self.currency_inheritable else None)
        if self.issues:
            return Price(kind="unknown", raw=self.raw)
        if self.on_request:
            return Price(kind="on_request", raw=self.raw)
        if self.amount_minor is not None and currency is not None:
            return Price(
                kind="fixed", amount_minor=self.amount_minor, currency=currency, raw=self.raw,
                alternatives=self.alternatives,
            )
        return Price(kind="unknown", raw=self.raw)


class Discount(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["percent", "amount", "cancelled", "unknown"]
    percent: str | None = None
    amount_minor: str | None = None
    currency: Currency | None = None
    starts_at: UTCDateTime
    ends_at: UTCDateTime | None = None
    # Неизвестная дата не равна отсутствию ограничения срока.
    end_kind: Literal["unspecified", "resolved", "unresolved"] = "unspecified"
    raw: str
    issues: tuple[str, ...] = ()


class PricingReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: TelegramID
    message_id: int = Field(gt=0)
    source_url: str
    effective_at: UTCDateTime
    kind: Literal["original", "reply", "discount"]


class ChannelDiscount(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source: PricingReference
    terms: Discount
    status: Literal["active", "upcoming", "expired", "cancelled", "unresolved", "revoked"]
    applied: bool = False


class PostPricing(BaseModel):
    """Актуальная цена вычисляется при чтении, поэтому истечение акции не требует job."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_price: Price = Field(default_factory=lambda: Price(kind="unknown"))
    effective_price: Price = Field(default_factory=lambda: Price(kind="unknown"))
    price_source: PricingReference | None = None
    currency_source: PricingReference | None = None
    discount: ChannelDiscount | None = None
    issues: tuple[str, ...] = ()


class PricingEventRead(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source: PricingReference
    post_id: UUID | None = None
    target_message_id: int | None = None
    target_item_number: int | None = None
    active: bool
    price: PriceQuote | None = None
    discount: ChannelDiscount | None = None
    issues: tuple[str, ...] = ()
