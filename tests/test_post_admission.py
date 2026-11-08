from datetime import timedelta

import pytest
from sqlalchemy import func, select

from tg_market.db.models import Message, MessagePhoto, PostMessage
from tg_market.db.models import Post as StoredPost
from tg_market.parsing.admission import post_rejection_reason
from tg_market.telegram.post import Post
from tg_market.telegram.records import snapshot


@pytest.mark.parametrize("text", [
    "Куртка, размер L, 2 500 ₽. Доставка 500 ₽. Торг, писать @seller",
    "80 €, писать @seller",
    "Levi's 501\nW32 L34\n1500р",
    "Худи\nЦена: 2500",
    "Свитер 2,5к",
    "Пальто\n2500",
    "Рубашка\nРазмер 48\n2500 ₽",
    "Кроссовки $80",
    "Куртка: было 3000 ₽, теперь 2500 ₽",
    "Сумка\n100 BYN",
])
def test_photo_with_sale_price_is_admitted_without_requiring_name_or_size(
    channel, make_photo_message, text,
):
    post = Post.from_messages([make_photo_message(text=text)], channel)
    assert post_rejection_reason(post) is None


@pytest.mark.parametrize(("text", "reason"), [
    ("", "no_sale_price"),
    ("Куртка, размер L", "no_sale_price"),
    ("Куртка, цена в ЛС", "no_sale_price"),
    ("Куртка, размер 48, грудь 56 см, доставка 500 ₽", "no_sale_price"),
    ("Куртка\nДоставка: 500р", "no_sale_price"),
    ("Куртка, раньше 2500 ₽", "no_sale_price"),
    ("Куртки от 2500 ₽", "no_sale_price"),
    ("Куртка 2500–3000 ₽", "no_sale_price"),
    ("Куртка, скидка 20%", "no_sale_price"),
    ("Куртка 0 ₽", "no_sale_price"),
    ("Куртка\n48", "no_sale_price"),
    ("Куртка\nТелефон: +7 999 123 45 67", "no_sale_price"),
    ("Куртка https://example.com/2500р", "no_sale_price"),
    ("Подписывайтесь на наш канал! Куртки за 2500 ₽", "advertisement"),
    ("Реклама магазина одежды, вещи 2500 ₽", "advertisement"),
    ("Розыгрыш куртки стоимостью 2500 ₽", "advertisement"),
    ("Куртки по промокоду за 2500 ₽", "advertisement"),
    ("Subscribe to our channel, jackets 80 EUR", "advertisement"),
    ("iPhone 16, 50 000 ₽", "non_clothing"),
])
def test_photo_without_item_price_or_with_advertisement_is_rejected(
    channel, make_photo_message, text, reason,
):
    post = Post.from_messages([make_photo_message(text=text)], channel)
    assert post_rejection_reason(post) == reason


def test_sale_text_without_photo_is_rejected(channel, make_message):
    assert post_rejection_reason(Post.from_messages([make_message()], channel)) == "no_photo"


@pytest.mark.parametrize("grouped_id", [None, 123])
async def test_rejected_publication_leaves_no_source_photo_post_or_link(
    post_service, database, channel, make_photo_message, grouped_id,
):
    messages = [make_photo_message(2, text="Куртка, цена в ЛС", grouped_id=grouped_id)]
    if grouped_id is not None:
        messages.append(make_photo_message(5, text="", grouped_id=grouped_id))
    post = Post.from_messages(messages, channel)
    assert await post_service.save(post, post_filter=post_rejection_reason) is None
    async with database.session() as session:
        for model in (Message, MessagePhoto, StoredPost, PostMessage):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_admission_uses_accepted_sources_instead_of_stale_price(
    post_service, message_service, channel, make_photo_message,
):
    original = Post.from_messages([make_photo_message()], channel)
    await message_service.ingest(snapshot(make_photo_message(
        text="Реклама", edit_date=channel.date + timedelta(hours=1),
    ), channel, origin="live_edit", pts=2))
    assert await post_service.save(original, post_filter=post_rejection_reason) is None
    assert await post_service.list_posts(include_deleted=True) == []
    [source] = await message_service.list_messages()
    assert source.text == "Реклама"
