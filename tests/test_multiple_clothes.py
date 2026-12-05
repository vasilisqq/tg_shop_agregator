import json
import sys
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from worker import llm
from worker.database.models import Category
from worker.schemas.analysis import (
    CategorizedClothDescription,
    CategorizedMultipleClothesDescription,
    ClothDescription,
    MultipleClothesDescription,
)

LOT = {
    "brand": None,
    "name": "Ботинки",
    "description": None,
    "price": "3.000₽ / 100 BYN",
    "size": ["38-39"],
    "measures": "26.5-27cm",
    "sailer": "https://t.me/demo_contact_1",
}


@pytest.fixture
def config(monkeypatch):
    settings = SimpleNamespace(
        LLM_MODEL="configured-extractor",
        LLM_REASONING_EFFORT=None,
        LLM_BASE_URL="https://extractor.invalid/v1",
        LLM_API_KEY=SecretStr("test-key"),
        CATEGORY_MODEL="configured-classifier",
        CATEGORY_REASONING_EFFORT="minimal",
        CATEGORY_BASE_URL="https://classifier.invalid/v1",
        CATEGORY_API_KEY=SecretStr("test-key"),
    )
    monkeypatch.setattr(llm, "_get_settings", lambda: settings)
    return settings


@pytest.fixture
def local_prompts(monkeypatch):
    prompts = SimpleNamespace(
        cloth_description_instruction=Mock(return_value="local single-lot prompt"),
        type_instructions=lambda: "existing classification prompt",
        multiple_clothes_instruction=Mock(return_value="local multiple-lot prompt"),
    )
    monkeypatch.setitem(sys.modules, "worker.utils.ai.imstructions", prompts)
    return prompts


def mock_completion(monkeypatch, content, *, finish_reason="stop"):
    requests = []

    def reply(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": finish_reason,
                        "message": {"content": json.dumps(content)},
                    }
                ]
            },
        )

    monkeypatch.setattr(
        llm.httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(reply)),
    )
    return requests


def test_schema_is_a_strict_object_with_a_required_array_of_lots():
    schema = MultipleClothesDescription.model_json_schema()
    assert schema["type"] == "object"
    assert schema["required"] == ["items"]
    assert schema["additionalProperties"] is False
    items = schema["properties"]["items"]
    assert items["type"] == "array"
    assert items["items"]["$ref"] == "#/$defs/ClothDescription"
    item_schema = schema["$defs"]["ClothDescription"]
    assert item_schema["additionalProperties"] is False
    assert set(item_schema["required"]) == set(LOT)
    assert set(item_schema["properties"]) == set(LOT)
    size_options = item_schema["properties"]["size"]["anyOf"]
    assert {option["type"] for option in size_options} == {"array", "null"}


@pytest.mark.parametrize(
    "value",
    [
        [],
        {},
        {"items": {}},
        {"items": [], "extra": True},
        {"items": [LOT | {"extra": True}]},
    ],
    ids=[
        "bare-array",
        "no-items",
        "not-an-array",
        "extra-wrapper-key",
        "extra-lot-key",
    ],
)
def test_invalid_wrappers_and_extra_keys_are_rejected(value):
    with pytest.raises(ValidationError):
        MultipleClothesDescription.model_validate_json(json.dumps(value))


@pytest.mark.parametrize("key", LOT)
def test_every_lot_key_is_required(key):
    lot = {name: value for name, value in LOT.items() if name != key}
    with pytest.raises(ValidationError):
        MultipleClothesDescription.model_validate({"items": [lot]})


@pytest.mark.parametrize("key", ["price", "sailer"])
@pytest.mark.parametrize("value", ["", " \n\t", None, 3000])
def test_lot_price_and_sailer_must_be_nonblank_strings(key, value):
    with pytest.raises(ValidationError):
        MultipleClothesDescription.model_validate({"items": [LOT | {key: value}]})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lots",
    [[LOT, LOT | {"name": "Кеды", "sailer": "@demo_contact_2", "size": None}], []],
    ids=["ordered-lots", "no-active-lots"],
)
async def test_multiple_clothes_uses_configured_model_and_unwraps_lots(
    monkeypatch, config, local_prompts, lots
):
    requests = mock_completion(monkeypatch, {"items": lots})
    text = "Пост с несколькими лотами"
    cards = await llm.analyze_text(text, "multiple_clothes")

    assert type(cards) is list
    assert all(type(card) is ClothDescription for card in cards)
    assert [card.model_dump() for card in cards] == lots

    (request,) = requests
    assert str(request.url) == f"{config.LLM_BASE_URL}/chat/completions"
    assert request.headers["Authorization"] == "Bearer test-key"
    payload = json.loads(request.content)
    assert payload["model"] == config.LLM_MODEL
    assert payload["max_completion_tokens"] == 4096
    prompt = local_prompts.multiple_clothes_instruction
    prompt.assert_called_once_with()
    assert payload["messages"] == [
        {"role": "system", "content": prompt.return_value},
        {"role": "user", "content": text},
    ]
    assert payload["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "MultipleClothesDescription",
            "strict": True,
            "schema": MultipleClothesDescription.model_json_schema(),
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "categories",
    [None, [Category(id=0, name="Неизвестно")]],
    ids=["none", "no-valid-ids"],
)
async def test_single_lot_accepts_null_size_in_the_shared_schema(
    monkeypatch, config, local_prompts, categories
):
    lot = LOT | {"size": None}
    requests = mock_completion(monkeypatch, lot)
    card = await llm.analyze_text(
        "Один лот", "cloth_description", categories=categories
    )

    assert type(card) is ClothDescription
    assert card.model_dump() == lot
    (request,) = requests
    payload = json.loads(request.content)
    assert payload["model"] == config.LLM_MODEL
    assert "max_completion_tokens" not in payload
    prompt = local_prompts.cloth_description_instruction
    prompt.assert_called_once_with()
    assert payload["messages"][0]["content"] == prompt.return_value
    assert payload["response_format"]["json_schema"]["schema"] == (
        ClothDescription.model_json_schema()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("multiple", [False, True], ids=["single", "album"])
async def test_text_model_returns_a_category_per_lot_in_one_request(
    monkeypatch, config, local_prompts, multiple
):
    categories = [
        Category(id=27, name="Худи"),
        Category(id=9, name="Зипка"),
        Category(id=0, name="Неизвестно"),
    ]
    lots = [LOT | {"name": "Худи", "category_id": 9}]
    text = "Худи на молнии — 3.000₽ / 100 BYN"
    if multiple:
        lots += [
            LOT | {"name": "Худи", "price": "€60", "category_id": 27},
            LOT
            | {"name": "Модель X", "price": "€50", "size": None, "category_id": None},
        ]
        text += "\nХуди с молнией только на кармане — €60\nМодель X — €50"
    requests = mock_completion(monkeypatch, {"items": lots} if multiple else lots[0])

    if multiple:
        cards = await llm.analyze_text(text, "multiple_clothes", categories=categories)
    else:
        cards = [
            await llm.analyze_text(text, "cloth_description", categories=categories)
        ]

    assert [card.model_dump() for card in cards] == lots
    (request,) = requests
    payload = json.loads(request.content)
    assert payload["model"] == config.LLM_MODEL
    system, source = payload["messages"]
    assert source == {"role": "user", "content": text}
    prompt = (
        local_prompts.multiple_clothes_instruction
        if multiple
        else local_prompts.cloth_description_instruction
    )
    prompt.assert_called_once_with(categories={9: "Зипка", 27: "Худи"})
    assert system == {"role": "system", "content": prompt.return_value}
    response = payload["response_format"]["json_schema"]
    assert response["strict"] is True
    schema = response["schema"]
    if multiple:
        assert response["name"] == "CategorizedMultipleClothesDescription"
        schema = schema["$defs"]["CategorizedClothDescription"]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {*LOT, "category_id"}
    assert schema["properties"]["category_id"]["anyOf"] == [
        {"type": "integer", "enum": [9, 27]},
        {"type": "null"},
    ]


@pytest.mark.parametrize("fields", [{}, {"category_id": "9"}, {"category_id": True}])
def test_category_field_is_required_and_strict(fields):
    with pytest.raises(ValidationError, match="category_id"):
        CategorizedClothDescription.model_validate(LOT | fields)


def test_categorized_album_still_requires_nonblank_price_and_contact():
    with pytest.raises(ValidationError, match="цена и контакт"):
        CategorizedMultipleClothesDescription.model_validate(
            {"items": [LOT | {"category_id": 9, "sailer": " "}]}
        )


@pytest.mark.asyncio
async def test_non_listing_category_is_rejected_without_a_request(monkeypatch, config):
    requests = mock_completion(monkeypatch, LOT)
    with pytest.raises(ValueError, match="other"):
        await llm.analyze_text("Не объявление", "other")
    assert not requests


@pytest.mark.asyncio
async def test_classifier_uses_its_own_model_and_local_prompt(
    monkeypatch, config, local_prompts
):
    requests = mock_completion(monkeypatch, {"text_type": "multiple_clothes"})
    result = await llm.analyze_type("Два варианта с отдельными ценами")

    assert result.text_type == "multiple_clothes"
    (request,) = requests
    assert str(request.url) == f"{config.CATEGORY_BASE_URL}/chat/completions"
    payload = json.loads(request.content)
    assert payload["model"] == config.CATEGORY_MODEL
    assert payload["reasoning_effort"] == "minimal"
    assert payload["messages"][0]["content"] == local_prompts.type_instructions()


@pytest.mark.asyncio
async def test_truncated_completion_is_rejected_even_if_the_json_is_valid(monkeypatch):
    requests = mock_completion(monkeypatch, {"items": [LOT]}, finish_reason="length")
    with pytest.raises(ValueError, match="лимиту токенов"):
        await llm.request_llm(
            "test-model",
            instructions="Instructions",
            user_content="Text",
            response_model=MultipleClothesDescription,
            max_attempts=1,
            max_completion_tokens=100,
            base_url="https://extractor.invalid/v1",
        )
    assert len(requests) == 1
