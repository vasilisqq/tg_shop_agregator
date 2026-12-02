import json
import sys
from datetime import date, datetime
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from worker import llm
from worker.schemas.analysis import Price, Sale

PRICE = {"value": "4.500₽ / 150 BYN", "kind": "absolute"}
SALE = {
    "value": "-20%",
    "is_all": True,
    "date_start": "2026-12-01",
    "date_end": None,
}


@pytest.mark.parametrize(("model", "data"), [(Price, PRICE), (Sale, SALE)])
def test_new_schemas_require_every_key_and_forbid_extra_keys(model, data):
    schema = model.model_json_schema()
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"]) == set(data)

    for key in data:
        with pytest.raises(ValidationError, match="Field required"):
            model.model_validate_json(
                json.dumps({k: v for k, v in data.items() if k != key})
            )
    with pytest.raises(ValidationError, match="extra_forbidden"):
        model.model_validate_json(json.dumps(data | {"extra": True}))


@pytest.mark.parametrize("value", ["-1500", "+300₽", "− 500 ₽", "-10%"])
def test_price_deltas_preserve_the_sign_and_the_written_amount(value):
    assert Price(value=value, kind="delta").value == value


@pytest.mark.parametrize(
    "overrides",
    [
        {"value": 4500},
        {"value": " \t"},
        {"value": None},
        {"kind": None},
        {"kind": "final"},
        {"kind": "delta", "value": "1500₽"},
    ],
)
def test_price_rejects_invalid_or_incoherent_values(overrides):
    with pytest.raises(ValidationError):
        Price.model_validate_json(json.dumps(PRICE | overrides))


def test_sale_keeps_calendar_dates_and_timestamps_at_their_stated_precision():
    sale = Sale.model_validate_json(
        json.dumps(SALE | {"date_end": "2026-12-07T18:30:00+03:00"})
    )
    assert type(sale.date_start) is date
    assert sale.date_start == date(2026, 12, 1)
    assert type(sale.date_end) is datetime
    assert sale.date_end.isoformat() == "2026-12-07T18:30:00+03:00"

    local = Sale.model_validate_json(
        json.dumps(SALE | {"date_end": "2026-12-07T18:30:00"})
    )
    assert type(local.date_end) is datetime
    assert local.date_end == datetime(2026, 12, 7, 18, 30)
    assert local.date_end.tzinfo is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"value": "20%"},
        {"value": "+20%"},
        {"value": -20},
        {"is_all": "false"},
        {"date_start": 1796083200},
        {"date_end": "до воскресенья"},
        {"date_end": "2026-02-30"},
    ],
)
def test_sale_rejects_invalid_discount_scope_and_dates(overrides):
    with pytest.raises(ValidationError):
        Sale.model_validate_json(json.dumps(SALE | overrides))


@pytest.mark.parametrize("model", [Price, Sale])
def test_unknown_fields_can_be_explicitly_null(model):
    data = dict.fromkeys(model.model_fields)
    assert model.model_validate_json(json.dumps(data)).model_dump() == data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("category", "response_model", "text", "answer", "published_on"),
    [
        pytest.param(
            "price",
            Price,
            "3000",
            {"value": "3000", "kind": "absolute"},
            None,
            id="plain-price",
        ),
        pytest.param(
            "sale",
            Sale,
            "Скидка 20% на всё с 01.12.2026.",
            SALE,
            None,
            id="explicit-date",
        ),
        pytest.param(
            "sale",
            Sale,
            "Акция: до 10 декабря включительно скидка 15%. Стартуем завтра.",
            SALE
            | {"value": "-15%", "date_start": "2026-11-29", "date_end": "2026-12-10"},
            date(2026, 11, 28),
            id="publication-date-context",
        ),
    ],
)
async def test_price_and_sale_use_distinct_prompts_and_strict_http_schemas(
    monkeypatch, category, response_model, text, answer, published_on
):
    settings = SimpleNamespace(
        LLM_MODEL="configured-extractor",
        LLM_REASONING_EFFORT=None,
        LLM_BASE_URL="https://extractor.invalid/v1",
        LLM_API_KEY=SecretStr("test-key"),
    )
    monkeypatch.setattr(llm, "_get_settings", lambda: settings)
    prompts = SimpleNamespace(
        price_instruction=Mock(return_value="local price prompt"),
        sale_instruction=Mock(return_value="local sale prompt"),
    )
    monkeypatch.setitem(sys.modules, "worker.utils.ai.imstructions", prompts)
    requests = []

    def reply(request):
        requests.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps(answer)}}]}
        )

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(reply))
    monkeypatch.setattr(llm.httpx, "AsyncClient", client)
    result = await llm.analyze_text(text, category, published_on=published_on)

    assert type(result) is response_model
    assert result.model_dump(mode="json") == answer
    prompt_kwargs = {"published_on": published_on} if published_on is not None else {}
    getattr(prompts, f"{category}_instruction").assert_called_once_with(**prompt_kwargs)
    (request,) = requests
    assert str(request.url) == f"{settings.LLM_BASE_URL}/chat/completions"
    assert request.headers["Authorization"] == "Bearer test-key"
    data = json.loads(request.content)
    assert data["model"] == settings.LLM_MODEL
    assert data["messages"] == [
        {"role": "system", "content": f"local {category} prompt"},
        {"role": "user", "content": text},
    ]
    assert data["max_completion_tokens"] == 1536
    assert data["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": response_model.__name__,
            "strict": True,
            "schema": response_model.model_json_schema(),
        },
    }
