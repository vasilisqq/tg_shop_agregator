from copy import copy
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from telethon import types, utils

from tg_market import api
from tg_market.db.models import MessagePhoto
from tg_market.db.models import Post as StoredPost
from tg_market.schemas.product import ProductExtraction
from tg_market.telegram.post import Post
from tg_market.telegram.records import deletion, snapshot


@pytest.fixture
async def catalog_client(database, monkeypatch):
    # Чтение каталога обращается только к БД; RabbitMQ/Telegram в HTTP-тестах не нужны.
    monkeypatch.setattr(api.app.state, "database", database, raising=False)
    async with AsyncClient(transport=ASGITransport(app=api.app), base_url="http://test") as client:
        yield client


async def test_catalog_projects_real_photos_extraction_and_effective_price(
    catalog_client, post_service, database, channel, make_photo_message, make_message,
):
    photo_id = 9007199254740995
    await post_service.save(Post.from_messages([
        make_photo_message(1, text="Куртка 100 €", grouped_id=123, photo_id=photo_id),
        make_photo_message(2, text="", grouped_id=123),
    ], channel))
    [stored] = await post_service.list_posts()
    async with database.transaction() as session:
        row = await session.get(StoredPost, stored.id)
        row.data = {
            **ProductExtraction(
                classification="product", title="Зелёная куртка", description="Свободный крой",
                size="L", price={"kind": "fixed", "amount_minor": "9900", "currency": "EUR"},
            ).model_dump(mode="json"),
            "processing": {**row.data["processing"], "status": "done"},
        }
        photo = await session.get(MessagePhoto, (stored.channel_id, 1, photo_id))
        photo.url = "https://photos.example.com/jacket.jpg"
    for message in [
        make_message(3, "Теперь 80 €", date=channel.date + timedelta(hours=1),
                     reply_to=types.MessageReplyHeader(reply_to_msg_id=2)),
        make_message(4, "На всё скидка 10%", date=channel.date + timedelta(hours=2)),
    ]:
        await post_service.save(Post.from_messages([message], channel))

    response = await catalog_client.get("/api/v1/products")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["next_cursor"] is None
    [product] = body["items"]
    assert product["id"] == str(stored.id)
    assert product["title"] == "Зелёная куртка"
    assert product["description"] == "Свободный крой" and product["size"] == "L"
    assert product["price"]["amount_minor"] == "7200"
    assert product["original_price"]["amount_minor"] == "10000"
    assert product["photos"][0] == {
        "photo_id": str(photo_id), "message_id": 1, "url": "https://photos.example.com/jacket.jpg",
    }
    assert product["photos"][1]["url"] is None
    assert product["channel"] == {
        "id": str(stored.channel_id), "title": channel.title, "username": channel.username,
    }
    assert product["source_url"] == "https://t.me/market_test/1"
    assert "processing" not in response.text and "source_text" not in product
    detail = await catalog_client.get(f"/api/v1/products/{stored.id}")
    assert detail.status_code == 200
    assert detail.json() == {**product, "source_text": "Куртка 100 €"}
    channels = await catalog_client.get("/api/v1/channels")
    assert channels.json() == [product["channel"]]


async def test_unparsed_post_is_visible_and_unknown_price_is_not_invented(
    catalog_client, post_service, channel, make_photo_message,
):
    await post_service.save(Post.from_messages([
        make_photo_message(text="Куртка\nЦена 2500"),
    ], channel))
    [product] = (await catalog_client.get("/api/v1/products")).json()["items"]
    assert product["title"] == "Куртка"
    assert product["size"] is None and product["description"] is None
    assert product["price"]["kind"] == "unknown"
    assert product["original_price"] is None


@pytest.mark.parametrize(("raw", "amount", "alternatives"), [
    ("65ОО Р", "650000", []),
    ("5.600₽/200BYN", "560000", [{"amount_minor": "20000", "currency": "BYN"}]),
    ("8.400₽/300BYN", "840000", [{"amount_minor": "30000", "currency": "BYN"}]),
])
async def test_catalog_returns_normalized_channel_price_formats(
    catalog_client, post_service, channel, make_photo_message, raw, amount, alternatives,
):
    await post_service.save(Post.from_messages([
        make_photo_message(text=f"Вещь\nЦена: {raw}"),
    ], channel))
    [product] = (await catalog_client.get("/api/v1/products")).json()["items"]
    assert product["price"] == {
        "kind": "fixed", "amount_minor": amount, "currency": "RUB", "raw": raw,
        "alternatives": alternatives,
    }
    detail = (await catalog_client.get(f"/api/v1/products/{product['id']}")).json()
    assert detail["price"] == product["price"]


async def test_catalog_exposes_discount_in_secondary_currency(
    catalog_client, post_service, channel, make_photo_message, make_message,
):
    await post_service.save(Post.from_messages([
        make_photo_message(text="Шуба 5.600₽/200BYN"),
    ], channel))
    await post_service.save(Post.from_messages([
        make_message(2, "На всё скидка 20 BYN", date=channel.date + timedelta(hours=1)),
    ], channel))
    [product] = (await catalog_client.get("/api/v1/products")).json()["items"]
    assert product["price"]["amount_minor"] == product["original_price"]["amount_minor"] == "560000"
    assert product["price"]["alternatives"] == [{"amount_minor": "18000", "currency": "BYN"}]
    assert product["original_price"]["alternatives"] == [
        {"amount_minor": "20000", "currency": "BYN"},
    ]


async def test_search_normalizes_russian_and_filters_the_whole_catalog(
    catalog_client, post_service, channel_service, channel, make_photo_message,
):
    other = copy(channel)
    other.id += 1
    other.username = "other_channel"
    other.title = "Другой канал"
    await channel_service.register(utils.get_peer_id(other), other.title, other.username)
    for index in range(1, 5):
        await post_service.save(Post.from_messages([
            make_photo_message(index, text="Зелёный ЖАКЕТ 2500 ₽"),
        ], channel))
    await post_service.save(Post.from_messages([
        make_photo_message(1, text="Зелёный жакет 5000 ₽", peer_id=types.PeerChannel(other.id)),
    ], other))
    response = await catalog_client.get("/api/v1/products", params={
        "q": "  ЗЕЛЕНЫЙ   жакет  ", "channel_id": utils.get_peer_id(channel), "limit": 2,
    })
    assert response.status_code == 200
    first = response.json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    second = (await catalog_client.get("/api/v1/products", params={
        "q": "зеленый жакет", "channel_id": utils.get_peer_id(channel), "limit": 2,
        "cursor": first["next_cursor"],
    })).json()
    assert len(second["items"]) == 2 and second["next_cursor"] is None
    combined = first["items"] + second["items"]
    assert len({item["id"] for item in combined}) == 4
    assert {item["channel"]["id"] for item in combined} == {str(utils.get_peer_id(channel))}
    for literal in ("%", "_", "несуществующее"):
        result = await catalog_client.get("/api/v1/products", params={"q": literal})
        assert result.json() == {"items": [], "next_cursor": None}


async def test_cursor_uses_original_date_and_survives_edits_and_new_posts(
    catalog_client, post_service, channel, make_photo_message,
):
    for index in range(1, 5):
        await post_service.save(Post.from_messages([
            make_photo_message(index, date=channel.date + timedelta(hours=index // 4)),
        ], channel))
    original = (await catalog_client.get("/api/v1/products")).json()["items"]
    first = (await catalog_client.get("/api/v1/products?limit=2")).json()
    assert first["items"] == original[:2]
    oldest_id = int(original[-1]["source_url"].rsplit("/", 1)[1])
    await post_service.capture(snapshot(make_photo_message(
        oldest_id, text="Куртка после правки 2500 ₽", edit_date=channel.date + timedelta(days=1),
    ), channel, origin="live_edit", pts=100))
    await post_service.save(Post.from_messages([
        make_photo_message(5, date=channel.date + timedelta(days=2)),
    ], channel))
    second = (await catalog_client.get("/api/v1/products", params={
        "limit": 2, "cursor": first["next_cursor"],
    })).json()
    assert [item["id"] for item in second["items"]] == [item["id"] for item in original[2:]]
    assert second["next_cursor"] is None
    assert second["items"][-1]["published_at"] == original[-1]["published_at"]
    refreshed = (await catalog_client.get("/api/v1/products")).json()["items"]
    assert [item["id"] for item in refreshed[1:]] == [item["id"] for item in original]
    assert (await catalog_client.get("/api/v1/products", params={
        "q": "другой поиск", "cursor": first["next_cursor"],
    })).status_code == 422


async def test_numbered_cards_have_own_photos_and_do_not_match_siblings(
    catalog_client, post_service, channel, make_photo_message,
):
    await post_service.save(Post.from_messages([
        make_photo_message(index, grouped_id=123,
                           text="1) Куртка 100 €\n2) Брюки 60 €" if index == 1 else "")
        for index in range(1, 5)
    ], channel))
    parent = await post_service.get_for_message(utils.get_peer_id(channel), 1)
    products = (await catalog_client.get("/api/v1/products")).json()["items"]
    assert len(products) == 2 and str(parent.id) not in {item["id"] for item in products}
    assert (await catalog_client.get(f"/api/v1/products/{parent.id}")).status_code == 404
    [trousers] = (await catalog_client.get("/api/v1/products?q=БРЮКИ")).json()["items"]
    assert [photo["photo_id"] for photo in trousers["photos"]] == ["103", "104"]
    assert trousers["price"]["amount_minor"] == "6000"
    await post_service.capture(snapshot(make_photo_message(
        1, grouped_id=123, text="1) Куртка 100 €\n1) Брюки 60 €",
        edit_date=channel.date + timedelta(hours=1),
    ), channel, origin="live_edit", pts=20))
    assert (await catalog_client.get("/api/v1/products")).json()["items"] == []
    assert (await catalog_client.get(f"/api/v1/products/{trousers['id']}")).status_code == 404


@pytest.mark.parametrize("state", ["deleted", "non_product", "multiple_products", "uncertain"])
async def test_unavailable_products_are_excluded_everywhere(
    catalog_client, post_service, database, channel, make_photo_message, state,
):
    await post_service.save(Post.from_messages([make_photo_message()], channel))
    [product] = (await catalog_client.get("/api/v1/products")).json()["items"]
    if state == "deleted":
        await post_service.capture(deletion(utils.get_peer_id(channel), 1,
                                            origin="live_delete", pts=10))
    else:
        async with database.transaction() as session:
            row = await session.get(StoredPost, UUID(product["id"]))
            row.data = {**row.data, "classification": state,
                        "processing": {**row.data["processing"], "status": "done"}}
    assert (await catalog_client.get("/api/v1/products")).json()["items"] == []
    assert (await catalog_client.get("/api/v1/channels")).json() == []
    assert (await catalog_client.get(f"/api/v1/products/{product['id']}")).status_code == 404
    assert (await catalog_client.get(f"/api/v1/products/{uuid4()}")).status_code == 404


@pytest.mark.parametrize("params", [
    {"limit": 0}, {"limit": 51}, {"q": "a" * 201}, {"cursor": "%%%"},
    {"cursor": "eyJpZCI6MX0"}, {"channel_id": "not-an-id"}, {"channel_id": str(2**63)},
])
async def test_catalog_rejects_invalid_queries(catalog_client, params):
    assert (await catalog_client.get("/api/v1/products", params=params)).status_code == 422
