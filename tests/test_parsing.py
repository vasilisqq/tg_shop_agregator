import pytest
from telethon import types

from tg_market.parsing.text import _entity_text, availability_signal, parse_text


@pytest.mark.parametrize(
    ("text", "amount", "currency"),
    [
        ("Цена 2 500 ₽", "250000", "RUB"),
        ("12,50 €", "1250", "EUR"),
        ("2,5к руб.", "250000", "RUB"),
        ("USD 75", "7500", "USD"),
        ("1\u202f200 BYN", "120000", "BYN"),
        ("65ОО Р", "650000", "RUB"),
        ("65Oo р.", "650000", "RUB"),
        ("6500p", "650000", "RUB"),
        ("5.600₽", "560000", "RUB"),
        ("1,500 ₽", "150000", "RUB"),
        ("1.234.567 ₽", "123456700", "RUB"),
        ("1,234,567.89 USD", "123456789", "USD"),
        ("1.234.567,89 EUR", "123456789", "EUR"),
        ("12 евро", "1200", "EUR"),
        ("$100", None, None),
        ("1,5000 ₽", None, "RUB"),
        ("0.500 ₽", None, "RUB"),
        ("1.50.000 ₽", None, "RUB"),
        ("1.234.56 EUR", None, "EUR"),
        ("1,500к ₽", None, "RUB"),
    ],
)
def test_money_candidates(text, amount, currency):
    candidates = parse_text(text)["price_candidates"]
    assert len(candidates) == 1
    assert candidates[0]["amount_minor"] == amount
    assert candidates[0]["currency"] == currency


@pytest.mark.parametrize("text", ["ООО руб.", "LOO EUR", "SKU65OO Р", "65ОО"])
def test_lookalike_letters_are_only_normalized_inside_explicit_money(text):
    assert parse_text(text)["price_candidates"] == []


def test_multiple_prices_and_contacts_are_not_silently_selected():
    parsed = parse_text("Было 80 €, теперь 60 €. Контакт @seller, канал @market_test")
    assert len(parsed["price_candidates"]) == 2
    assert set(parsed["review_reasons"]) == {
        "multiple_price_candidates", "multiple_contact_candidates"
    }
    assert parse_text("Размер 48, рост 180")["price_candidates"] == []
    assert parse_text("Цена в ЛС")["price_on_request"]


def test_utf16_entities_and_hidden_contact_links():
    text = "👕 @Seller, написать продавцу"
    mention = types.MessageEntityMention(offset=3, length=7)
    assert _entity_text(text, mention) == "@Seller"
    parsed = parse_text(text, [
        mention,
        types.MessageEntityTextUrl(offset=12, length=17, url="https://t.me/seller"),
        types.MessageEntityMentionName(offset=12, length=17, user_id=9007199254740993),
    ])
    assert parsed["contact_candidates"] == ["@seller"]
    assert parsed["mentioned_user_ids"] == ["9007199254740993"]
    assert "multiple_contact_candidates" in parsed["review_reasons"]


def test_broken_links_do_not_break_message_processing():
    result = parse_text("Ссылка http://[broken, продавец @seller")
    assert result["contact_candidates"] == ["@seller"]
    assert _entity_text("👕", types.MessageEntityMention(offset=1, length=1)) == ""


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Худи, размер M", "unspecified"),
        ("Продано", "sold"),
        ("Не продано", "available"),
        ("NOT SOLD", "available"),
        ("Бронь", "reserved"),
        ("Бронь снята", "available"),
        ("Продано?", "ambiguous"),
        ("Если продано, напишите", "ambiguous"),
        ("Продано 2, осталось 3", "ambiguous"),
        ("Частично продано", "ambiguous"),
        ("В наличии, но продано", "ambiguous"),
        ("Не в наличии", "ambiguous"),
        ("Не в резерве", "ambiguous"),
    ],
)
def test_availability_handles_negation_and_uncertainty(text, expected):
    assert availability_signal(text) == expected
