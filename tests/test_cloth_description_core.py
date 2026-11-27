from pathlib import Path

import pytest

from experiments.cloth_description.core_benchmark import Budget, Rates, Usage
from experiments.cloth_description.core_scoring import (
    SCREEN,
    Case,
    anonymize,
    differences,
    exact_differences,
    load_cases,
    load_labels,
    measure_key,
    name_leaks,
    price_key,
)
from worker.schemas.analysis import ClothDescription

LABELS = load_labels()


def test_all_posts_are_labeled_including_unusual_sizes():
    assert len(LABELS) == 67
    assert len(SCREEN) == 12
    assert [label.source for label in LABELS] == list(range(1, 68))
    assert LABELS[18].size == ["L", "M"]
    assert LABELS[42].size == ["S-M", "M-L"]
    assert LABELS[43].size == []
    assert LABELS[48].size == []
    assert LABELS[62].size == ["38-39"]


def test_local_corpus_matches_labels():
    data = Path(__file__).resolve().parents[1] / "data.json"
    if not data.is_file():
        pytest.skip("data.json is private to the local workspace")
    cases = load_cases(data)
    assert [case.label for case in cases] == LABELS


def test_redaction_preserves_contact_style_and_relationship_to_post():
    source = "4.000₽ @original_user\n[Boost](https://t.me/boost/original_catalog)\n__купить ____t.me/original_user__"
    text, contacts = anonymize(source)
    assert "original" not in text
    assert contacts == [
        "@demo_contact_1",
        "https://t.me/boost/demo_contact_2",
        "t.me/demo_contact_3",
    ]
    assert text.endswith("____t.me/demo_contact_3__")


def test_price_requires_all_amounts_and_currencies_but_not_typography():
    price = price_key("6.000 RUB / 220 BYN")
    assert price == price_key("220 BYN / 6 000₽")
    assert price != price_key("6000₽")
    assert price != price_key("6.00₽ / 220 BYN")
    assert price != price_key("6000 / 220 BYN")
    assert price != price_key("6000₽ + доставка / 220 BYN")


def test_measurements_match_number_label_and_units():
    assert measure_key("46 пояс, 100 длина, 24.5 выход") == measure_key(
        "Талия: 46; выход 24,5\nдлина 100"
    )
    assert measure_key("26.5-27cm") == measure_key("26,5 – 27 см")
    assert measure_key("36*32cm") == measure_key("36 × 32 см")
    assert measure_key("36*32cm") != measure_key("36-32cm")
    assert measure_key("п/о 42, длина 107") != measure_key("п/о 42 см, длина 107")
    assert measure_key("п/о 42, длина 107") != measure_key("п/о 107, длина 42")


def test_exact_score_requires_the_annotated_strings_and_size_list():
    label = LABELS[20]
    assert not exact_differences(
        label,
        {"price": "6000 RUB / 220 BYN", "size": ["M"], "measures": label.measures},
    )
    assert exact_differences(
        label,
        {
            "price": "220 BYN / 6 000₽",
            "size": ["M", "L"],
            "measures": "Талия: 46; выход 24,5\nдлина 100",
        },
    ) == ("price", "size", "measures")


def test_exact_score_keeps_absence_and_size_order():
    label = LABELS[18]
    assert not exact_differences(
        label, {"price": label.price, "size": ["L", "M"], "measures": None}
    )
    assert exact_differences(
        label, {"price": label.price, "size": ["M", "L"], "measures": ""}
    ) == ("size", "measures")


def test_reasonable_title_variants_are_not_errors_but_prose_and_metadata_are():
    joke = LABELS[5]
    assert not name_leaks("Кофта на пуговицах", joke)
    assert not name_leaks("isabel marant cropped sweat", LABELS[0])
    assert not name_leaks("Green Day зип", LABELS[10])
    assert name_leaks("Кофта для прослушивания андер скримо", joke)
    assert name_leaks("Асимметричная слим-фит кроп кофта на пуговицах", joke)
    assert name_leaks("Кофта, длина 58 и 3.450₽", joke)


def test_extracting_a_measurement_as_a_size_is_not_passed():
    case = Case(LABELS[17], "п/о 42\nдлина 107\nвыход 23.5", "@demo_contact_1")
    result = ClothDescription(
        brand="Timezone",
        name="Timezone джинсы карго с молниями",
        description=None,
        price="4400₽",
        size=["42"],
        measures="длина 107, выход 23.5",
        sailer=case.sailer,
    )
    assert differences(case, result) == ("size", "measures")


def test_billing_counts_cached_input_once_and_reasoning_as_output():
    usage = Usage.from_response(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 400,
            "prompt_tokens_details": {"cached_tokens": 500},
            "completion_tokens_details": {"reasoning_tokens": 250},
        }
    )
    assert usage is not None
    assert usage.rubles(Rates(20, 40, 4)) == pytest.approx(0.028)
    assert Usage.from_response({"prompt_tokens": 100}) is None


def test_budget_accounts_for_in_flight_requests_and_unknown_cost():
    budget = Budget(1.0)
    assert budget.reserve(0.7)
    assert not budget.reserve(0.4)
    budget.settle(0.7, 0.05, 0)
    assert budget.reserve(0.7)
    budget.settle(0.7, None, 0.7)
    assert not budget.reserve(0.3)
