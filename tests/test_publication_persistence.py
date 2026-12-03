from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from worker.database.models import Message, Post, Publication, PublicationPhoto
from worker.schemas.analysis import ClothDescription
from worker.schemas.image import StoredPhoto
from worker.schemas.messages import MessageSnap
from worker.services.publication_service import PublicationService

pytestmark = pytest.mark.asyncio

CHANNEL_ID = -1000000000042
PUBLISHED_AT = datetime(2026, 11, 28, 11, tzinfo=UTC)


def snap(message_id: int, **kwargs) -> MessageSnap:
    return MessageSnap(
        id=message_id, channel_id=CHANNEL_ID, published_at=PUBLISHED_AT, **kwargs
    )


@pytest.fixture
def db():
    return SimpleNamespace(
        scalar=AsyncMock(return_value=uuid4()),
        flush=AsyncMock(),
        execute=AsyncMock(return_value=[]),
        add_all=Mock(),
        add=Mock(),
        delete=AsyncMock(),
    )


async def test_persists_source_and_keeps_photo_owners_when_first_lot_is_skipped(db):
    first = ClothDescription(
        brand=None,
        name=None,
        price="€90",
        description=None,
        size=None,
        measures="Грудь 100 см",
        sailer="@demo_contact",
    )
    second = first.model_copy(
        update={"name": "Куртка", "price": "3 000 ₽", "size": ["38-39"]}
    )
    third = first.model_copy(update={"name": "Шарф", "price": "1 500 ₽"})
    messages = [
        snap(5, text="Подпись", grouped_id=70),
        snap(6, text=None, grouped_id=70),
    ]
    photos = [
        StoredPhoto(5, 91, "fake/91"),
        StoredPhoto(5, 92, "fake/92", 2),
        StoredPhoto(6, 90, "fake/90", 3),
    ]

    await PublicationService(db).save(
        messages,
        "multiple_clothes",
        cards=[first, second, third],
        category_ids={1: 0, 2: 7, 3: 8},
        photos=photos,
    )

    insert = db.scalar.call_args.args[0].compile(dialect=postgresql.dialect())
    assert {
        key: insert.params[key]
        for key in (
            "channel_id",
            "first_message_id",
            "grouped_id",
            "published_at",
            "text_type",
        )
    } == {
        "channel_id": CHANNEL_ID,
        "first_message_id": 5,
        "grouped_id": 70,
        "published_at": PUBLISHED_AT,
        "text_type": "multiple_clothes",
    }
    assert "ON CONFLICT DO NOTHING" in str(insert)
    message_objects, posts, photo_objects = [
        entry.args[0] for entry in db.add_all.call_args_list
    ]
    assert all(isinstance(obj, Message) for obj in message_objects)
    assert all(isinstance(obj, Post) for obj in posts)
    assert all(isinstance(obj, PublicationPhoto) for obj in photo_objects)
    assert all(
        obj.publication_id == db.scalar.return_value
        for obj in [*message_objects, *posts, *photo_objects]
    )
    assert [(msg.id, msg.text) for msg in message_objects] == [
        (5, "Подпись"),
        (6, None),
    ]
    assert [
        (
            post.position,
            post.name,
            post.price,
            post.size,
            post.measures,
            post.kind,
            post.seller,
        )
        for post in posts
    ] == [
        (2, "Куртка", "3 000 ₽", ["38-39"], "Грудь 100 см", 7, "@demo_contact"),
        (3, "Шарф", "1 500 ₽", None, "Грудь 100 см", 8, "@demo_contact"),
    ]
    assert [
        (photo.position, photo.message_id, photo.telegram_photo_id, photo.s3_key)
        for photo in photo_objects
    ] == [
        (1, 5, 91, "fake/91"),
        (2, 5, 92, "fake/92"),
        (3, 6, 90, "fake/90"),
    ]
    assert [photo.post_id for photo in photo_objects] == [
        None,
        posts[0].id,
        posts[1].id,
    ]
    db.flush.assert_awaited_once()


async def test_empty_category_plan_records_only_the_source_without_binding_prices(db):
    listing = ClothDescription(
        brand=None,
        name="Модель A",
        price="€90",
        description=None,
        size=None,
        measures=None,
        sailer="@demo_contact",
    )
    await PublicationService(db).save(
        [snap(5, text="Модель A — €90", grouped_id=None)],
        "cloth_description",
        cards=[listing],
        category_ids={},
        photos=[],
    )

    (messages,) = db.add_all.call_args.args
    assert len(messages) == 1 and messages[0].id == 5
    db.add_all.assert_called_once()
    db.execute.assert_not_awaited()


async def test_new_album_lots_added_on_edit_do_not_inherit_the_skipped_cover(db):
    before = "Скоро в продаже"
    after = "Модель A — €90\nРубашка — €80"
    saved = Publication(
        id=uuid4(),
        first_message_id=5,
        grouped_id=70,
        published_at=PUBLISHED_AT,
        text_type="multiple_clothes",
        messages=[
            Message(id=5, text=before, deleted=False),
            Message(id=6, deleted=False),
        ],
    )
    first = ClothDescription(
        brand=None,
        name="Модель A",
        price="€90",
        description=None,
        size=None,
        measures=None,
        sailer="@demo_contact",
    )

    await PublicationService(db).revise(
        saved,
        [snap(5, text=after, grouped_id=70), snap(6, text=None, grouped_id=70)],
        set(),
        "multiple_clothes",
        cards=[first, first.model_copy(update={"name": "Рубашка", "price": "€80"})],
        category_ids={2: 9},
        photos=[StoredPhoto(5, 91, "fake/91"), StoredPhoto(6, 92, "fake/92", 2)],
    )

    ([post],) = db.add_all.call_args.args
    assert (post.position, post.kind) == (2, 9)
    _, cover, second = (entry.args[0] for entry in db.add.call_args_list)
    assert (cover.post_id, second.post_id) == (None, post.id)


@pytest.mark.parametrize("replies", [(7,), (7, 7), (None,), (7, 8)])
async def test_sold_requires_a_single_explicit_reply(db, replies):
    messages = [
        snap(i, text="Продано", grouped_id=None, reply_to_message_id=reply)
        for i, reply in enumerate(replies, start=11)
    ]

    await PublicationService(db).save(messages, "sold", cards=[], photos=[])

    message_objects = db.add_all.call_args_list[0].args[0]
    assert [obj.reply_to_message_id for obj in message_objects] == list(replies)
    if set(replies) == {7}:
        db.execute.assert_awaited_once()
        query = db.execute.call_args.args[0].compile(dialect=postgresql.dialect())
        assert query.params == {
            "active": False,
            "channel_id_1": CHANNEL_ID,
            "id_1": 7,
            "text_type_1": "cloth_description",
        }
    else:
        db.execute.assert_not_awaited()


async def test_duplicate_publication_does_not_write_children_or_update_status(db):
    db.scalar.return_value = None
    message = snap(11, text="Продано", grouped_id=None, reply_to_message_id=7)

    await PublicationService(db).save([message], "sold", cards=[], photos=[])

    db.add_all.assert_not_called()
    db.execute.assert_not_awaited()


async def test_edit_updates_only_one_card_and_the_source_version(db):
    edited_at = PUBLISHED_AT + timedelta(hours=1)
    jacket, shoes = (
        Post(name="Куртка", price="3000", position=1, active=True, kind=7),
        Post(name="Обувь", price="€90", position=2, active=True),
    )
    before, after = "Куртка — 3000\nОбувь — €90", "Куртка — 2500\nОбувь — €90"
    source = Message(id=5, text=before, deleted=False)
    publication = Publication(
        id=uuid4(),
        first_message_id=5,
        published_at=PUBLISHED_AT,
        text_type="multiple_clothes",
        messages=[source],
        posts=[jacket, shoes],
    )
    revised = ClothDescription(
        name="Куртка",
        brand=None,
        price="2500",
        description=None,
        size=None,
        measures=None,
        sailer="@demo_contact",
    )
    unexpected = revised.model_copy(update={"name": "Обувь", "price": "€10"})

    await PublicationService(db).revise(
        publication,
        [snap(5, text=after, grouped_id=None, edit_date=edited_at)],
        set(),
        "multiple_clothes",
        cards=[unexpected, revised],
        category_ids={1: 9, 2: 10},
        photos=None,
    )

    assert (jacket.price, shoes.price) == ("2500", "€90")
    assert (jacket.kind, shoes.kind) == (7, None)
    assert jacket.price_changed_at == edited_at and shoes.price_changed_at is None
    assert (source.text, source.edit_date) == (after, edited_at)
    db.add_all.assert_not_called()
    db.delete.assert_not_awaited()


async def test_delete_last_album_member_disables_lots_but_keeps_source_and_s3_links(db):
    first, last = Message(id=4, deleted=True), Message(id=5, deleted=False)
    post = Post(position=1, active=True)
    saved_photo = PublicationPhoto(
        message_id=5, position=1, telegram_photo_id=90, s3_key="stored/90"
    )
    publication = Publication(
        id=uuid4(),
        text_type="cloth_description",
        messages=[first, last],
        posts=[post],
        photos=[saved_photo],
    )

    await PublicationService(db).revise(
        publication,
        [],
        {4, 5},
        "cloth_description",
        cards=None,
        photos=None,
    )

    assert last.deleted is True and post.active is False
    assert publication.photos == [saved_photo]
    db.delete.assert_not_awaited()
