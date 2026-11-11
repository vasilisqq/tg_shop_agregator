from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

from tg_market.schemas.types import UTCDateTime, as_utc

Currency = Literal["RUB", "EUR", "USD", "GBP", "BYN", "KZT", "UAH"]
Classification = Literal["product", "non_product", "multiple_products", "uncertain"]
ExtractionStatus = Literal["pending", "processing", "done", "failed", "skipped"]


class PriceAmount(BaseModel):
    """Одна явно указанная сумма; другие валюты не вычисляются по курсу."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    amount_minor: str = Field(pattern=r"^(0|[1-9][0-9]{0,18})$")
    currency: Currency

    @model_validator(mode="after")
    def validate_amount(self) -> Self:
        if int(self.amount_minor) > 2**63 - 1:
            raise ValueError("Цена не помещается в BIGINT")
        return self


class Price(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["fixed", "on_request", "unknown"]
    amount_minor: str | None = Field(default=None, pattern=r"^(0|[1-9][0-9]{0,18})$")
    currency: Currency | None = None
    raw: str | None = None
    alternatives: tuple[PriceAmount, ...] = ()

    @model_validator(mode="after")
    def validate_amount(self) -> Self:
        if self.kind == "fixed":
            if self.amount_minor is None or self.currency is None:
                raise ValueError("Фиксированная цена требует сумму и валюту")
            if int(self.amount_minor) > 2**63 - 1:
                raise ValueError("Цена не помещается в BIGINT")
            currencies = [self.currency, *(amount.currency for amount in self.alternatives)]
            if len(currencies) != len(set(currencies)):
                raise ValueError("Для каждой валюты нужна одна цена")
        elif self.amount_minor is not None or self.alternatives:
            raise ValueError("Неизвестная цена и цена по запросу не содержат сумму")
        return self

    @property
    def amounts(self) -> tuple[PriceAmount, ...]:
        if self.kind != "fixed":
            return ()
        return (PriceAmount(amount_minor=self.amount_minor, currency=self.currency),
                *self.alternatives)


class TextEvidence(BaseModel):
    """Дословные фрагменты общего текста поста, на которых основаны поля."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: tuple[str, ...] = ()
    description: tuple[str, ...] = ()
    size: str | None = None
    price: str | None = None


class ProductExtraction(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["1"] = "1"
    classification: Classification
    title: str | None = None
    description: str | None = None
    size: str | None = None
    price: Price = Field(default_factory=lambda: Price(kind="unknown"))
    evidence: TextEvidence = Field(default_factory=TextEvidence)
    ambiguities: tuple[str, ...] = ()


class ExtractionState(BaseModel):
    """Компактное состояние обработки внутри JSON публикации."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: ExtractionStatus
    source_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    available_at: UTCDateTime
    attempts: int = Field(default=0, ge=0)
    parser_key: str | None = None
    model: str | None = None
    error: str | None = None
    lease_token: UUID | None = None

    @field_serializer("available_at", when_used="json")
    def serialize_available_at(self, value: datetime) -> str:
        # Одинаковая точность позволяет сравнивать JSON-даты и в PostgreSQL, и в SQLite.
        return as_utc(value).isoformat(timespec="microseconds")

    @model_validator(mode="after")
    def validate_lease(self) -> Self:
        if (self.status == "processing") != (self.lease_token is not None):
            raise ValueError("Токен аренды нужен только во время обработки")
        return self


class PostContent(ProductExtraction):
    """Поля товара и состояние разбора в единственном JSON telegram_posts.data."""

    classification: Classification | None = None
    processing: ExtractionState

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if (self.processing.status == "done") != (self.classification is not None):
            raise ValueError("Поля товара доступны только после завершённого разбора")
        return self
