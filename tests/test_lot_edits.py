from uuid import uuid4

from worker.database.models import Post
from worker.schemas.analysis import ClothDescription
from worker.services.lot_edits import apply_lot_edit, preview_lot_additions


def card(name, price, *, brand=None, size=None, measures=None, description=None):
    return ClothDescription(
        name=name,
        price=price,
        brand=brand,
        size=size,
        measures=measures,
        description=description,
        sailer="@demo_contact",
    )


def stored(position: int, extracted: ClothDescription) -> Post:
    values = extracted.model_dump(exclude={"sailer"})
    return Post(
        id=uuid4(), position=position, active=True, seller=extracted.sailer, **values
    )


def test_only_fields_in_the_edited_lot_section_change():
    jacket = card(
        "Куртка",
        "3 000 ₽",
        size=["38"],
        measures="Плечи 42 см",
        description="Как новая",
    )
    shoes = card("Ботинки", "€90", size=["39"])
    first, second = stored(1, jacket), stored(2, shoes)
    ids = first.id, second.id
    before = "Куртка — 3 000 ₽\nРазмер 38\nПлечи 42 см\nКак новая\n\nБотинки — €90\nРазмер 39\n@demo_contact"
    after = "Куртка — 2 500 ₽\nРазмер 38*39\nПлечи 41 см\nЕсть потёртости\n\nБотинки — €90\nРазмер 39\n@demo_contact"
    altered = jacket.model_copy(
        update={
            "price": "2 500 ₽",
            "size": ["38-39"],
            "measures": "Плечи 41 см",
            "description": "Есть потёртости",
            "sailer": "@invented",
        }
    )
    unrelated = shoes.model_copy(update={"price": "2 500 ₽", "size": ["38-39"]})

    assert (
        apply_lot_edit(
            [first, second],
            [unrelated, altered],
            before,
            after,
            multiple=True,
            sold=False,
        )
        == []
    )

    assert (first.id, second.id) == ids
    assert (
        first.price,
        first.size,
        first.measures,
        first.description,
        first.seller,
    ) == (
        "2 500 ₽",
        ["38-39"],
        "Плечи 41 см",
        "Есть потёртости",
        "@demo_contact",
    )
    assert (second.price, second.size, second.active) == ("€90", ["39"], True)
    assert (first.position, second.position) == (1, 2)


def test_explicit_variants_of_the_same_name_are_matched_by_size():
    small = card("Худи", "€20", brand="Nike", size=["S"])
    large = card("Худи", "€30", brand="Nike", size=["L"])
    first, second = stored(1, small), stored(2, large)
    before = "Худи Nike S — €20\nХуди Nike L — €30"
    after = "Худи Nike S — €15\nХуди Nike L — €30"

    new_small = small.model_copy(update={"price": "€15"})
    assert (
        apply_lot_edit(
            [first, second],
            [large, new_small],
            before,
            after,
            multiple=True,
            sold=False,
        )
        == []
    )
    assert (first.price, second.price) == ("€15", "€30")


def test_inline_sale_marker_disables_the_named_lot_even_when_omitted_by_extractor():
    first_card, second_card = card("Куртка", "3000"), card("Обувь", "€90")
    first, second = stored(1, first_card), stored(2, second_card)
    before = "Куртка — 3000\nОбувь — €90"
    marked = "Куртка — ПРОДАНА ❌\nОбувь — €90"

    assert not apply_lot_edit(
        [first, second], [second_card], before, marked, multiple=True, sold=False
    )
    assert first.active is False and second.active is True
    assert (first.price, second.price) == ("3000", "€90")


def test_omission_negation_and_unattached_status_do_not_disable_a_lot():
    first, second = stored(1, card("Куртка", "3000")), stored(2, card("Обувь", "€90"))
    before = "Куртка — 3000\nОбувь — €90"
    after = "Куртка — 3000, не продана\nОбувь — €90\n\nПродано"

    assert not apply_lot_edit(
        [first, second], [], before, after, multiple=True, sold=True
    )
    assert first.active is True and second.active is True


def test_cannot_match_duplicate_unnamed_variants_by_position():
    first_card, second_card = card("Куртка", "3000"), card("Куртка", "5000")
    first, second = stored(1, first_card), stored(2, second_card)
    before, after = "Куртка — 3000\nКуртка — 5000", "Куртка — 5000\nКуртка — 2800"

    assert not apply_lot_edit(
        [first, second],
        [second_card, card("Куртка", "2800")],
        before,
        after,
        multiple=True,
        sold=False,
    )
    assert (first.active, second.active, first.price, second.price) == (
        True,
        True,
        "3000",
        "5000",
    )


def test_reordered_and_new_lots_preserve_existing_uuids():
    jeans, jacket, scarf = (
        card("Джинсы", "1500"),
        card("Куртка", "3000"),
        card("Шарф", "500"),
    )
    first, second = stored(1, jeans), stored(2, jacket)
    before = "Джинсы — 1500\nКуртка — 3000\nШарф — цена позже"
    after = "Куртка — 3000\nШарф — 500\nДжинсы — 1500"

    pending = preview_lot_additions(
        [first, second], [jeans, jacket, scarf], before, after, multiple=True
    )
    assert pending == [(2, scarf)]
    assert (first.position, second.position) == (1, 2)

    additions = apply_lot_edit(
        [first, second],
        [jeans, jacket, scarf],
        before,
        after,
        multiple=True,
        sold=False,
    )

    assert additions == pending
    assert (first.position, second.position) == (3, 1)
    assert (first.price, second.price) == ("1500", "3000")
