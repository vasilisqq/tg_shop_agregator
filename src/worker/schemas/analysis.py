from typing import Literal, List

from pydantic import BaseModel, ConfigDict, Field


class TextAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text_type: Literal[
        "price",
        "cloth_description",
        "other",
        "sale",
        "sold",
    ]

    brand: str | None = Field(description="Бренд из текста. Если не указан — пустая строка.")
    name: str | None = Field(
        description="Название товара из текста. Если не указано — пустая строка. Обычно это первая строка до '/n'"
    )
    description: str | None = Field(
        description="Описание товара из текста. Если отсутствует — пустая строка."
    )
    price: str | None = Field(
        description="Цена из текста с исходной валютой. Если не указана — пустая строка."
    )
    size: str | None = Field(description="Размер из текста. Если не указан — пустая строка.")
    measures: str | None = Field(
        description="Замеры из текста. Если отсутствуют — пустая строка."
    )
    sailer: str | None = Field(
        description="Контакт продавца: ссылка или @username. Если отсутствует — пустая строка."
    )


class ImageAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    clothes_type: int = Field(
        description=(
            "Тип одежды, определённый исключительно по фотографиям. "
            "Если невозможно определить — 0"
        )
    )

    image_numbers: list[int] = Field(
        description=(
            "Номера фотографий, на которых изображён основной товар. "
            "Нумерация начинается с 1. Если подходящих фотографий нет — []."
        )
    )


class TextTypeClassification(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text_type: Literal[
        "sold",
        "sale",
        "price",
        "cloth_description",
        "other",
        "multiple_clothes"
    ] = Field(description="Тип Telegram-публикации.")


class ClothDescription(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    brand: str | None = Field(description="Бренд из текста. Если не указан — None.")
    name: str | None = Field(
        description="Название товара из текста. Если не указано — None. Обычно это первая строка до '/n'"
    )
    description: str | None = Field(
        description="Описание товара из текста. Если отсутствует — None."
    )
    price: str = Field(
        description="Цена из текста с исходной валютой. Если не указана — None."
    )
    size: List[str] = Field(
        default_factory=list,
        description="Размеры товара. Если размер не указан — пустой список."
    )
    measures: str | None = Field(
        description="Замеры из текста. Если отсутствуют — None."
    )
    sailer: str = Field(
        description="Контакт продавца: ссылка или @username."
    )