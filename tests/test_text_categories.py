import pytest

from worker.database.models import Category
from worker.schemas.analysis import ClothDescription
from worker.services.text_categories import categories_from_text


def card(name, *, price="1 000 ₽", brand=None, size=None, description=None):
    return ClothDescription(
        name=name,
        brand=brand,
        price=price,
        size=size,
        description=description,
        measures=None,
        sailer="@demo_contact",
    )


@pytest.fixture
def leaves():
    return [
        Category(id=id_, name=name)
        for id_, name in enumerate(("Куртка", "Худи", "Зипка", "Рубашка", "Жилет"), 1)
    ]


@pytest.mark.parametrize(
    ("text", "name", "brand", "kind"),
    [
        ("**КУРТКА** — 1 000 ₽", "Куртка", None, 1),
        ("Продам куртку Demo", "Куртка Demo", "Demo", 1),
        ("Продам куртку Demo", None, "Demo", 1),
        ("Demo модель X\nТип товара: куртка", "Demo модель X", "Demo", 1),
        ("Модель X\nЦена 1 000 ₽\n**Тип одежды**: куртка", "Модель X", None, 1),
        ("Модель X\nТип: худи\nРазмер L\nВид: рубашка", "Модель X", None, None),
        ("Куртка — 1 000 ₽\nТип: рубашка", "Куртка", None, None),
        ("Модель X — hoodie", "Модель X", None, 2),
        ("худи на молнии", "Zip hoodie", None, 3),
        ("Продам жилет", "Жилет", None, 5),
        ("Кофта — 1 000 ₽", "Кофта", None, None),
        ("Модель X, в идеале", "Рубашка", None, None),
        ("Лот X, не куртка", "Куртка", None, None),
        ("Фотография с рубашкой", "Рубашка", None, None),
        ("Куртка / рубашка", "Куртка", None, None),
        ("Модель X от Hoodie", "Модель X Hoodie", "Hoodie", None),
        ("~~Куртка~~ модель X, пишите @hoodie", "Куртка", None, None),
        ("Предыдущие куртки проданы\nмодель X", "Куртка Demo", None, None),
        ("Курткамер — 1 000 ₽", "Куртка", None, None),
    ],
)
def test_single_lot_requires_explicit_text(text, name, brand, kind, leaves):
    found = categories_from_text(
        text, [(1, card(name, brand=brand))], leaves, multiple=False
    )
    assert found == ({1: kind} if kind else {})


def test_text_evidence_stays_with_its_lot_leaving_unclear_lots_unknown(leaves):
    text = (
        "Рубашки в каталоге по ссылке\n"
        "1. Куртка Demo — 1 000 ₽\n"
        "2. Модель X — €80\n"
        "3. Модель Z\nВид: худи\n"
        "4. Куртка / рубашка — €65\n"
        "Каталог: https://example.invalid/куртка"
    )
    lots = [
        (1, card("Куртка Demo", brand="Demo")),
        (2, card("Модель X", price="€80", description="В комплекте с курткой")),
        (3, card("Модель Z")),
        (4, card("Рубашка", price="€65")),
    ]
    assert categories_from_text(text, lots, leaves, multiple=True) == {1: 1, 3: 2}


def test_album_can_resolve_two_named_variants_but_does_not_guess_shared_heading(leaves):
    lots = [
        (1, card("Худи", price="€30", size=["L"])),
        (2, card("Худи", price="€20", size=["S"])),
    ]
    assert categories_from_text("Худи — S / L", lots, leaves, multiple=True) == {}
    assert categories_from_text(
        "Худи S — €20\nХуди L — €30", lots, leaves, multiple=True
    ) == {1: 2, 2: 2}


def test_album_does_not_borrow_a_title_with_the_price_of_a_different_lot(leaves):
    lots = [(1, card(None, price="€90")), (2, card("Куртка", price="90 ₽"))]
    text = "1. Куртка — €90\n2. Модель Y — 90 ₽"
    assert categories_from_text(text, lots, leaves, multiple=True) == {1: 1}


@pytest.mark.parametrize("long_price", ["4\u202f500 ₽", "4.500 ₽"])
def test_album_does_not_match_the_end_of_another_lots_price(leaves, long_price):
    lots = [(1, card(None, price=long_price)), (2, card("Куртка", price="500 ₽"))]
    text = f"1. Куртка — {long_price}\n2. Модель Y — 500 ₽"
    assert categories_from_text(text, lots, leaves, multiple=True) == {1: 1}


def test_duplicate_saved_labels_are_ambiguous_and_empty_taxonomy_never_guesses(leaves):
    lots = [(1, card("Куртка"))]
    assert categories_from_text("Куртка", lots, [], multiple=False) == {}
    assert (
        categories_from_text(
            "Куртка", lots, [*leaves, Category(id=19, name="Куртка")], multiple=False
        )
        == {}
    )
