from datetime import date, datetime
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    WithJsonSchema,
    field_validator,
    model_validator,
)


class ImageAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    clothes_type: int = Field(
        description=(
            "Наиболее вероятный ID типа основного товара из предложенного списка. "
            "Низкая уверенность не отменяет выбор, если товар различим."
        )
    )

    image_numbers: list[int] = Field(
        description=(
            "Номера фотографий, на которых изображён основной товар. "
            "Нумерация начинается с 1. Если основной товар не различим ни на одном кадре — []."
        )
    )


class AlbumPhotoMatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    photo_number: int = Field(description="Номер только ещё не распределённого фото.")
    lot_position: int = Field(description="Номер одного однозначно опознанного лота.")


class AlbumPhotoAssignments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    matches: list[AlbumPhotoMatch] = Field(
        description="Только однозначные совпадения. Не включай смешанные коллажи."
    )


class TextTypeClassification(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text_type: Literal[
        "sold", "sale", "price", "cloth_description", "other", "multiple_clothes"
    ] = Field(description="Тип Telegram-публикации.")


class ClothDescription(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    brand: str | None = Field(description="Бренд из текста. Если не указан — None.")
    name: str | None = Field(
        description="Короткое название модели или вид товара. Если не указан — null."
    )
    description: str | None = Field(
        description="Описание товара из текста. Если отсутствует — None."
    )
    price: str = Field(description="Актуальная цена товара в исходном написании.")
    size: list[str] | None = Field(
        description="Размеры товара. Если размер не указан — null."
    )
    measures: str | None = Field(
        description="Замеры из текста. Если отсутствуют — None."
    )
    sailer: str = Field(description="Контакт продавца: ссылка или @username.")


class CategorizedClothDescription(ClothDescription):
    category_id: int | None = Field(
        description="ID конечной категории из справочника по тексту этого лота или null."
    )


class _ListingBatch[LotT: ClothDescription](BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    items: list[LotT] = Field(
        description="Карточки доступных лотов в порядке публикации."
    )

    @field_validator("items")
    @classmethod
    def require_price_and_sailer(cls, items: list[LotT]) -> list[LotT]:
        for index, item in enumerate(items, 1):
            if not item.price.strip() or not item.sailer.strip():
                raise ValueError(f"Лот {index}: цена и контакт не должны быть пустыми")
        return items


class MultipleClothesDescription(_ListingBatch[ClothDescription]):
    pass


class CategorizedMultipleClothesDescription(_ListingBatch[CategorizedClothDescription]):
    pass


class Price(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    value: str | None = Field(
        description="Новая цена без обязательного знака или разница со знаком."
    )
    kind: Literal["absolute", "delta"] | None = Field(
        description="Новая цена — absolute, разница — delta, неизвестно — null."
    )

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        if self.value is None and self.kind is None:
            return self
        if self.value is None or not self.value.strip() or self.kind is None:
            raise ValueError("Укажи непустое значение и тип цены либо два null")
        if self.kind == "delta" and not self.value.lstrip().startswith(("+", "-", "−")):
            raise ValueError("Изменение цены должно содержать знак")
        return self


# JSON Schema's date-time format requires an offset; a sale may give local time only.
# Pydantic still validates both ISO dates and datetimes when parsing the reply.
SaleDate = Annotated[date | datetime, WithJsonSchema({"type": "string"})]


class Sale(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    value: str | None = Field(
        description=(
            "Фиксированная скидка со знаком минус, в процентах или валюте. "
            "Слово «процент», «процента» или «процентов» замени знаком %: «10 процентов» → «-10%»."
        )
    )
    is_all: bool | None = Field(
        description="Общая акция без ограничений — true, часть — false, охват неясен — null."
    )
    date_start: SaleDate | None = Field(
        description="Начало акции: дата или дата со временем в ISO 8601 либо null."
    )
    date_end: SaleDate | None = Field(
        description=(
            "Конец акции: дата или дата со временем в ISO 8601 либо null. "
            "Если указано только время окончания, используй дату публикации, когда она известна."
        )
    )

    @field_validator("value")
    @classmethod
    def require_discount_sign(cls, value: str | None) -> str | None:
        if value is not None and not value.lstrip().startswith(("-", "−")):
            raise ValueError("Скидка должна содержать знак минус")
        return value
