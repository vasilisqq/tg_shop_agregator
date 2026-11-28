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


async def test_persists_source_text_ordered_lots_and_photos(db):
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
    messages = [
        snap(5, text="Подпись", grouped_id=70),
        snap(6, text=None, grouped_id=70),
    ]
    photos = [
        StoredPhoto(message_id, photo_id, f"fake/{photo_id}")
        for message_id, photo_id in [(5, 91), (5, 92), (6, 90)]
    ]

    await PublicationService(db).save(
        messages,
        "multiple_clothes",
        cards=[first, second],
        clothes_type=0,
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
        (1, None, "€90", None, "Грудь 100 см", None, "@demo_contact"),
        (2, "Куртка", "3 000 ₽", ["38-39"], "Грудь 100 см", None, "@demo_contact"),
    ]
    assert [
        (photo.position, photo.message_id, photo.telegram_photo_id, photo.s3_key)
        for photo in photo_objects
    ] == [
        (1, 5, 91, "fake/91"),
        (2, 5, 92, "fake/92"),
        (3, 6, 90, "fake/90"),
    ]
    db.flush.assert_awaited_once()


@pytest.mark.parametrize("replies", [(7,), (7, 7), (None,), (7, 8)])
async def test_sold_requires_a_single_explicit_reply(db, replies):
    messages = [
        snap(i, text="Продано", grouped_id=None, reply_to_message_id=reply)
        for i, reply in enumerate(replies, start=11)
    ]

    await PublicationService(db).save(
        messages, "sold", cards=[], clothes_type=None, photos=[]
    )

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

    await PublicationService(db).save(
        [message], "sold", cards=[], clothes_type=None, photos=[]
    )

    db.add_all.assert_not_called()
    db.execute.assert_not_awaited()


async def test_edit_updates_only_one_card_and_the_source_version(db):
    edited_at = PUBLISHED_AT + timedelta(hours=1)
    jacket, shoes = (
        Post(name="Куртка", price="3000", position=1, active=True),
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
        clothes_type=None,
        photos=None,
    )

    assert (jacket.price, shoes.price) == ("2500", "€90")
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
        clothes_type=None,
        photos=None,
    )

    assert last.deleted is True and post.active is False
    assert publication.photos == [saved_photo]
    db.delete.assert_not_awaited()
