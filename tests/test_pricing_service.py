from datetime import timedelta

import pytest
from sqlalchemy import func, select
from telethon import types, utils

from tg_market.db.models import Message, PostMessage, PricingEvent
from tg_market.parsing.admission import post_rejection_reason
from tg_market.repositories.pricing import PricingRepository
from tg_market.telegram.post import Post
from tg_market.telegram.records import deletion, snapshot


@pytest.fixture
def price_message(channel, make_message):
    def factory(message_id, text, *, hour=1, reply_to=None, edit_hour=None, **kwargs):
        return make_message(
            message_id, text, date=channel.date + timedelta(hours=hour),
            edit_date=channel.date + timedelta(hours=edit_hour) if edit_hour is not None else None,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=reply_to) if reply_to else None,
            **kwargs,
        )
    return factory


async def save(service, channel, *messages):
    return await service.save(
        Post.from_messages(messages, channel), post_filter=post_rejection_reason,
    )


async def test_reply_to_album_member_preserves_original_product_and_currency_provenance(
    post_service, database, channel, make_photo_message, price_message,
):
    await save(post_service, channel,
               make_photo_message(1, text="Куртка 80 €", grouped_id=123),
               make_photo_message(2, text="", grouped_id=123))
    [original] = await post_service.list_posts()
    assert await save(post_service, channel, price_message(3, "Теперь 60", reply_to=2)) is None
    [updated] = await post_service.list_posts()
    assert updated.id == original.id and updated.message_ids == (1, 2)
    assert updated.text == original.text and updated.photos == original.photos
    assert updated.data == original.data
    assert updated.pricing.base_price.amount_minor == "8000"
    assert updated.pricing.effective_price.amount_minor == "6000"
    assert updated.pricing.effective_price.currency == "EUR"
    assert updated.pricing.price_source.message_id == 3
    assert updated.pricing.price_source.source_url == "https://t.me/market_test/3"
    assert updated.pricing.currency_source.message_id == 1
    assert await post_service.counts(original.channel_id) == (1, 2)
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(PostMessage)) == 2
        assert await session.scalar(select(func.count()).select_from(Message)) == 3
    [event] = await post_service.list_pricing_events(original.channel_id)
    assert event.active and event.post_id == original.id and event.target_message_id == 2


async def test_original_typo_keeps_reply_price_but_changed_price_takes_precedence(
    post_service, database, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 80 €"))
    await save(post_service, channel, price_message(2, "Теперь 60 €", reply_to=1))
    async with database.transaction() as session:
        original = await session.scalar(select(PricingEvent).where(PricingEvent.kind == "original"))
        # Старые события ещё не содержат нового необязательного поля.
        original.data = {
            key: value for key, value in original.data.items() if key != "alternatives"
        }
    await post_service.capture(snapshot(make_photo_message(
        text="Куртка без опечатки, 80 €", edit_date=channel.date + timedelta(hours=2),
    ), channel, origin="live_edit", pts=10))
    [typo] = await post_service.list_posts()
    assert typo.pricing.effective_price.amount_minor == "6000"
    assert typo.pricing.price_source.message_id == 2
    await post_service.capture(snapshot(make_photo_message(
        text="Куртка без опечатки, 55 €", edit_date=channel.date + timedelta(hours=3),
    ), channel, origin="live_edit", pts=11))
    [changed] = await post_service.list_posts()
    assert changed.pricing.effective_price.amount_minor == "5500"
    assert changed.pricing.price_source.kind == "original"


async def test_currency_variants_survive_discounts_and_expiry(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Шуба 5.600₽/200BYN"))
    await save(post_service, channel, price_message(2, "На всё скидка 10% весь день"))
    [during] = await post_service.list_posts(now=channel.date + timedelta(hours=2))
    assert [(amount.currency, amount.amount_minor)
            for amount in during.pricing.effective_price.amounts] == [
        ("RUB", "504000"), ("BYN", "18000"),
    ]
    assert during.pricing.discount.applied
    [expired] = await post_service.list_posts(now=channel.date + timedelta(hours=21))
    assert expired.pricing.effective_price == during.pricing.base_price
    assert expired.pricing.discount.status == "expired"

    await save(post_service, channel, price_message(3, "На всё скидка 20 BYN", hour=2))
    [fixed] = await post_service.list_posts()
    assert [(amount.currency, amount.amount_minor)
            for amount in fixed.pricing.effective_price.amounts] == [
        ("RUB", "560000"), ("BYN", "18000"),
    ]
    assert fixed.pricing.discount.applied and fixed.pricing.issues == ()


async def test_reply_after_multiple_currencies_requires_an_explicit_currency(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Шуба 5.600₽/200BYN"))
    await save(post_service, channel, price_message(2, "Теперь 180", reply_to=1))
    [unknown] = await post_service.list_posts()
    assert unknown.pricing.effective_price.kind == "unknown"
    assert unknown.pricing.issues == ("unknown_currency",)
    await save(post_service, channel, price_message(3, "Теперь 180BYN", hour=2, reply_to=1))
    await save(post_service, channel, price_message(4, "Теперь 170", hour=3, reply_to=1))
    [updated] = await post_service.list_posts()
    assert updated.pricing.effective_price.amount_minor == "17000"
    assert updated.pricing.effective_price.currency == "BYN"
    assert updated.pricing.effective_price.alternatives == ()
    assert updated.pricing.currency_source.message_id == 3


async def test_secondary_currency_changes_priority_but_formatting_does_not(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Шуба 5.600₽/200BYN"))
    await save(post_service, channel, price_message(2, "Теперь 5000₽/180BYN", reply_to=1))
    await post_service.capture(snapshot(make_photo_message(
        text="Шуба 5 600 ₽ / 200 BYN", edit_date=channel.date + timedelta(hours=2),
    ), channel, origin="live_edit", pts=10))
    [reformatted] = await post_service.list_posts()
    assert reformatted.pricing.price_source.message_id == 2
    assert reformatted.pricing.effective_price.amount_minor == "500000"
    await post_service.capture(snapshot(make_photo_message(
        text="Шуба 5 600 ₽ / 190 BYN", edit_date=channel.date + timedelta(hours=3),
    ), channel, origin="live_edit", pts=11))
    [changed] = await post_service.list_posts()
    assert changed.pricing.price_source.kind == "original"
    assert changed.pricing.effective_price.amount_minor == "560000"
    assert changed.pricing.effective_price.alternatives[0].amount_minor == "19000"


async def test_reply_edit_removal_deletion_and_stale_replay_recompute_price(
    post_service, database, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 80 €"))
    reply = price_message(2, "Теперь 70 €", reply_to=1)
    await save(post_service, channel, reply)
    newer = price_message(3, "Теперь 60 €", hour=2, reply_to=1)
    await save(post_service, channel, newer)
    await post_service.capture(snapshot(price_message(
        3, "Спасибо!", hour=2, reply_to=1, edit_hour=3,
    ), channel, origin="live_edit", pts=5))
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "7000"
    await post_service.capture(deletion(post.channel_id, 2, origin="live_delete", pts=6))
    await save(post_service, channel, reply)
    await save(post_service, channel, newer)
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "8000"
    events = await post_service.list_pricing_events(post.channel_id)
    assert all(not event.active for event in events)
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(PricingEvent)) == 3


async def test_reply_before_original_and_deleted_intermediate_keep_exact_association(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, price_message(3, "Теперь 50 €", hour=2, reply_to=2))
    await save(post_service, channel, price_message(2, "Теперь 60 €", reply_to=1))
    channel_id = utils.get_peer_id(channel)
    events = await post_service.list_pricing_events(channel_id)
    assert all(event.post_id is None for event in events)
    await save(post_service, channel, make_photo_message(text="Куртка 80 €"))
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "5000"
    await post_service.capture(deletion(channel_id, 2, origin="live_delete", pts=10))
    await save(post_service, channel, price_message(4, "Теперь 40 €", hour=3, reply_to=3))
    [updated] = await post_service.list_posts()
    assert updated.id == post.id and updated.pricing.effective_price.amount_minor == "4000"
    events = await post_service.list_pricing_events(channel_id)
    assert all(event.post_id == post.id for event in events)


async def test_cross_peer_forwarded_and_customer_messages_cannot_update_prices(
    post_service, channel, make_photo_message, make_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 80 €"))
    messages = [
        make_message(2, "Теперь 20 €", reply_to=types.MessageReplyHeader(
            reply_to_msg_id=1, reply_to_peer_id=types.PeerChannel(channel.id + 1),
        )),
        price_message(3, "Теперь 20 €", reply_to=1, post=False),
        price_message(4, "Теперь 20 €", reply_to=1, fwd_from=types.MessageFwdHeader(
            date=channel.date, from_id=types.PeerChannel(channel.id + 1),
        )),
        make_message(5, "Теперь 20 €", reply_to=types.MessageReplyHeader(reply_to_top_id=1)),
        make_message(6, "На всё скидка 20%", reply_to=types.MessageReplyHeader(
            reply_to_msg_id=1, reply_to_peer_id=types.PeerChannel(channel.id + 1),
        )),
        price_message(7, "На всё скидка 20%", post=False),
        price_message(8, "На всё скидка 20%", fwd_from=types.MessageFwdHeader(
            date=channel.date, from_id=types.PeerChannel(channel.id + 1),
        )),
    ]
    for message in messages:
        await save(post_service, channel, message)
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "8000"
    assert await post_service.list_pricing_events(post.channel_id) == []


async def test_currency_never_comes_from_another_product(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(1, text="Куртка, цена 1000"))
    await save(post_service, channel, make_photo_message(2, text="Рубашка 80 €"))
    await save(post_service, channel, price_message(3, "Теперь 800", reply_to=1))
    post = await post_service.get_for_message(utils.get_peer_id(channel), 1)
    assert post.pricing.effective_price.kind == "unknown"
    assert post.pricing.issues == ("unknown_currency",)


async def test_channel_discount_applies_to_existing_and_new_products_without_compounding(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 100 €"))
    promotion = price_message(2, "На всё скидка 10%")
    await save(post_service, channel, promotion)
    await save(post_service, channel, make_photo_message(
        3, text="Рубашка 50 €", date=channel.date + timedelta(hours=2),
    ))
    for _ in range(2):
        await save(post_service, channel, promotion)
        posts = await post_service.list_posts()
        assert {post.pricing.effective_price.amount_minor for post in posts} == {"9000", "4500"}
        assert all(post.pricing.discount.applied for post in posts)
        assert all(post.pricing.discount.terms.ends_at is None for post in posts)
        assert all(post.pricing.discount.terms.end_kind == "unspecified" for post in posts)
    assert await post_service.counts(posts[0].channel_id) == (2, 2)


async def test_discount_expires_on_read_and_does_not_reactivate_previous_promotion(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 100 €"))
    await save(post_service, channel, price_message(2, "На всё скидка 10%"))
    await save(post_service, channel, price_message(
        3, "На всё скидка 20% до 01.10.2026 06:00 МСК", hour=2,
    ))
    channel_id = utils.get_peer_id(channel)
    before = await post_service.get_for_message(
        channel_id, 1, now=channel.date + timedelta(hours=2),
    )
    assert before.pricing.effective_price.amount_minor == "8000"
    assert before.pricing.discount.status == "active"
    at_end = await post_service.get_for_message(
        channel_id, 1, now=channel.date + timedelta(hours=3),
    )
    assert at_end.pricing.effective_price.amount_minor == "10000"
    assert at_end.pricing.discount.status == "expired" and not at_end.pricing.discount.applied
    await post_service.capture(deletion(channel_id, 3, origin="live_delete", pts=10))
    [reverted] = await post_service.list_posts()
    assert reverted.pricing.effective_price.amount_minor == "9000"
    await save(post_service, channel, price_message(4, "Скидки отменены", hour=4))
    [cancelled] = await post_service.list_posts()
    assert cancelled.pricing.effective_price.amount_minor == "10000"
    assert cancelled.pricing.discount.status == "cancelled"


async def test_future_discount_waits_for_start_and_typo_does_not_extend_relative_deadline(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 100 €"))
    await save(post_service, channel, price_message(2, "На всё скидка 10%"))
    await save(post_service, channel, price_message(
        3, "На всё скидка 20% с 03.10 по 05.10", hour=2,
    ))
    channel_id = utils.get_peer_id(channel)
    before = await post_service.get_for_message(channel_id, 1, now=channel.date + timedelta(days=1))
    during = await post_service.get_for_message(channel_id, 1, now=channel.date + timedelta(days=2))
    assert before.pricing.effective_price.amount_minor == "9000"
    assert during.pricing.effective_price.amount_minor == "8000"
    await save(post_service, channel, price_message(4, "На всё скидка 30% до завтра", hour=3))
    await post_service.capture(snapshot(price_message(
        4, "На всё скидка 30% до завтра!", hour=3, edit_hour=25,
    ), channel, origin="live_edit", pts=10))
    [relative, *_] = await post_service.list_pricing_events(channel_id)
    assert relative.discount.terms.ends_at == channel.date + timedelta(days=1, hours=21)
    assert relative.source.effective_at == channel.date + timedelta(hours=3)


async def test_explicit_reply_after_promotion_is_final_and_new_promotion_uses_it_as_base(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 100 €"))
    await save(post_service, channel, price_message(2, "На всё скидка 20%"))
    await save(post_service, channel, price_message(3, "Теперь 70 €", hour=2, reply_to=1))
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "7000" and not post.pricing.discount.applied
    await save(post_service, channel, price_message(4, "На всё скидка 10%", hour=3))
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "6300" and post.pricing.discount.applied
    assert post.pricing.base_price.amount_minor == "10000"


async def test_unknown_deadline_is_visible_and_is_not_applied_as_an_indefinite_discount(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 100 €"))
    await save(post_service, channel, price_message(2, "На всё скидка 20% до праздников"))
    [post] = await post_service.list_posts()
    assert post.pricing.base_price.amount_minor == "10000"
    assert post.pricing.effective_price.kind == "unknown"
    assert post.pricing.discount.status == "unresolved"
    assert not post.pricing.discount.applied and "unresolved_deadline" in post.pricing.issues


async def test_lowered_price_reply_and_day_discount_expire_to_the_updated_price(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 2000 ₽"))
    await save(post_service, channel, price_message(2, "Цена снижена до 1500", reply_to=1))
    await save(post_service, channel, price_message(3, "На всё скидка 20% весь день", hour=2))
    [during] = await post_service.list_posts(now=channel.date + timedelta(hours=3))
    assert during.pricing.effective_price.amount_minor == "120000"
    assert during.pricing.discount.applied
    [expired] = await post_service.list_posts(now=channel.date + timedelta(hours=21))
    assert expired.id == during.id
    assert expired.pricing.effective_price.amount_minor == "150000"
    assert expired.pricing.effective_price.currency == "RUB"
    assert expired.pricing.price_source.message_id == 2
    assert expired.pricing.discount.status == "expired"
    assert not expired.pricing.discount.applied


async def test_scheduled_promotion_uses_start_time_after_intervening_reply_and_discount(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 100 €"))
    await save(post_service, channel, price_message(
        2, "На всё скидка 20% с 03.10 по 05.10", hour=1,
    ))
    await save(post_service, channel, price_message(3, "Теперь 80 €", hour=2, reply_to=1))
    await save(post_service, channel, price_message(4, "На всё скидка 10%", hour=3))
    [before] = await post_service.list_posts(now=channel.date + timedelta(days=1))
    assert before.pricing.effective_price.amount_minor == "7200"
    [during] = await post_service.list_posts(now=channel.date + timedelta(days=2))
    assert during.pricing.effective_price.amount_minor == "6400"
    assert during.pricing.discount.source.message_id == 2 and during.pricing.discount.applied
    [expired] = await post_service.list_posts(now=channel.date + timedelta(days=5))
    assert expired.pricing.effective_price.amount_minor == "8000"
    assert expired.pricing.discount.status == "expired"


async def test_conditional_promotion_only_makes_price_unknown_inside_its_known_window(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 100 €"))
    await save(post_service, channel, price_message(
        2, "На всё скидка до 20% с 03.10 по 05.10",
    ))
    [before] = await post_service.list_posts(now=channel.date + timedelta(days=1))
    assert before.pricing.effective_price.amount_minor == "10000"
    assert before.pricing.discount.status == "upcoming"
    [during] = await post_service.list_posts(now=channel.date + timedelta(days=2))
    assert during.pricing.effective_price.kind == "unknown"
    assert during.pricing.discount.status == "unresolved"
    [expired] = await post_service.list_posts(now=channel.date + timedelta(days=5))
    assert expired.pricing.effective_price.amount_minor == "10000"
    assert expired.pricing.discount.status == "expired"


async def test_price_math_rounds_minor_units_and_fixed_discount_respects_currency(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(text="Куртка 10,01 €"))
    await save(post_service, channel, price_message(2, "На всё скидка 12,5%"))
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "876"
    await save(post_service, channel, price_message(3, "На всё скидка 5 EUR", hour=2))
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "501"
    await save(post_service, channel, price_message(4, "На всё скидка 100 ₽", hour=3))
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.amount_minor == "1001"
    assert not post.pricing.discount.applied and "discount_currency_mismatch" in post.pricing.issues


async def test_first_import_cannot_infer_price_edit_time_from_original_edit_date(
    post_service, channel, make_photo_message, price_message,
):
    await save(post_service, channel, make_photo_message(
        text="Куртка 80 €", edit_date=channel.date + timedelta(hours=3),
    ))
    await save(post_service, channel, price_message(2, "Теперь 60 €", hour=2, reply_to=1))
    [post] = await post_service.list_posts()
    assert post.pricing.effective_price.kind == "unknown"
    assert "source_conflict" in post.pricing.issues


async def test_pricing_write_failure_rolls_back_source_and_does_not_create_product(
    post_service, database, channel, make_photo_message, price_message, monkeypatch,
):
    await save(post_service, channel, make_photo_message(text="Куртка 80 €"))
    previous = await post_service.list_posts()
    sync = PricingRepository.sync

    async def fail_after_sync(*args, **kwargs):
        await sync(*args, **kwargs)
        raise RuntimeError("price write failed")

    monkeypatch.setattr(PricingRepository, "sync", fail_after_sync)
    with pytest.raises(RuntimeError, match="price write failed"):
        await save(post_service, channel, price_message(2, "Теперь 60 €", reply_to=1))
    assert await post_service.list_posts() == previous
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Message)) == 1
        assert await session.scalar(select(func.count()).select_from(PricingEvent)) == 1
