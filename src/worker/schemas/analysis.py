from typing import Literal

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

    brand: str = Field(description="Бренд из текста. Если не указан — пустая строка.")
    name: str = Field(
        description="Название товара из текста. Если не указано — пустая строка. Обычно это первая строка до '/n'"
    )
    description: str = Field(
        description="Описание товара из текста. Если отсутствует — пустая строка."
    )
    price: str = Field(
        description="Цена из текста с исходной валютой. Если не указана — пустая строка."
    )
    size: str = Field(description="Размер из текста. Если не указан — пустая строка.")
    measures: str = Field(
        description="Замеры из текста. Если отсутствуют — пустая строка."
    )
    sailer: str = Field(
        description="Контакт продавца: ссылка или @username. Если отсутствует — пустая строка."
    )


class ImageAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    clothes_type: Literal[
        "",
        "зипка",
        "куртка",
        "футболка",
        "лонгслив",
        "худи",
        "джинсы",
        "сумка",
        "аксессуар",
        "свитер",
        "шапка",
    ] = Field(
        description=(
            "Тип одежды, определённый исключительно по фотографиям. "
            "Если невозможно определить — пустая строка."
        )
    )

    image_numbers: list[int] = Field(
        description=(
            "Номера фотографий, на которых изображён основной товар. "
            "Нумерация начинается с 1. Если подходящих фотографий нет — []."
        )
    )
