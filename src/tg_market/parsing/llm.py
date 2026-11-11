import asyncio
import hashlib
import json
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
from pydantic import ValidationError

from tg_market.config import Settings
from tg_market.parsing.product import (
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    EvidenceError,
    ProductDraft,
    validate_product,
)
from tg_market.schemas.product import ProductExtraction
from tg_market.schemas.types import as_utc


class ExtractionError(Exception):
    """Код и диагностика без ключа, исходного текста и тела ответа провайдера."""

    def __init__(
        self, code: str, *, retryable: bool = False, retry_after: float = 0,
        rate_limited: bool = False, configuration: bool = False, detail: str | None = None,
    ):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.retryable = retryable
        self.retry_after = retry_after
        self.rate_limited = rate_limited
        self.configuration = configuration


@dataclass(frozen=True)
class ExtractionResponse:
    result: ProductExtraction
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None


def _retry_after(value: str | None) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = (as_utc(parsedate_to_datetime(value)) - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return 60
    return max(1, seconds) if math.isfinite(seconds) else 60


def _schema_detail(error: ValidationError) -> str:
    issue = error.errors(include_input=False, include_context=False, include_url=False)[0]
    if issue["type"] == "json_invalid":
        return "invalid_json"
    # Даже имя лишнего JSON-поля может содержать текст поста или ответа провайдера.
    fields = {*ProductDraft.model_fields, "kind", "quote"}
    path = ".".join(
        str(part) if isinstance(part, int) or part in fields else "?"
        for part in issue["loc"]
    ) or "response"
    return f"schema:{path}:{issue['type']}"


class ProductExtractor:
    """Один запрос к OpenAI-совместимому API со строгой JSON Schema."""

    def __init__(self, client: httpx.AsyncClient, settings: Settings):
        self.client = client
        self.settings = settings
        # модель по которой я должен получить результат от нейросети
        self.schema = ProductDraft.model_json_schema()
        # для валидации запросов, если поменяется промпт или модель
        self.parser_key = hashlib.sha256(json.dumps({
            "endpoint": settings.llm_base_url, "model": settings.llm_model,
            "prompt_version": PROMPT_VERSION, "prompt": SYSTEM_PROMPT, "schema": self.schema,
            "max_input_chars": settings.llm_max_input_chars,
            "max_output_tokens": settings.llm_max_output_tokens,
        }, sort_keys=True).encode()).hexdigest()

    async def extract(self, text: str) -> ExtractionResponse:
        if not text.strip():
            raise ExtractionError("empty_text")
        if len(text) > self.settings.llm_max_input_chars:
            raise ExtractionError("input_too_long")
        payload = {
            "model": self.settings.llm_model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps({"text": text}, ensure_ascii=False)},
            ],
            "temperature": 0,
            "max_completion_tokens": self.settings.llm_max_output_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "product_text", "strict": True, "schema": self.schema},
            },
        }
        if self.settings.llm_model.startswith("openai/gpt-oss-"):
            payload["reasoning_effort"] = "low"
        try:
            # Ограничиваем полное время запроса, а не только паузу между HTTP-пакетами.
            async with asyncio.timeout(self.settings.llm_timeout):
                response = await self.client.post("chat/completions", json=payload)
        except (TimeoutError, httpx.TimeoutException):
            raise ExtractionError("llm_timeout", retryable=True) from None
        except httpx.TransportError:
            raise ExtractionError("llm_transport_error", retryable=True) from None
        if response.status_code == 429:
            raise ExtractionError(
                "llm_rate_limit", retryable=True, rate_limited=True,
                retry_after=_retry_after(response.headers.get("retry-after")),
            )
        if not response.is_success:
            raise ExtractionError(
                f"llm_http_{response.status_code}",
                retryable=response.status_code in {408, 409, 425} or response.status_code >= 500,
                configuration=response.status_code in {400, 401, 402, 403, 404, 422},
            )
        try:
            body = response.json()
        except ValueError:
            raise ExtractionError(
                "invalid_output", retryable=True, detail="response_json",
            ) from None
        choices = body.get("choices") if isinstance(body, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ExtractionError("invalid_output", retryable=True, detail="response_shape")
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict):
            raise ExtractionError("invalid_output", retryable=True, detail="response_shape")
        if message.get("refusal"):
            raise ExtractionError("invalid_output", retryable=True, detail="refusal")
        finish_reason = choice.get("finish_reason")
        if finish_reason != "stop":
            if finish_reason == "length":
                detail = "truncated"
            elif finish_reason == "content_filter":
                detail = "content_filter"
            else:
                detail = "unfinished"
            raise ExtractionError("invalid_output", retryable=True, detail=detail)
        content = message.get("content")
        if not isinstance(content, str):
            raise ExtractionError("invalid_output", retryable=True, detail="response_shape")
        try:
            draft = ProductDraft.model_validate_json(content)
        except ValidationError as exc:
            raise ExtractionError(
                "invalid_output", retryable=True, detail=_schema_detail(exc),
            ) from None
        try:
            result = validate_product(text, draft)
        except EvidenceError as exc:
            raise ExtractionError(
                "invalid_output", retryable=True, detail=f"evidence_{exc.reason}:{exc.field}",
            ) from None
        except ValueError:
            raise ExtractionError(
                "invalid_output", retryable=True, detail="product_validation",
            ) from None
        model = body.get("model", self.settings.llm_model)
        if not isinstance(model, str) or not 1 <= len(model) <= 200:
            raise ExtractionError("invalid_output", retryable=True, detail="model_metadata")
        usage = body.get("usage") or {}

        def tokens(name: str) -> int | None:
            value = usage.get(name) if isinstance(usage, dict) else None
            return value if type(value) is int and 0 <= value <= 2**31 - 1 else None

        return ExtractionResponse(
            result, model, tokens("prompt_tokens"), tokens("completion_tokens"),
        )


@asynccontextmanager
async def open_extractor(settings: Settings) -> AsyncIterator[ProductExtractor | None]:
    if settings.llm_api_key is None:
        yield None
        return
    async with httpx.AsyncClient(
        base_url=settings.llm_base_url + "/",
        headers={"Authorization": "Bearer " + settings.llm_api_key.get_secret_value()},
        timeout=settings.llm_timeout,
    ) as client:
        yield ProductExtractor(client, settings)
