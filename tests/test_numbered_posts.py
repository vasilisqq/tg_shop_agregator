import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from sqlalchemy import func, select
from telethon import types, utils

from tg_market.config import Settings
from tg_market.db.models import Message, PostMessage
from tg_market.parsing.admission import post_rejection_reason
from tg_market.parsing.llm import ExtractionResponse
from tg_market.parsing.numbered import numbered_sections, reply_item
from tg_market.repositories.extraction import ExtractionRepository
from tg_market.schemas.post import PostRead
from tg_market.schemas.product import ProductExtraction
from tg_market.services.extraction import ExtractionService
from tg_market.telegram.post import Post
from tg_market.telegram.records import deletion, snapshot

TEXT = "Одежда в наличии\n1) Куртка L, 100 €\n2) Брюки M, 60 €\n3) Рубашка S, 40 €"


@pytest.fixture
def numbered_post(channel, make_photo_message):
    def factory(text=TEXT, *, count=6):
        return Post.from_messages([
            make_photo_message(index, text=text if index == 1 else "", grouped_id=123)
            for index in range(1, count + 1)
        ], channel)
    return factory


@pytest.fixture
def numbered_edit(channel, make_photo_message):
    def factory(text, *, hour=1, **kwargs):
        return snapshot(make_photo_message(
            1, text=text, grouped_id=123, edit_date=channel.date + timedelta(hours=hour), **kwargs,
        ), channel, origin="live_edit", pts=100 + hour)
    return factory


@pytest.mark.parametrize("separator", ["\n", " "])
@pytest.mark.parametrize("marker", [")", "."])
def test_numbered_items_can_be_inline_or_multiline(separator, marker):
    text = separator.join(f"{number}{marker} {body}" for number, body in enumerate(
        ("Куртка L, 100 €", "Брюки M, 60 €", "Рубашка S, 40 €"), start=1,
    ))
    result = numbered_sections(text)
    assert result.issues == ()
    assert [section.number for section in result.sections] == [1, 2, 3]
    assert result.sections[1].text == "Брюки M, 60 €"


def test_numbered_measurements_and_conditions_remain_one_product():
    assert numbered_sections(
        "Куртка, 100 €\n1) Длина 70 см\n2) Грудь 55 см\n3) Доставка 500 ₽",
    ) is None


@pytest.mark.parametrize("text", ["1.50 €", "1.500 ₽", "25.99 USD"])
def test_decimal_price_reply_is_not_an_item_number(text):
    assert reply_item(text) == (None, text, ())


@pytest.mark.parametrize("kind", ["album", "rich"])
async def test_numbered_products_have_separate_ids_text_prices_and_equal_photo_groups(
    post_service, database, channel, numbered_post, make_rich_message, kind,
):
    post = numbered_post() if kind == "album" else Post.from_messages([
        make_rich_message(text=TEXT, photo_ids=tuple(range(101, 107))),
    ], channel)
    await post_service.save(post, post_filter=post_rejection_reason)
    cards = sorted(await post_service.list_posts(), key=lambda card: card.item_number)
    source = await post_service.get_for_message(post.channel_id, 1)
    assert source.is_container and source.data.processing.status == "skipped"
    assert len(cards) == len(source.items) == len({card.id for card in cards}) == 3
    assert {card.parent_id for card in cards} == {source.id}
    assert [card.pricing.effective_price.amount_minor for card in cards] == [
        "10000", "6000", "4000",
    ]
    assert [[photo.photo_id for photo in card.photos] for card in cards] == [
        [101, 102], [103, 104], [105, 106],
    ]
    assert all(card.text.startswith("Одежда в наличии\n\n") for card in cards)
    assert "Куртка" not in cards[1].text and "Рубашка" not in cards[1].text
    assert all(card.source_url == source.source_url for card in cards)
    assert PostRead.model_validate_json(source.model_dump_json()) == source
    assert await post_service.get_by_id(cards[1].id) == cards[1]
    assert await post_service.counts(post.channel_id) == (3, post.message_len)
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(PostMessage)) == (
            post.message_len
        )
        assert await session.scalar(select(func.count()).select_from(Message)) == post.message_len
    await post_service.save(post, post_filter=post_rejection_reason)
    assert {card.id for card in await post_service.list_posts()} == {card.id for card in cards}


async def test_shared_caption_edit_invalidates_only_changed_item_and_its_in_flight_job(
    post_service, database, numbered_post, numbered_edit,
):
    await post_service.save(numbered_post())
    original = {card.id: card for card in await post_service.list_posts()}
    service = ExtractionService(database, Settings(
        _env_file=None, llm_debounce_seconds=0, llm_requests_per_minute=1000,
    ), "d" * 64)
    now = datetime.now(UTC) + timedelta(seconds=1)
    jobs = [await service.claim(now=now + timedelta(seconds=index)) for index in range(3)]
    assert {job.post_id for job in jobs} == original.keys()
    assert all(
        sum(word in job.text for word in ("Куртка", "Брюки", "Рубашка")) == 1 for job in jobs
    )
    await post_service.capture(numbered_edit(TEXT.replace("60 €", "50 €")))
    for job in jobs:
        response = ExtractionResponse(ProductExtraction(classification="product"), "test", 10, 10)
        assert await service.complete(job, response) == (original[job.post_id].item_number != 2)
    cards = await post_service.list_posts()
    for card in cards:
        previous = original[card.id]
        if card.item_number == 2:
            assert card.data.processing.status == "pending"
            assert card.pricing.effective_price.amount_minor == "5000"
            assert card.last_update > previous.last_update
        else:
            assert card.data.processing.status == "done"
            assert card.last_update == previous.last_update
            assert card.pricing == previous.pricing
    next_job = await service.claim(now=now + timedelta(seconds=10))
    assert next_job.post_id == next(card.id for card in cards if card.item_number == 2)
    assert "50 €" in next_job.text and "100 €" not in next_job.text


async def test_removed_item_and_renumbered_survivors_keep_ids_and_original_photos(
    post_service, numbered_post, numbered_edit,
):
    await post_service.save(numbered_post())
    before = {card.item_number: card for card in await post_service.list_posts()}
    await post_service.capture(numbered_edit(
        "Одежда в наличии\n1) Брюки M, 60 €\n2) Рубашка S, 40 €",
    ))
    cards = sorted(await post_service.list_posts(), key=lambda card: card.item_number)
    assert [card.id for card in cards] == [before[2].id, before[3].id]
    assert [card.photos for card in cards] == [before[2].photos, before[3].photos]
    removed = await post_service.get_by_id(before[1].id)
    assert removed.deleted and removed.data.processing.status == "skipped"
    assert len(await post_service.list_posts(include_deleted=True)) == 3
    source = await post_service.get_by_id(cards[0].parent_id)
    assert source.split_issues == ("unassigned_photos",)
    # Повтор старой истории не возвращает удалённый пункт и прежнюю нумерацию.
    await post_service.save(numbered_post())
    assert {card.id for card in await post_service.list_posts()} == {card.id for card in cards}
    # Новая подтверждённая редакция может вернуть тот же товар.
    await post_service.capture(numbered_edit(TEXT, hour=2))
    assert {card.id for card in await post_service.list_posts()} == {
        card.id for card in before.values()
    }


async def test_partial_photo_deletion_and_photo_replacement_keep_assignments(
    post_service, channel, numbered_post, numbered_edit,
):
    await post_service.save(numbered_post())
    before = {card.item_number: card for card in await post_service.list_posts()}
    await post_service.capture(numbered_edit(TEXT, photo_id=999))
    first = await post_service.get_by_id(before[1].id)
    assert [photo.photo_id for photo in first.photos] == [999, 102]
    assert first.data == before[1].data
    await post_service.capture(deletion(
        utils.get_peer_id(channel), 3, origin="live_delete", pts=200,
    ))
    second = await post_service.get_by_id(before[2].id)
    third = await post_service.get_by_id(before[3].id)
    assert [photo.photo_id for photo in second.photos] == [104]
    assert third.model_dump(exclude={"message_ids", "message_len"}) == before[3].model_dump(
        exclude={"message_ids", "message_len"},
    )
    assert second.pricing == before[2].pricing


async def test_additional_item_gets_new_id_after_its_photos_arrive(
    post_service, channel, numbered_post, numbered_edit, make_photo_message,
):
    await post_service.save(numbered_post())
    before = {card.item_number: card.id for card in await post_service.list_posts()}
    text = TEXT + "\n4) Худи XL, 70 €"
    await post_service.capture(numbered_edit(text))
    source = await post_service.get_for_message(utils.get_peer_id(channel), 1)
    assert "unresolved_split" in source.split_issues
    for message_id in (7, 8):
        await post_service.capture(snapshot(make_photo_message(
            message_id, text="", grouped_id=123, date=channel.date + timedelta(hours=1),
        ), channel, origin="live_new", pts=200 + message_id), create_post=True)
    cards = {card.item_number: card for card in await post_service.list_posts()}
    assert {number: cards[number].id for number in before} == before
    assert cards[4].id not in before.values()
    assert [photo.photo_id for photo in cards[4].photos] == [107, 108]
    assert all(not card.split_issues for card in cards.values())


@pytest.mark.parametrize("initial_count", [1, 3, 4])
async def test_partial_live_album_completes_equal_groups_without_replacing_cards(
    post_service, channel, numbered_post, make_photo_message, initial_count,
):
    await post_service.save(numbered_post(count=initial_count))
    before = {card.item_number: card for card in await post_service.list_posts()}
    if initial_count != 3:
        assert before == {}
        source = await post_service.get_for_message(utils.get_peer_id(channel), 1)
        assert source.split_issues == ("unresolved_split", "photo_count_mismatch")
    for message_id in range(initial_count + 1, 7):
        await post_service.capture(snapshot(make_photo_message(
            message_id, text="", grouped_id=123,
        ), channel, origin="live_new", pts=100 + message_id), create_post=True)
    cards = sorted(await post_service.list_posts(), key=lambda card: card.item_number)
    assert all(cards[number - 1].id == card.id for number, card in before.items())
    assert [[photo.photo_id for photo in card.photos] for card in cards] == [
        [101, 102], [103, 104], [105, 106],
    ]
    assert all(cards[number - 1].data == card.data for number, card in before.items())
    source = await post_service.get_by_id(cards[0].parent_id)
    assert source.split_issues == ()


async def test_saved_post_becomes_container_and_releases_unspecified_price_reply(
    post_service, channel, numbered_post, make_message, monkeypatch,
):
    with monkeypatch.context() as legacy:
        legacy.setattr("tg_market.services.splitting.numbered_sections", lambda *_args, **_kw: None)
        await post_service.save(numbered_post())
    source = await post_service.get_for_message(utils.get_peer_id(channel), 1)
    await post_service.save(Post.from_messages([
        make_message(10, "Теперь 50 €", date=channel.date + timedelta(hours=1),
                     reply_to=types.MessageReplyHeader(reply_to_msg_id=1)),
    ], channel))
    [bound] = await post_service.list_pricing_events(source.channel_id)
    assert bound.post_id == source.id
    await post_service.save(numbered_post())
    parent = await post_service.get_by_id(source.id)
    assert parent.is_container and parent.data.processing.status == "skipped"
    assert len(parent.items) == 3
    assert [card.pricing.effective_price.amount_minor for card in parent.items] == [
        "10000", "6000", "4000",
    ]
    [ambiguous] = await post_service.list_pricing_events(source.channel_id)
    assert ambiguous.post_id is None and ambiguous.issues == ("unresolved_target",)


async def test_unresolved_edit_withdraws_prices_and_recovers_same_cards(
    post_service, numbered_post, numbered_edit,
):
    await post_service.save(numbered_post())
    before = {card.id for card in await post_service.list_posts()}
    await post_service.capture(numbered_edit(TEXT.replace("3)", "2)")))
    cards = await post_service.list_posts()
    assert {card.id for card in cards} == before
    assert all(card.pricing.effective_price.kind == "unknown" for card in cards)
    assert all(card.data.processing.status == "skipped" for card in cards)
    await post_service.capture(numbered_edit(TEXT, hour=2))
    cards = await post_service.list_posts()
    assert {card.id for card in cards} == before
    assert all(card.pricing.effective_price.kind == "fixed" for card in cards)


async def test_price_reply_targets_one_item_and_discount_applies_to_each_card(
    post_service, channel, numbered_post, numbered_edit, make_message,
):
    # Ответ может быть прочитан раньше исходного альбома.
    reply = make_message(10, "Товар №2: теперь 50", date=channel.date + timedelta(hours=1),
                         reply_to=types.MessageReplyHeader(reply_to_msg_id=1))
    await post_service.save(Post.from_messages([reply], channel), post_filter=post_rejection_reason)
    await post_service.save(numbered_post())
    await post_service.save(Post.from_messages([
        make_message(11, "На всё скидка 10%", date=channel.date + timedelta(hours=2)),
    ], channel))
    cards = {card.item_number: card for card in await post_service.list_posts()}
    assert {
        number: card.pricing.effective_price.amount_minor for number, card in cards.items()
    } == {
        1: "9000", 2: "4500", 3: "3600",
    }
    # Правка цены первого пункта не делает старую цену второго новее его ответа.
    await post_service.capture(numbered_edit(TEXT.replace("100 €", "80 €"), hour=3))
    updated = await post_service.get_by_id(cards[2].id)
    assert updated.pricing == cards[2].pricing
    unspecified = make_message(12, "Теперь 20 €", date=channel.date + timedelta(hours=4),
                               reply_to=types.MessageReplyHeader(reply_to_msg_id=1))
    await post_service.save(Post.from_messages([unspecified], channel))
    updated = await post_service.get_by_id(cards[2].id)
    assert updated.pricing == cards[2].pricing
    events = await post_service.list_pricing_events(utils.get_peer_id(channel))
    explicit = next(event for event in events if event.source.message_id == 10)
    ambiguous = next(event for event in events if event.source.message_id == 12)
    assert explicit.post_id == cards[2].id and explicit.target_item_number == 2
    assert ambiguous.post_id is None and "unresolved_target" in ambiguous.issues
    await post_service.capture(numbered_edit(
        "1) Брюки M, 60 €\n2) Рубашка S, 40 €", hour=5,
    ))
    survivor = await post_service.get_by_id(cards[2].id)
    assert survivor.item_number == 1
    assert survivor.pricing.effective_price.amount_minor == "4500"


async def test_deleting_shared_post_deletes_all_cards_and_stale_import_cannot_restore_them(
    post_service, channel, numbered_post,
):
    post = numbered_post()
    await post_service.save(post)
    ids = {card.id for card in await post_service.list_posts()}
    for message_id in post.message_ids:
        await post_service.capture(deletion(
            utils.get_peer_id(channel), message_id, origin="live_delete", pts=100 + message_id,
        ))
    await post_service.save(post)
    assert await post_service.list_posts() == []
    deleted = await post_service.list_posts(include_deleted=True)
    assert {card.id for card in deleted} == ids
    assert all(card.deleted and card.data.processing.status == "skipped" for card in deleted)
    assert await post_service.counts(post.channel_id) == (0, 0)


async def test_split_failure_rolls_back_shared_caption_and_every_child(
    post_service, numbered_post, numbered_edit, monkeypatch,
):
    await post_service.save(numbered_post())
    before = await post_service.get_for_message(numbered_post().channel_id, 1)
    refresh = ExtractionRepository.refresh

    async def fail_on_changed_item(repository, row, *args, **kwargs):
        await refresh(repository, row, *args, **kwargs)
        if row.item_number == 2:
            raise RuntimeError("item write failed")

    monkeypatch.setattr(ExtractionRepository, "refresh", fail_on_changed_item)
    with pytest.raises(RuntimeError, match="item write failed"):
        await post_service.capture(numbered_edit(TEXT.replace("60 €", "50 €")))
    assert await post_service.get_for_message(before.channel_id, 1) == before


async def test_migration_downgrade_does_not_silently_collapse_numbered_cards(
    post_service, numbered_post, alembic_config,
):
    await post_service.save(numbered_post())
    before = await post_service.list_posts()
    with pytest.raises(RuntimeError, match="independently tracked numbered items"):
        await asyncio.to_thread(command.downgrade, alembic_config, "c1e75a3f6480")
    assert await post_service.list_posts() == before
