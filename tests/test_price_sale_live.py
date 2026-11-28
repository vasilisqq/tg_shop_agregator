import asyncio
import os

import pytest

from worker import llm
from worker.schemas.analysis import Price, Sale

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv("RUN_LIVE_LLM_TESTS") != "1",
        reason="Set RUN_LIVE_LLM_TESTS=1 to make paid API requests",
    ),
]


@pytest.fixture(autouse=True)
def limit_paid_requests(monkeypatch):
    request = llm.request_llm

    async def single_attempt(*args, **kwargs):
        kwargs.update(max_attempts=1, timeout=25)
        kwargs.setdefault("max_completion_tokens", 1536)
        async with asyncio.timeout(25):
            return await request(*args, **kwargs)

    monkeypatch.setattr(llm, "request_llm", single_attempt)


@pytest.mark.parametrize(
    ("text", "category", "expected"),
    [
        pytest.param(
            "Было 5.500₽, снизил на 1.000₽. Новая цена: 4.500₽ / 150 BYN. Доставка 500₽.",
            "price",
            {"value": "4.500₽ / 150 BYN", "kind": "absolute"},
            id="final-price-not-delta",
        ),
        pytest.param(
            "-1500", "price", {"value": "-1500", "kind": "delta"}, id="bare-delta"
        ),
        pytest.param(
            "На это худи до воскресенья скину 500 ₽.",
            "price",
            {"value": "-500 ₽", "kind": "delta"},
            id="discount-for-one-item",
        ),
        pytest.param(
            "На весь ассортимент скидка 20%. Начало 01.12.2026 в 09:30. "
            "Последний день акции — 07.12.2026.",
            "sale",
            {
                "value": "-20%",
                "is_all": True,
                "date_start": "2026-12-01T09:30:00",
                "date_end": "2026-12-07",
            },
            id="whole-assortment-both-dates",
        ),
        pytest.param(
            "−1 000 ₽ на все куртки до 07.12.2026 в 18:30 (UTC+03:00).",
            "sale",
            {
                "value": "−1 000 ₽",
                "is_all": False,
                "date_start": None,
                "date_end": "2026-12-07T18:30:00+03:00",
            },
            id="currency-discount-on-category-end-only",
        ),
        pytest.param(
            "Акция: до 10 декабря включительно скидка 15%. Стартуем завтра.",
            "sale",
            {"value": "-15%", "is_all": None, "date_start": None, "date_end": None},
            id="unknown-scope-partial-and-relative-dates",
        ),
    ],
)
async def test_classify_and_extract_price_or_sale(text, category, expected):
    classification = await llm.analyze_type(text)
    assert classification.text_type == category
    result = await llm.analyze_text(text, classification.text_type)
    assert type(result) is (Price if category == "price" else Sale)
    assert result.model_dump(mode="json") == expected


async def test_do_not_invent_a_missing_amount_for_a_price_update():
    result = await llm.analyze_text("Новую цену назову завтра.", "price")
    assert result.model_dump() == {"value": None, "kind": None}


async def test_do_not_turn_a_discount_limit_into_a_fixed_amount():
    result = await llm.analyze_text(
        "С 01.12.2026 распродажа на всё, скидки до 30%.", "sale"
    )
    assert result.model_dump(mode="json") == {
        "value": None,
        "is_all": True,
        "date_start": "2026-12-01",
        "date_end": None,
    }


@pytest.mark.parametrize(
    ("text", "category"),
    [
        pytest.param("Сейл на всё до воскресенья!", "other", id="no-amount"),
        pytest.param(
            "Акция на весь ассортимент с 01.12.2026!",
            "other",
            id="date-is-not-a-discount",
        ),
        pytest.param(
            "Худи Model A, размер M, состояние 9/10. 4.500₽. Скидка 10% за буст.",
            "cloth_description",
            id="single-lot-with-conditional-discount",
        ),
        pytest.param(
            "Sale post\n1. Худи, M — 4.500₽\n2. Джинсы, L — 3.900₽",
            "multiple_clothes",
            id="multiple-lots-with-sale-heading",
        ),
    ],
)
async def test_classification_does_not_confuse_other_posts_with_sales(text, category):
    assert (await llm.analyze_type(text)).text_type == category
