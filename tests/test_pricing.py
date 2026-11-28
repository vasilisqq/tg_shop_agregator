from datetime import UTC, date, datetime
from unittest.mock import AsyncMock

import pytest

from worker.database.models import Channel, Post
from worker.schemas.analysis import Price, Sale
from worker.services import pricing

CHANNEL = Channel(id=-1000000000042, username="shop", timezone="Europe/Moscow")


@pytest.mark.parametrize(
    ("text", "value", "kind", "accepted"),
    [
        ("3000", "3000", "absolute", True),
        ("4.500₽ / 150 BYN.", "4.500₽ / 150 BYN", "absolute", True),
        ("Новая цена: 3\u202f500 ₽", "3\u202f500 ₽", "absolute", True),
        ("-1500", "-1500", "delta", True),
        ("Скину 500 ₽", "-500 ₽", "delta", True),
        ("3000", "-3000", "delta", False),
        ("+1500", "-1500", "delta", False),
        ("-1500", "1500", "absolute", False),
        ("4 500 ₽", "4", "absolute", False),
        ("4 500 ₽", "500 ₽", "absolute", False),
        ("4,500 ₽", "500 ₽", "absolute", False),
        ("€90", "90", "absolute", False),
        ("4 500 ₽", "4 500", "absolute", False),
        ("4.500₽ / 150 BYN.", "4.500₽", "absolute", False),
        ("4.500₽ / 150 BYN.", "150 BYN", "absolute", False),
        ("~~5000 ₽~~ 4000 ₽", "5000 ₽", "absolute", False),
        ("скидка 10 %", "10", "absolute", False),
        ("Цена завтра", "3000 ₽", "absolute", False),
        ("https://t.me/shop/3000", "3000", "absolute", False),
    ],
)
def test_only_source_supported_amounts_are_recorded(text, value, kind, accepted):
    event = pricing.make_event(Price(value=value, kind=kind), text, CHANNEL, 4000)
    if accepted:
        assert event is not None and (event.kind, event.value) == (kind, value)
    else:
        assert event is None


def test_stores_the_source_spacing_and_currency_spelling():
    result = Price(value="3 500 rub", kind="absolute")
    event = pricing.make_event(result, "3\u202f500 RUB", CHANNEL, 50)
    assert event is not None and event.value == "3\u202f500 RUB"


@pytest.mark.parametrize(
    ("text", "replies", "external", "target", "wide"),
    [
        ("", (), False, None, True),
        ("(https://t.me/s/shop/10)", (), False, 10, False),
        ("t.me/shop/10", (), False, 10, False),
        ("https://t.me/shop/10?single", (), False, 10, False),
        ("https://t.me/shop/10?comment=8", (), False, None, False),
        ("[лот](https://t.me/c/42/10)", (10,), False, 10, False),
        ("", (5, 10), False, None, False),
        ("https://t.me/shop/10", (8,), False, None, False),
        ("https://t.me/shop/99", (), False, None, False),
        ("https://t.me/other/10", (), False, None, False),
        ("", (), True, None, False),
    ],
)
def test_only_unambiguous_own_channel_references_can_be_bound(
    text, replies, external, target, wide
):
    sale = Sale(value="-20%", is_all=True, date_start=None, date_end=None)
    event = pricing.make_event(
        sale,
        f"Скидка 20 % {text}",
        CHANNEL,
        50,
        reply_ids=replies,
        external_reply=external,
    )
    assert event is not None
    assert (event.target_message_id, event.channel_wide) == (target, wide)


def test_sale_upper_limit_is_not_recorded_as_a_fixed_discount():
    result = Sale(value="-20%", is_all=True, date_start=None, date_end=None)
    assert pricing.make_event(result, "Скидки до 20%", CHANNEL, 50) is None


@pytest.mark.asyncio
async def test_sale_uses_publication_day_in_the_channel_timezone(monkeypatch):
    result = Sale(
        value="-20%",
        is_all=True,
        date_start=date(2026, 12, 2),
        date_end=date(2026, 12, 3),
    )
    extract = AsyncMock(return_value=result)
    monkeypatch.setattr(pricing, "analyze_text", extract)
    text = "Завтра на всё скидка 20 % до 3 декабря включительно"
    stored = await pricing.analyze_pricing(
        text, "sale", CHANNEL, 20, datetime(2026, 11, 30, 22, tzinfo=UTC)
    )

    extract.assert_awaited_once_with(text, "sale", published_on=date(2026, 12, 1))
    assert stored.event is not None
    assert (
        stored.event.date_start == "2026-12-02"
        and stored.event.date_end == "2026-12-03"
    )
    assert stored.event.starts_at == datetime(2026, 12, 1, 21, tzinfo=UTC)
    assert stored.event.ends_at == datetime(2026, 12, 3, 20, 59, 59, 999999, tzinfo=UTC)


def test_no_guessing_a_target_by_position_or_price_number():
    small = Post(name="Худи", brand="Nike", size=["S"], active=False)
    large = Post(name="Худи", brand="Nike", size=["L"])
    jeans = Post(name="Джинсы", brand="Test", size=["42"])
    lots = [large, jeans, small]

    assert pricing.select_target(lots, "multiple_clothes", "3000") is None
    assert pricing.select_target(lots, "multiple_clothes", "Худи Nike 3000") is None
    assert (
        pricing.select_target(lots, "multiple_clothes", "Худи Nike размер S: 3000")
        is small
    )
    assert (
        pricing.select_target(lots, "multiple_clothes", "Худи Nike размер XL: 3000")
        is None
    )
    assert (
        pricing.select_target(lots, "multiple_clothes", "Худи Nike размер S / L: 3000")
        is None
    )
    assert pricing.select_target(lots, "multiple_clothes", "Джинсы: 1500") is jeans
    assert pricing.select_target([jeans], "multiple_clothes", "1500") is None
    assert pricing.select_target([jeans], "cloth_description", "1500") is jeans
