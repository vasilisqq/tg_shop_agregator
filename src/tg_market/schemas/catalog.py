from uuid import UUID

from pydantic import BaseModel, ConfigDict

from tg_market.schemas.post import PostPhoto
from tg_market.schemas.product import Price
from tg_market.schemas.types import TelegramID, UTCDateTime


class CatalogChannel(BaseModel):
    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: TelegramID
    title: str
    username: str | None


class CatalogProduct(BaseModel):
    """Публичное представление карточки без служебного состояния разбора."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    title: str
    description: str | None
    size: str | None
    price: Price
    original_price: Price | None
    photos: tuple[PostPhoto, ...]
    channel: CatalogChannel
    source_url: str
    published_at: UTCDateTime
    updated_at: UTCDateTime


class CatalogProductDetail(CatalogProduct):
    source_text: str


class CatalogPage(BaseModel):
    items: list[CatalogProduct]
    next_cursor: str | None
