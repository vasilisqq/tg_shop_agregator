from typing import Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    model_validator,
)

from tg_market.schemas.pricing import PostPricing
from tg_market.schemas.product import PostContent
from tg_market.schemas.types import TelegramID, UTCDateTime


class PostPhoto(BaseModel):
    """Фотография поста; URL появится после загрузки изображения в хранилище."""

    model_config = ConfigDict(frozen=True, extra="forbid", from_attributes=True)

    photo_id: TelegramID
    message_id: PositiveInt
    # Публичный адрес подтверждённого объекта S3; None до подключения/загрузки медиа.
    url: str | None = None


class PostData(BaseModel):
    """Проверенные данные одиночной публикации или целого альбома."""

    model_config = ConfigDict(frozen=True, extra="forbid", from_attributes=True)

    channel_id: TelegramID
    last_message_id: PositiveInt
    grouped_id: TelegramID | None
    message_ids: tuple[PositiveInt, ...] = Field(min_length=1)
    message_len: PositiveInt
    text: str
    photos: tuple[PostPhoto, ...]
    source_url: str
    last_update: UTCDateTime

    @model_validator(mode="after")
    def validate_messages(self) -> Self:
        """Проверить согласованность состава, границы и фотографий публикации."""
        if self.message_ids != tuple(sorted(set(self.message_ids))):
            raise ValueError("ID сообщений должны быть уникальны и упорядочены")
        # PostRead допускает пустой состав после удаления и сохраняет прежнюю границу.
        if (
            (self.message_ids and self.last_message_id != self.message_ids[-1])
            or self.message_len != len(self.message_ids)
        ):
            raise ValueError("Граница и размер поста должны соответствовать его сообщениям")
        if self.grouped_id is None and self.message_len > 1:
            raise ValueError("Одиночный пост содержит ровно одно сообщение")
        photo_messages = {photo.message_id for photo in self.photos}
        photo_ids = {(photo.message_id, photo.photo_id) for photo in self.photos}
        if len(photo_ids) != len(self.photos) or not photo_messages.issubset(
            self.message_ids,
        ):
            raise ValueError(
                "Фотографии должны быть уникальны внутри сообщения и принадлежать посту",
            )
        return self


class PostRead(PostData):
    """Сохранённая публикация с UUID; у полностью удалённой активный состав пуст."""

    id: UUID
    message_ids: tuple[PositiveInt, ...] = Field(min_length=0)
    message_len: NonNegativeInt
    deleted: bool
    data: PostContent
    pricing: PostPricing = Field(default_factory=PostPricing)
    parent_id: UUID | None = None
    item_number: PositiveInt | None = None
    is_container: bool = False
    split_issues: tuple[str, ...] = ()
    items: tuple["PostRead", ...] = ()

    @model_validator(mode="after")
    def validate_deletion(self) -> Self:
        if self.deleted != (self.message_len == 0):
            raise ValueError("Удалённый пост не содержит активных сообщений")
        if (self.parent_id is None) != (self.item_number is None):
            raise ValueError("Карточка нумерованного товара требует родителя и номер")
        if self.parent_id is not None and self.is_container:
            raise ValueError("Товар не может содержать вложенные публикации")
        return self
