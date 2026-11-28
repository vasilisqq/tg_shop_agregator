import asyncio
import logging
import time
from typing import TYPE_CHECKING, Literal, overload

import httpx
from pydantic import BaseModel, ValidationError

from worker.schemas.analysis import (
    ClothDescription,
    ImageAnalysis,
    MultipleClothesDescription,
    TextAnalysis,
    TextTypeClassification,
)

if TYPE_CHECKING:
    from worker.config import Settings

logger = logging.getLogger(__name__)


def _get_settings() -> "Settings":
    from worker.config import settings

    return settings


async def request_llm[ResponseT: BaseModel](
    model: str,
    instructions: str,
    user_content: list | str,
    response_model: type[ResponseT],
    max_attempts: int = 3,
    *,
    max_completion_tokens: int | None = None,
    **kwargs,
) -> ResponseT:
    payload = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": user_content},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": response_model.__name__,
                "strict": True,
                "schema": response_model.model_json_schema(),
            },
        },
    }
    if max_completion_tokens is not None:
        payload["max_completion_tokens"] = max_completion_tokens

    async with httpx.AsyncClient(**kwargs) as client:
        for attempt in range(1, max_attempts + 1):
            try:
                t0 = time.perf_counter()
                response = await client.post("chat/completions", json=payload)
                elapsed = time.perf_counter() - t0

                if response.is_error:
                    logger.error(
                        "LLM API error: %s, %s",
                        response.status_code,
                        response.text[:2000],
                    )

                response.raise_for_status()

                result = response.json()
                usage = result.get("usage", {})
                logger.info(
                    "LLM timing (%s): %.2fs, tokens=%s",
                    model,
                    elapsed,
                    usage.get("completion_tokens", 0),
                )
                choice = result["choices"][0]
                if (
                    max_completion_tokens is not None
                    and choice.get("finish_reason") == "length"
                ):
                    raise ValueError("Ответ LLM оборван по лимиту токенов")
                message = choice["message"]
                content = message.get("content")

                if not content:
                    raise ValueError(f"LLM вернула пустой ответ: {message}")

                return response_model.model_validate_json(content)

            except (httpx.TimeoutException, httpx.NetworkError) as e:
                if attempt == max_attempts:
                    raise

                delay = min(2**attempt, 30)

                logger.warning(
                    "Ошибка соединения с API: %s. Попытка %s/%s. Повтор через %s сек.",
                    e,
                    attempt,
                    max_attempts,
                    delay,
                )

                await asyncio.sleep(delay)

            except httpx.HTTPStatusError as e:
                status = e.response.status_code

                try:
                    error_data = e.response.json().get("error", {})
                except ValueError:
                    error_data = {}
                error_code = error_data.get("code")

                # API не смог сформировать JSON.
                if status == 400 and error_code == "json_validate_failed":
                    if attempt == max_attempts:
                        raise

                    logger.warning(
                        "API не смог сформировать JSON. "
                        "Попытка %s/%s. failed_generation=%s",
                        attempt,
                        max_attempts,
                        error_data.get("failed_generation"),
                    )

                    await asyncio.sleep(2)
                    continue

                # Остальные 4xx не повторяем.
                if status < 500 and status != 429:
                    raise

                if attempt == max_attempts:
                    raise

                delay = min(2**attempt, 30)

                logger.warning(
                    "Временная ошибка API HTTP %s. Повтор через %s сек.",
                    status,
                    delay,
                )

                await asyncio.sleep(delay)

            except (ValidationError, ValueError) as e:
                if attempt == max_attempts:
                    raise

                logger.warning(
                    "Некорректный ответ LLM: %s. Попытка %s/%s",
                    e,
                    attempt,
                    max_attempts,
                )

                await asyncio.sleep(1)

    raise RuntimeError("Не удалось получить ответ от LLM")


async def analyze_type(text: str) -> TextTypeClassification:
    from worker.utils.ai.imstructions import type_instructions

    settings = _get_settings()
    result = await request_llm(
        settings.CATEGORY_MODEL,
        instructions=type_instructions(),
        user_content=text,
        response_model=TextTypeClassification,
        base_url=settings.CATEGORY_BASE_URL,
        headers={
            "Authorization": (f"Bearer {settings.CATEGORY_API_KEY.get_secret_value()}")
        },
        timeout=10,
    )

    return result


@overload
async def analyze_text(
    text: str, type_text: Literal["multiple_clothes"]
) -> list[ClothDescription]: ...


@overload
async def analyze_text(
    text: str, type_text: Literal["cloth_description"]
) -> ClothDescription: ...


@overload
async def analyze_text(
    text: str, type_text: str
) -> ClothDescription | list[ClothDescription] | TextAnalysis: ...


async def analyze_text(
    text: str, type_text: str
) -> ClothDescription | list[ClothDescription] | TextAnalysis:
    settings = _get_settings()
    client_args = {
        "base_url": settings.LLM_BASE_URL,
        "headers": {
            "Authorization": f"Bearer {settings.LLM_API_KEY.get_secret_value()}"
        },
        "timeout": 60,
    }
    if type_text == "multiple_clothes":
        from worker.utils.ai.imstructions import multiple_clothes_instruction

        result = await request_llm(
            settings.LLM_MODEL,
            instructions=multiple_clothes_instruction(),
            user_content=text,
            response_model=MultipleClothesDescription,
            max_completion_tokens=4096,
            **client_args,
        )
        return [
            ClothDescription.model_validate(item.model_dump()) for item in result.items
        ]

    from worker.utils.ai.imstructions import cloth_description_instruction

    response_model: type[ClothDescription | TextAnalysis] = (
        ClothDescription if type_text == "cloth_description" else TextAnalysis
    )
    return await request_llm(
        settings.LLM_MODEL,
        instructions=cloth_description_instruction(),
        user_content=text,
        response_model=response_model,
        **client_args,
    )


# ЭТАП 2. Анализируем только фотографии
async def analyze_images(images: list[str]) -> ImageAnalysis:
    # Если фотографий нет, запрос к модели не нужен.
    if not images:
        return ImageAnalysis(
            clothes_type="зипка",
            image_numbers=[1, 2],
        )

    from worker.db import get_db
    from worker.services.category_service import Category_service
    from worker.utils.ai.imstructions import image_instruction

    settings = _get_settings()
    async with get_db() as session:
        service = Category_service(session)
        categories = await service.get_leaf_categories()

    # category_ids = tuple(category.id for category in categories)
    # CategoryLiteral = Literal.__getitem__(category_ids)
    #     ClothingAnalysisDynamic = create_model(
    #     "ClothingAnalysisDynamic",
    #     __base__=ImageAnalysis,
    #     category_id=(CategoryLiteral, ...),
    # )
    total_images = len(images)
    instructions = image_instruction(total_images, categories)

    # Формируем multimodal content.
    user_content = [
        {
            "type": "text",
            "text": (
                f"Проанализируй следующие {total_images} фотографий. "
                "Каждая фотография имеет свой номер."
            ),
        }
    ]

    for idx, photo in enumerate(images, start=1):
        user_content.append(
            {
                "type": "text",
                "text": f"Фотография #{idx}:",
            }
        )

        user_content.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": photo.base64,
                },
            }
        )

    max_attempts = 3
    last_invalid_numbers = []

    for _ in range(1, max_attempts + 1):
        current_instructions = instructions

        if last_invalid_numbers:
            current_instructions += f"""

            ВАЖНО! В предыдущем ответе ты допустила ошибку.

            Ты вернула несуществующие номера фотографий:
            {last_invalid_numbers}

            Всего фотографий передано: {total_images}.

            Верни ТОЛЬКО номера от 1 до {total_images}.
            Если подходящих фотографий нет — верни [].
            """

        result = await request_llm(
            settings.VISION_MODEL,
            instructions=current_instructions,
            user_content=user_content,
            response_model=ImageAnalysis,
            base_url=settings.VISION_BASE_URL,
            headers={
                "Authorization": (
                    f"Bearer {settings.VISION_API_KEY.get_secret_value()}"
                )
            },
            timeout=10,
        )

        invalid_numbers = [
            number
            for number in result.image_numbers
            if number < 1 or number > total_images
        ]

        if not invalid_numbers:
            return result

        last_invalid_numbers = invalid_numbers

    raise ValueError(
        f"LLM не смогла вернуть корректные номера фотографий "
        f"за {max_attempts} попытки. Последние ошибки: "
        f"{last_invalid_numbers}"
    )
