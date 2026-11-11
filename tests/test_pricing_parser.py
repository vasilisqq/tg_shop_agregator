from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from tg_market.config import Settings
from tg_market.parsing.pricing import channel_discount, price_quote

PUBLISHED = datetime(2026, 11, 8, 10, tzinfo=UTC)
MOSCOW = ZoneInfo("Europe/Moscow")


@pytest.mark.parametrize(("text", "amount", "currency"), [
    ("Теперь 60 €", "6000", "EUR"),
    ("Было 100 €, теперь 80 €", "8000", "EUR"),
    ("Новая цена: 1 500 ₽. Доставка 300 ₽", "150000", "RUB"),
    ("Цена снижена до 2,5к ₽", "250000", "RUB"),
    ("1500р", "150000", "RUB"),
    ("Цена: 65ОО Р", "650000", "RUB"),
    ("Теперь 5.600₽", "560000", "RUB"),
    ("Теперь 1,500 USD", "150000", "USD"),
    ("Теперь 60 евро", "6000", "EUR"),
    ("Сейчас 19,99 EUR", "1999", "EUR"),
    ("Забирайте за 50 GBP", "5000", "GBP"),
])
def test_explicit_reply_price(text, amount, currency):
    result = price_quote(text, reply=True)
    assert result.issues == ()
    assert result.as_price().kind == "fixed"
    assert result.as_price().amount_minor == amount
    assert result.as_price().currency == currency


@pytest.mark.parametrize("text", [
    "Шуба 5.600₽/200BYN", "Теперь 5.600₽ / 200BYN",
    "Было 6.000₽/220BYN, теперь 5.600₽/200BYN. Доставка 500₽/20BYN",
])
def test_explicit_currency_variants_are_one_quote(text):
    quote = price_quote(text, reply=True)
    assert quote.issues == ()
    assert [(amount.currency, amount.amount_minor) for amount in quote.as_price().amounts] == [
        ("RUB", "560000"), ("BYN", "20000"),
    ]
    assert quote.raw in text


@pytest.mark.parametrize("text", [
    "Теперь 60", "60", "Новая цена: 60", "Отдам за 60", "Цена снижена до 60", "Снизил до 60",
])
def test_reply_inherits_currency_only_when_text_has_none(text):
    quote = price_quote(text, reply=True)
    assert quote.currency_inheritable
    assert quote.as_price().kind == "unknown"
    assert quote.as_price("EUR").amount_minor == "6000"
    assert quote.as_price("EUR").currency == "EUR"


@pytest.mark.parametrize("text", ["Теперь $60", "Теперь 60 долларов", "Теперь 60 юаней"])
def test_unrecognized_explicit_currency_is_not_inherited(text):
    quote = price_quote(text, reply=True)
    assert quote.as_price("EUR").kind == "unknown"
    assert "unknown_currency" in quote.issues


@pytest.mark.parametrize("text", [
    "Спасибо!", "Можно за 60 €?", "Куплю за 50 €", "Доставка 500 ₽",
    "Размер 48, грудь 56 см, доставка 500 ₽", "Раньше 100 €",
    "Теперь доставка 500 ₽", "Теперь размер 48",
    "Доставка снижена до 500 ₽",
    "Подписывайтесь на канал! Куртки 60 €",
])
def test_reply_without_price_assertion_is_not_a_price_update(text):
    assert price_quote(text, reply=True) is None


@pytest.mark.parametrize("text", [
    "Цена 60–80 €", "Цена от 60 €", "Скидка 20%", "60 € или 70 USD",
    "Цена снижена до 60–80 €", "Скидка 500 ₽", "Цена снижена на 500 ₽",
    "Теперь на 500 ₽ дешевле",
    "Теперь 500₽/700₽", "Теперь 5.600₽/$200", "Теперь 5.600₽/0.200BYN",
    "Теперь 500₽/200JPY", "Теперь 200JPY/500₽", "Теперь 500₽/700",
])
def test_ambiguous_reply_is_captured_without_guessing_amount(text):
    quote = price_quote(text, reply=True)
    assert quote.issues
    assert quote.as_price("EUR").kind == "unknown"


def test_discount_amount_does_not_compete_with_explicit_final_price():
    quote = price_quote("Теперь 1500 ₽, скидка 500 ₽", reply=True)
    assert quote.issues == ()
    assert quote.as_price().amount_minor == "150000"


@pytest.mark.parametrize(("text", "percent"), [
    ("На всё скидка 20%", "20"),
    ("Все товары со скидкой 10 процентов", "10"),
    ("Скидка на все вещи 12,5%", "12.5"),
    ("На весь ассортимент -15%", "15"),
    ("На все -10%", "10"),
    ("Everything 10% off", "10"),
])
def test_channel_discount_without_end_is_indefinite(text, percent):
    result = channel_discount(text, PUBLISHED, MOSCOW)
    assert result.kind == "percent" and result.percent == percent
    assert result.issues == ()
    assert result.ends_at is None and result.end_kind == "unspecified"
    assert result.starts_at == PUBLISHED


@pytest.mark.parametrize(("ending", "expected"), [
    ("до 10.11.2026", "2026-11-10T21:00:00+00:00"),
    ("по 10.11 включительно", "2026-11-10T21:00:00+00:00"),
    ("до 10 ноября", "2026-11-10T21:00:00+00:00"),
    ("до 2026-11-10 в 23:00", "2026-11-10T20:00:00+00:00"),
    ("до 10 ноября, 18:00", "2026-11-10T15:00:00+00:00"),
    ("до завтра до 18:00", "2026-11-09T15:00:00+00:00"),
    ("до завтра 18:00", "2026-11-09T15:00:00+00:00"),
    ("до 18:00", "2026-11-08T15:00:00+00:00"),
    ("до 24:00", "2026-11-08T21:00:00+00:00"),
    ("до полуночи", "2026-11-08T21:00:00+00:00"),
    ("акция заканчивается 10 ноября", "2026-11-10T21:00:00+00:00"),
    ("только сегодня", "2026-11-08T21:00:00+00:00"),
    ("весь день", "2026-11-08T21:00:00+00:00"),
    ("всю неделю", "2026-11-08T21:00:00+00:00"),
    ("весь месяц", "2026-11-30T21:00:00+00:00"),
    ("только в воскресенье", "2026-11-08T21:00:00+00:00"),
    ("до конца дня", "2026-11-08T21:00:00+00:00"),
    ("до конца недели", "2026-11-08T21:00:00+00:00"),
    ("до конца месяца", "2026-11-30T21:00:00+00:00"),
    ("до пятницы", "2026-11-13T21:00:00+00:00"),
    ("на 24 часа", "2026-11-09T10:00:00+00:00"),
    ("на 2 дня", "2026-11-10T10:00:00+00:00"),
    ("до 18:00 UTC", "2026-11-08T18:00:00+00:00"),
    ("до 18:00 UTC+2", "2026-11-08T16:00:00+00:00"),
    ("до 18:00 UTC+02:30", "2026-11-08T15:30:00+00:00"),
])
def test_explicit_and_relative_discount_deadlines(ending, expected):
    result = channel_discount(f"На всё скидка 20% {ending}", PUBLISHED, MOSCOW)
    assert result.issues == ()
    assert result.end_kind == "resolved"
    assert result.ends_at == datetime.fromisoformat(expected)


def test_discount_window_and_new_year_rollover():
    result = channel_discount("Все товары -10% с 10.11 по 15.11", PUBLISHED, MOSCOW)
    assert result.starts_at == datetime(2026, 11, 9, 21, tzinfo=UTC)
    assert result.ends_at == datetime(2026, 11, 15, 21, tzinfo=UTC)
    new_year = channel_discount(
        "На всё скидка 20% до 02.01", datetime(2026, 12, 31, tzinfo=UTC), MOSCOW,
    )
    assert new_year.ends_at == datetime(2027, 1, 2, 21, tzinfo=UTC)


@pytest.mark.parametrize(("text", "starts_at", "ends_at"), [
    (
        "Только в пятницу на всё скидка 20%",
        "2026-11-12T21:00:00+00:00", "2026-11-13T21:00:00+00:00",
    ),
    (
        "Завтра на всё скидка 20% до 10 ноября",
        "2026-11-08T21:00:00+00:00", "2026-11-10T21:00:00+00:00",
    ),
    (
        "Завтра на всё скидка 20% до 18:00",
        "2026-11-08T21:00:00+00:00", "2026-11-09T15:00:00+00:00",
    ),
    (
        "Только в пятницу на всё скидка 20% с 12:00 до 18:00",
        "2026-11-13T09:00:00+00:00", "2026-11-13T15:00:00+00:00",
    ),
])
def test_day_announcement_has_a_start_and_an_end(text, starts_at, ends_at):
    result = channel_discount(text, PUBLISHED, MOSCOW)
    assert result.issues == ()
    assert result.starts_at == datetime.fromisoformat(starts_at)
    assert result.ends_at == datetime.fromisoformat(ends_at)


@pytest.mark.parametrize("ending", [
    "до праздников", "до 31.02", "до 25:99", "на выходных", "10 и 11 ноября", "на три дня",
    "сегодня до праздников", "только в следующем месяце",
])
def test_unparsed_deadline_does_not_turn_into_indefinite_discount(ending):
    result = channel_discount(f"На всё скидка 20% {ending}", PUBLISHED, MOSCOW)
    assert result.end_kind == "unresolved" and result.issues


@pytest.mark.parametrize("text", [
    "На все куртки скидка 10%", "На всё цены выросли на 20%",
    "Реклама: на все товары скидка 20%", "Доставка всех товаров 500 ₽",
])
def test_other_announcements_do_not_discount_the_channel(text):
    assert channel_discount(text, PUBLISHED, MOSCOW) is None


@pytest.mark.parametrize("text", [
    "На всё скидка до 20%", "На всё скидка 20% при покупке двух вещей",
    "Все товары со скидкой 10% по промокоду", "На всё скидка 10–20%",
    "На всё скидка 10% и дополнительно 5%", "На всё скидка 20%, кроме новых товаров",
])
def test_conditional_and_multiple_discounts_are_captured_for_review(text):
    result = channel_discount(text, PUBLISHED, MOSCOW)
    assert result is not None and result.issues


def test_fixed_discount_and_explicit_cancellation():
    result = channel_discount("На все товары скидка 500 ₽", PUBLISHED, MOSCOW)
    assert result.kind == "amount" and result.amount_minor == "50000" and result.currency == "RUB"
    assert channel_discount("Скидки отменены", PUBLISHED, MOSCOW).kind == "cancelled"
    assert channel_discount("Акция завершена", PUBLISHED, MOSCOW).kind == "cancelled"


def test_pricing_timezone_is_validated():
    assert Settings(_env_file=None, pricing_timezone="Europe/Berlin").pricing_timezone == (
        "Europe/Berlin"
    )
    with pytest.raises(ValidationError, match="TG_PRICING_TIMEZONE"):
        Settings(_env_file=None, pricing_timezone="unknown-zone")
