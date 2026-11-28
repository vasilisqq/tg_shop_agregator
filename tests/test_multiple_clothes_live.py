import asyncio
import json
import os
from pathlib import Path

import pytest

from worker import llm
from worker.schemas.analysis import ClothDescription

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv("RUN_LIVE_LLM_TESTS") != "1",
        reason="Set RUN_LIVE_LLM_TESTS=1 to make paid API requests",
    ),
]

# Checked by hand against data.json. Contact indices refer to anonymize()'s list.
EXPECTED_LOTS = (
    (
        ("8.000 rub", None, None, 0),
        ("7.800 rub", None, None, 0),
    ),
    (
        ("1.500₽", ["40"], None, 0),
        ("2.900₽", ["L"], None, 0),
        ("2.500₽", ["M"], None, 0),
        ("1.600₽", ["M"], None, 0),
        ("900₽", ["M"], None, 0),
        ("900₽", ["M"], None, 0),
    ),
    (
        ("820BYN/23.450₽", ["41"], "27cm", 0),
        ("735BYN/21.000₽", ["43"], "28-28.5cm", 0),
    ),
    (
        ("19.000₽", ["EU 40"], "265cm", 0),
        ("14.000₽", ["EU 40"], "265cm", 1),
        ("20.000₽", ["EU 41"], "275cm", 2),
        ("15.000₽", ["EU 40"], "265cm", 3),
        ("14.000₽", ["EU 40"], "265cm", 4),
        ("17.000₽", ["EU 40"], "265cm", 5),
        ("14.000₽", ["EU 41"], "275cm", 6),
        ("15.000₽", ["EU 40"], "265cm", 7),
        ("15.000₽", ["EU 40"], "265cm", 8),
    ),
)


@pytest.fixture(scope="module")
def scoring():
    return pytest.importorskip("experiments.cloth_description.core_scoring")


@pytest.fixture(scope="module")
def anonymized_posts(scoring):
    data = Path(__file__).resolve().parents[1] / "data.json"
    if not data.is_file():
        pytest.skip("Local data.json is required")
    posts = json.loads(data.read_text(encoding="utf-8"))["multiple_clothes"]
    assert len(posts) == len(EXPECTED_LOTS), "Update the annotations for this data.json"
    return [scoring.anonymize(text) for text in posts]


@pytest.fixture(autouse=True)
def limit_paid_requests(monkeypatch):
    request = llm.request_llm

    async def single_attempt(*args, **kwargs):
        kwargs.update(max_attempts=1, timeout=25)
        kwargs.setdefault("max_completion_tokens", 1536)
        async with asyncio.timeout(25):
            return await request(*args, **kwargs)

    monkeypatch.setattr(llm, "request_llm", single_attempt)


@pytest.mark.parametrize("source", range(1, len(EXPECTED_LOTS) + 1))
async def test_real_multi_lot_post(source, anonymized_posts, scoring):
    text, contacts = anonymized_posts[source - 1]
    classification = await llm.analyze_type(text)
    assert classification.text_type == "multiple_clothes"
    cards = await llm.analyze_text(text, classification.text_type)

    labels = EXPECTED_LOTS[source - 1]
    assert isinstance(cards, list)
    assert all(type(card) is ClothDescription for card in cards)
    assert [(card.price, card.size, card.measures, card.sailer) for card in cards] == [
        (price, size, measures, contacts[contact])
        for price, size, measures, contact in labels
    ]
    for card in cards:
        if source == 4:
            assert card.name is None and card.brand is None and card.description is None
            continue
        assert card.name and card.name.strip()
        title_check = scoring.Label(
            source=source,
            price=card.price,
            size=card.size or [],
            measures=card.measures,
            name_forbidden=("полный комплект", "страз", "покрытие", "good condition"),
        )
        assert not scoring.name_leaks(card.name, title_check)
        if source == 1:
            description = (card.description or "").casefold()
            assert all(part in description for part in ("рутени", " или ", "серебр"))


@pytest.mark.parametrize(
    "text",
    [
        "Худи Model A, в наличии размеры S/M/L. 3.000₽. Купить: @demo_contact_1",
        "Кроссовки Model B, tag 43. 735BYN/21.000₽. Купить: @demo_contact_1",
        "Костюм: зипка и штаны. Продаю только комплектом за 6000₽. Купить: @demo_contact_1",
    ],
    ids=["sizes", "currencies", "bundle"],
)
async def test_one_lot_stays_a_single_listing(text):
    assert (await llm.analyze_type(text)).text_type == "cloth_description"


async def test_size_edges_and_lot_without_price():
    text = """1. Ботинки tag 38*; 3.000₽
2. Кеды tag 38*39; 3.200₽
3. Лоферы tag 38*9; 3.400₽
4. Кроссовки tag 38-9*; 3.600₽
5. Сапоги tag 40; цену уточняйте
6. продано

Общий контакт для покупки: @demo_contact_1"""
    cards = await llm.analyze_text(text, "multiple_clothes")
    assert [(card.price, card.size, card.measures, card.sailer) for card in cards] == [
        ("3.000₽", ["38"], None, "@demo_contact_1"),
        ("3.200₽", ["38-39"], None, "@demo_contact_1"),
        ("3.400₽", None, None, "@demo_contact_1"),
        ("3.600₽", None, None, "@demo_contact_1"),
    ]
