import asyncio
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon.tl import types as tl
from telethon.tl.patched import Message as TelegramMessage
from telethon.utils import get_peer_id

from alembic import command
from worker import observer, preview_storage
from worker.api import app
from worker.database.models import (
    Category,
    Channel,
    Message,
    Post,
    PriceEvent,
    Publication,
    PublicationPhoto,
)
from worker.repositories.channel_repo import ChannelRepository
from worker.repositories.publication_repo import PublicationRepository
from worker.schemas.analysis import (
    CategorizedClothDescription,
    ClothDescription,
    ImageAnalysis,
    Price,
    Sale,
    TextTypeClassification,
)
from worker.schemas.catalog import (
    ACTIVE_PREVIEW_ROUTE,
    JPEG_START,
    PREVIEW_CHANNELS_ROUTE,
    PREVIEW_DETAIL_ROUTE,
    PREVIEW_ROUTE,
    SOLD_PREVIEW_ROUTE,
    preview_photo_path,
)
from worker.schemas.image import ImageSnap, StoredPhoto
from worker.schemas.messages import MessageSnap
from worker.schemas.storefront import PRODUCTS_ROUTE
from worker.scripts import backfill_price_events
from worker.services import pricing
from worker.services.pricing import PricingAnalysis, make_event
from worker.services.publication_service import PublicationService
from worker.services.telegram_client_service import ChannelMessages
from worker.storefront import app as storefront_app

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv("RUN_POSTGRES_TESTS") != "1",
        reason="Set RUN_POSTGRES_TESTS=1 for the disposable PostgreSQL integration tests",
    ),
]

NOW = datetime.now(UTC).replace(microsecond=0)
FIRST = NOW - timedelta(days=3)


@pytest.fixture(scope="module")
def database_url():
    if os.geteuid() == 0 or not all(
        shutil.which(tool) for tool in ("initdb", "pg_ctl")
    ):
        pytest.skip("Local PostgreSQL binaries and a non-root user are required")

    def run(*args):
        subprocess.run(args, check=True, capture_output=True, text=True, timeout=30)

    temp_base = Path("/tmp/opencode")
    with TemporaryDirectory(
        prefix="tg-catalog-", dir=temp_base if temp_base.is_dir() else None
    ) as tmp:
        data = f"{tmp}/data"
        ctl = ("pg_ctl", "--pgdata", data)
        port = 55447
        run(
            "initdb",
            "--pgdata",
            data,
            "--username",
            "catalog_test",
            "--auth=trust",
            "--encoding=UTF8",
            "--locale=C.UTF-8",
            "--nosync",
        )
        run(
            *ctl,
            "--log",
            f"{tmp}/postgres.log",
            "--options",
            f"-k {tmp} -c listen_addresses= -p {port} -c fsync=off",
            "--wait",
            "start",
        )
        try:
            url = f"postgresql+asyncpg://catalog_test@/postgres?host={tmp}&port={port}"
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    "worker.settings.DatabaseSettings.from_env",
                    lambda: SimpleNamespace(database_url=url),
                )
                # Apply migrations without letting Alembic reconfigure pytest's loggers.
                config = Config()
                config.set_main_option(
                    "script_location",
                    str(Path(__file__).resolve().parents[1] / "alembic"),
                )
                command.upgrade(config, "head")
                command.check(config)
            yield url
        finally:
            run(*ctl, "--wait", "--mode=fast", "stop")


@pytest_asyncio.fixture
async def db(database_url, monkeypatch):
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setitem(
        sys.modules,
        "worker.db",
        SimpleNamespace(get_db=sessions.begin, AsyncSessionLocal=sessions),
    )
    try:
        yield sessions.begin
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def http(monkeypatch):
    settings = SimpleNamespace(
        CATALOG_CHANNEL_IDS=[], S3_PUBLIC_BASE_URL="https://photos.invalid/catalog/"
    )
    monkeypatch.setattr("worker.api.catalog_settings", lambda: settings)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://catalog.test"
    ) as client:
        yield client, settings


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def storefront_database_url(database_url):
    role_sql = Path(__file__).resolve().parents[1] / "docs" / "storefront-reader.sql"
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            for statement in role_sql.read_text().strip().rstrip(";").split(";"):
                await connection.execute(text(statement))
    finally:
        await engine.dispose()
    return make_url(database_url).set(username="storefront_reader")


@pytest_asyncio.fixture
async def storefront(storefront_database_url, monkeypatch):
    settings = SimpleNamespace(CATALOG_CHANNEL_IDS=[], S3_PUBLIC_BASE_URL="")
    monkeypatch.setattr("worker.storefront.configure_logging", lambda _: None)
    monkeypatch.setattr("worker.storefront.catalog_settings", lambda: settings)
    monkeypatch.setattr(
        "worker.storefront.StorefrontDatabaseSettings.from_env",
        lambda: SimpleNamespace(database_url=storefront_database_url),
    )
    async with storefront_app.router.lifespan_context(storefront_app):
        async with storefront_app.state.sessions() as reader:
            assert await reader.scalar(text("SHOW transaction_read_only")) == "on"
            assert not await reader.scalar(
                text("SELECT has_table_privilege('posts', 'UPDATE')")
            )
            assert not await reader.scalar(
                text("SELECT has_column_privilege('messages', 'text', 'SELECT')")
            )
            assert await reader.scalar(
                text("SELECT has_column_privilege('posts', 'description', 'SELECT')")
            )
            for column in ("price_amount", "price_currency"):
                assert await reader.scalar(
                    text("SELECT has_column_privilege('posts', :column, 'SELECT')"),
                    {"column": column},
                )
            assert not await reader.scalar(
                text("SELECT has_table_privilege('posts', 'SELECT')")
            )
        async with AsyncClient(
            transport=ASGITransport(storefront_app, client=("203.0.113.10", 12345)),
            base_url="https://storefront.test",
        ) as client:
            yield client, settings


def card(name, price, *, brand="Test", size="M"):
    return ClothDescription(
        name=name,
        brand=brand,
        price=price,
        size=[size],
        measures=None,
        description="В хорошем состоянии",
        sailer="@demo_contact",
    )


async def test_catalog_health_reads_the_migrated_database(db, http):
    client, _settings = http
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_public_storefront_visibility_filters_prices_actions_and_current_photos(
    db, storefront, monkeypatch
):
    api, settings = storefront
    shop = Channel(
        id=-1000000000201, username="public_shop", title="Public", live_enabled=True
    )
    hidden = Channel(
        id=-1000000000202, username="hidden_shop", title="Hidden", live_enabled=True
    )
    inactive = Channel(
        id=-1000000000203,
        username="left_shop",
        title="Left",
        live_enabled=True,
        is_active=False,
    )
    joined = Channel(id=-1000000000204, username="joined_shop", title="Joined")
    without_link = Channel(
        id=-1000000000205, username="", title="No public link", live_enabled=True
    )
    coat = card("Тёмная куртка", "4 500 ₽", brand="Acme", size="42").model_copy(
        update={
            "description": "Плотный хлопок.\nПодкладка без дефектов.",
            "measures": "Длина 74 см\nРукав 61 см",
        }
    )
    trousers = card("Брюки", "€80", brand="Step", size="32").model_copy(
        update={
            "sailer": "@one или @two",
            "description": "Ссылка: telegram.me/other_seller",
        }
    )
    redacted = card("Товар @raw_marker", "3000", brand="@raw_marker").model_copy(
        update={
            "sailer": "@raw_marker",
            "description": "Купить у @raw_marker",
            "measures": "Пишите @raw_marker",
            "size": ["S", "+79991112233"],
        }
    )
    async with db() as session:
        session.add_all(
            [
                shop,
                hidden,
                inactive,
                joined,
                without_link,
                Category(id=731, name="Куртки"),
                Category(id=732, name="Брюки"),
                Category(id=733, name="Не публикуем"),
            ]
        )
        service = PublicationService(session)
        album = await service.save(
            [
                snap(shop, n, "private_source_marker" if n == 40 else None)
                for n in range(40, 44)
            ],
            "multiple_clothes",
            cards=[coat, trousers],
            category_ids={1: 731, 2: 732},
            photos=[
                StoredPhoto(n, 100 + n, f"secret-object/{n}.jpg", lot)
                for n, lot in zip(
                    range(40, 44),
                    (1, 2, 1, None),
                    strict=True,
                )
            ],
        )
        assert album is not None
        for channel, item, kind in (
            (shop, card("Sold", "150 ₽", brand="SoldOnly", size="70"), 733),
            (
                shop,
                card("Escape", "120 ₽", brand="<b>Example</b> & Co").model_copy(
                    update={"description": "<b>Хлопок</b> & лён"}
                ),
                731,
            ),
            (hidden, card("Hidden", "100 ₽", brand="HiddenOnly", size="55"), 733),
            (inactive, card("Inactive", "100 ₽"), 733),
            (joined, card("Joined", "100 ₽"), 733),
            (without_link, redacted, 732),
        ):
            msg = 44 if item.name == "Sold" else 45
            await service.save(
                [snap(channel, msg, "source", date=FIRST + timedelta(minutes=1))],
                "cloth_description",
                cards=[item],
                category_ids={1: kind},
                photos=[],
            )
        await service.save(
            [snap(shop, 46, "Продано", reply=44)], "sold", cards=[], photos=[]
        )
        for n, analysis, message, kind in (
            (47, Price(value="3\u202f100 ₽", kind="absolute"), "3\u202f100 ₽", "price"),
            (
                48,
                Sale(value="-10%", is_all=True, date_start=None, date_end=None),
                "Скидка 10 процентов",
                "sale",
            ),
        ):
            reply = 40 if n == 47 else None
            # Replies to multi-lot sources are deliberately ambiguous; bind this fixture explicitly to the coat.
            event = make_event(
                analysis, message, shop, n, reply_ids=(reply,) if reply else ()
            )
            assert event is not None
            await service.save(
                [
                    snap(
                        shop, n, message, date=FIRST + timedelta(minutes=n), reply=reply
                    )
                ],
                kind,
                cards=[],
                photos=[],
                pricing=PricingAnalysis(event),
            )
        ids = dict(
            (
                await session.execute(
                    select(Post.name, Post.id)
                    .join(
                        Publication,
                        Publication.id == Post.publication_id,
                    )
                    .where(
                        Publication.channel_id.in_(
                            (
                                shop.id,
                                hidden.id,
                                inactive.id,
                                joined.id,
                                without_link.id,
                            )
                        )
                    )
                )
            ).all()
        )
        await session.execute(
            update(PriceEvent)
            .where(
                PriceEvent.kind == "absolute",
                PriceEvent.source_publication_id.in_(
                    select(Publication.id).where(Publication.channel_id == shop.id)
                ),
            )
            .values(post_id=ids[coat.name])
        )

    assert (await api.get("/healthz")).status_code == 204
    assert (await api.get(PRODUCTS_ROUTE)).json() == {"items": [], "next_offset": None}
    assert (await api.get("/api/v1/filters")).json() == {
        "categories": [],
        "brands": [],
        "has_unbranded": False,
    }
    settings.CATALOG_CHANNEL_IDS = [shop.id, inactive.id, joined.id, without_link.id]

    async def page(**params):
        response = await api.get(PRODUCTS_ROUTE, params=params)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        for marker in ("private_", "raw_marker", "demo_contact", "secret-object"):
            assert marker not in response.text
        return response.json()

    def item_ids(rows):
        return [UUID(row["id"]) for row in rows["items"]]

    assert set(item_ids(await page())) == {
        ids[name] for name in (coat.name, trousers.name, redacted.name, "Escape")
    }
    first = await page(limit=1)
    second = await page(limit=1, offset=first["next_offset"])
    assert first["next_offset"] == 1 and item_ids(first) != item_ids(second)
    assert (await page(offset=3))["next_offset"] is None
    assert all("description" not in item for item in (await page())["items"])
    assert item_ids(
        await page(
            q="42 ТЕМНАЯ / ＡＣＭＥ",
            category_id=731,
            brand="aCmE",
            size="42",
            min_price=3100,
            max_price=3100,
            sort="price_desc",
            currency="RUB",
        )
    ) == [ids[coat.name]]
    assert item_ids(await page(currency="RUB", sort="price_asc")) == [
        ids["Escape"],
        ids[coat.name],
    ]
    assert item_ids(await page(currency="EUR", sort="price_asc")) == [
        ids[trousers.name]
    ]
    for query in (
        "подкладка",
        "private_source_marker",
        "raw_marker",
        "?!",
    ):
        assert item_ids(await page(q=query)) == []
    filters = (await api.get("/api/v1/filters")).json()
    assert filters == {
        "categories": [
            {
                "id": 732,
                "name": "Брюки",
                "parent_id": None,
                "sizes": ["32", "S"],
                "brands": ["Step"],
                "has_unbranded": False,
            },
            {
                "id": 731,
                "name": "Куртки",
                "parent_id": None,
                "sizes": ["42", "M"],
                "brands": ["<b>Example</b> & Co", "Acme"],
                "has_unbranded": False,
            },
        ],
        "brands": ["<b>Example</b> & Co", "Acme", "Step"],
        "has_unbranded": False,
    }

    def detail_url(name):
        return f"{PRODUCTS_ROUTE}/{ids[name]}"

    for name in ("Hidden", "Inactive", "Joined", "Sold"):
        assert (await api.get(detail_url(name))).status_code == 404
        assert (await api.get(f"/products/{ids[name]}")).status_code == 404

    detail = await api.get(detail_url(coat.name))
    assert detail.status_code == 200
    data = detail.json()
    assert (
        data["name"] == coat.name
        and data["description"] == coat.description
        and data["measures"] == coat.measures
        and data["can_contact"]
        and data["can_open_source"]
    )
    assert data["card"]["price_value"] == {"amount": 3100, "currency": "RUB"}
    assert data["card"]["price"] == "3\u00a0100\u00a0₽"
    assert data["card"]["sales"] == ["-10%"]
    preview, other = data["photos"]
    cover = preview + "?size=cover"
    assert cover == data["card"]["cover"]
    assert (await page(brand="Acme"))["items"][0]["cover"] == cover
    assert set(data["card"]) == {
        "id",
        "brand",
        "category",
        "price",
        "price_value",
        "price_change",
        "size",
        "sales",
        "cover",
    }
    assert set(data) == {
        "card",
        "name",
        "description",
        "measures",
        "photos",
        "can_contact",
        "can_open_source",
    }
    for marker in ("private_", "demo_contact", "secret-object", "t.me"):
        assert marker not in detail.text
    trousers_detail = (await api.get(detail_url(trousers.name))).json()
    assert trousers_detail["description"] is None
    assert trousers_detail["card"]["price_value"] == {"amount": 80, "currency": "EUR"}
    assert trousers_detail["card"]["price"] == "80\u00a0€"
    assert not trousers_detail["can_contact"] and trousers_detail["can_open_source"]
    redacted_detail = (await api.get(detail_url(redacted.name))).json()
    assert (
        redacted_detail["name"] is None
        and redacted_detail["description"] is None
        and redacted_detail["measures"] is None
        and redacted_detail["card"]["brand"] is None
    )
    assert (
        redacted_detail["card"]["size"] == ["S"]
        and redacted_detail["card"]["price"] == "3000"
        and redacted_detail["card"]["price_value"] is None
    )
    assert not redacted_detail["can_contact"] and not redacted_detail["can_open_source"]
    markup = await api.get(
        f"/products/{ids[coat.name]}?q=куртка&size=42&unrelated=value"
    )
    assert (
        markup.status_code == 200
        and "<h1>Куртки</h1>" in markup.text
        and "<title>Куртки</title>" in markup.text
        and coat.name not in markup.text
        and "<span>Бренд</span> <strong>Acme</strong>" in markup.text
        and "<h2>Описание</h2>" in markup.text
        and "Плотный хлопок.\nПодкладка без дефектов." in markup.text
        and '<p class="product-price">3\u00a0100\u00a0₽</p>' in markup.text
        and "Замеры" in markup.text
        and "Длина 74 см" in markup.text
    )
    for action in ("seller", "channel"):
        assert f'href="{detail_url(coat.name)}/telegram/{action}"' in markup.text
    assert preview in markup.text and "unrelated=value" not in markup.text
    assert 'id="product-startup">' in markup.text
    assert 'class="photo-expand"' not in markup.text
    assert f'href="{preview}?size=original"' in markup.text
    public_trousers = (await api.get(f"/products/{ids[trousers.name]}")).text
    assert "Написать продавцу" not in public_trousers
    assert "Посмотреть в канале" in public_trousers
    assert "<h2>Описание</h2>" not in public_trousers
    escaped = (await api.get(f"/products/{ids['Escape']}")).text
    assert (
        'id="product-startup" hidden' in escaped
        and "&lt;b&gt;Example&lt;/b&gt; &amp; Co" in escaped
        and "<b>Example</b>" not in escaped
        and "&lt;b&gt;Хлопок&lt;/b&gt; &amp; лён" in escaped
        and "<b>Хлопок</b>" not in escaped
    )

    seller_url = detail_url(coat.name) + "/telegram/seller"
    link_header = "X-Storefront-Telegram-Link"
    telegram = await api.get(seller_url)
    assert telegram.status_code == 303
    assert urlsplit(telegram.headers["Location"]).path == "/demo_contact"
    native = await api.get(seller_url, headers={link_header: "1"})
    assert native.status_code == 204
    assert native.headers[link_header] == telegram.headers["Location"]
    assert (
        await api.get(detail_url(trousers.name) + "/telegram/seller")
    ).status_code == 404
    assert (
        await api.get(detail_url(redacted.name) + "/telegram/channel")
    ).status_code == 404

    jpeg = JPEG_START + b"public fixture"
    reader = Mock(return_value=jpeg)
    monkeypatch.setattr("worker.storefront.read_storefront_photo", reader)
    cached = preview_storage._PhotoCache()
    monkeypatch.setattr(preview_storage, "_STOREFRONT_COVERS", cached)
    pictured = await api.get(cover)
    assert pictured.content == jpeg and pictured.headers["Cache-Control"] == "no-store"
    cached.put(("secret-object/40.jpg", "cover"), jpeg)
    assert (await api.get(cover)).content == jpeg
    assert (await api.get(preview)).content == jpeg
    assert (await api.get(other, params={"size": "original"})).headers[
        "Content-Type"
    ] == "image/jpeg"
    assert (
        await api.get(cover.replace(str(ids[coat.name]), str(ids[trousers.name])))
    ).status_code == 404
    unassigned = other.rsplit("/", 2)[0] + "/4/" + other.rsplit("/", 1)[1]
    assert (await api.get(unassigned)).status_code == 404
    async with db() as session:
        await session.execute(
            update(Message)
            .where(Message.publication_id == album, Message.id == 40)
            .values(deleted=True)
        )
        await session.execute(
            update(PublicationPhoto)
            .where(
                PublicationPhoto.publication_id == album,
                PublicationPhoto.position == 3,
            )
            .values(s3_key="secret-object/replaced.jpg")
        )
    for url in (cover, preview, other):
        assert (await api.get(url)).status_code == 404
    fresh = (await api.get(detail_url(coat.name))).json()
    (replacement,) = fresh["photos"]
    new_cover = fresh["card"]["cover"]
    assert replacement != other and new_cover == replacement + "?size=cover"
    cached.put(("secret-object/replaced.jpg", "cover"), jpeg)
    assert (await api.get(new_cover)).content == jpeg
    assert (await api.get(detail_url(coat.name) + "/telegram/channel")).headers[
        "Location"
    ] == "https://t.me/public_shop/41"

    async with db() as session:
        await session.execute(
            update(Message)
            .where(Message.channel_id == shop.id, Message.id == 47)
            .values(deleted=True)
        )
    assert (await api.get(detail_url(coat.name))).json()["card"]["price_value"] == {
        "amount": 4500,
        "currency": "RUB",
    }
    settings.CATALOG_CHANNEL_IDS.remove(shop.id)
    assert (await api.get(replacement)).status_code == 404
    assert (await api.get(new_cover)).status_code == 404
    native = await api.get(seller_url, headers={link_header: "1"})
    assert native.status_code == 404 and link_header not in native.headers
    settings.CATALOG_CHANNEL_IDS.append(shop.id)
    async with db() as session:
        await session.execute(
            update(Post).where(Post.id == ids[coat.name]).values(active=False)
        )
    for url in (
        detail_url(coat.name),
        replacement,
        new_cover,
        seller_url,
    ):
        assert (await api.get(url)).status_code == 404
    assert [call.kwargs for call in reader.call_args_list] == [
        {"size": "cover"},
        {"size": "preview"},
        {"size": "original"},
    ]


async def test_storefront_category_branches_use_only_visible_lots(db, storefront, http):
    api, settings = storefront
    shop = Channel(
        id=-1000000000211,
        username="branch_shop",
        title="Branch shop",
        live_enabled=True,
    )
    hidden = Channel(
        id=-1000000000212,
        username="hidden_branch_shop",
        title="Hidden branch shop",
        live_enabled=True,
    )
    redacted = card("Шарф", "600 ₽", brand="Weave").model_copy(
        update={
            "sailer": "raw_fixture_handle",
            "size": ["Единый", "raw_fixture_handle"],
        }
    )
    async with db() as session:
        session.add_all(
            [
                shop,
                hidden,
                Category(id=8810, name="Одежда"),
                Category(id=8811, name="Верхняя одежда", parent_id=8810),
                Category(id=8812, name="Куртки", parent_id=8811),
                Category(id=8813, name="Пуховики", parent_id=8812),
                Category(id=8814, name="Брюки", parent_id=8810),
                Category(id=8815, name="Обувь"),
                Category(id=8816, name="Закрытая ветка"),
                Category(id=8817, name="Закрытый лист", parent_id=8816),
                Category(id=8818, name="Не публикуем", parent_id=8811),
                Category(id=8819, name="raw_fixture_handle", parent_id=8810),
                Category(id=8820, name="Шарфы", parent_id=8819),
                Category(id=8821, name="Пустая ветка", parent_id=8810),
            ]
        )
        service = PublicationService(session)
        lots = [
            (shop, 8811, card("Пальто", "4 000 ₽", brand="Hill", size="XL")),
            (shop, 8812, card("Тёмная куртка", "2 500 ₽", brand="Graphite", size="m")),
            (shop, 8813, card("Тёплая куртка", "3 000 ₽", brand="Slate", size="M")),
            (shop, 8813, card("Лёгкая куртка", "2 000 ₽", brand="Dune", size="L")),
            (shop, 8814, card("Брюки", "900 ₽", brand="Denim", size="32")),
            (shop, 8815, card("Кроссовки", "100 ₽", brand="Step", size="43")),
            (shop, 8815, card("Ботинки", "200 ₽", brand=" graphite ", size="41")),
            (shop, 8820, redacted),
            (hidden, 8817, card("Скрытые", "100 ₽", brand="Hidden", size="88")),
            (hidden, 8818, card("Недоступные", "100 ₽", brand="Private", size="99")),
            (hidden, 8811, card("Скрытое пальто", "100 ₽", brand="Step")),
            (shop, 8818, card("Продано", "100 ₽", brand="Sold", size="70")),
            (shop, 8812, card("Продана куртка", "100 ₽", brand="Denim")),
        ]
        for msg, (channel, kind, item) in enumerate(lots, start=80):
            publication = await service.save(
                [snap(channel, msg, "source")],
                "cloth_description",
                cards=[item],
                category_ids={1: kind},
                photos=[],
            )
            assert publication is not None
            if item.name in ("Продано", "Продана куртка"):
                await session.execute(
                    update(Post)
                    .where(Post.publication_id == publication)
                    .values(active=False)
                )

    settings.CATALOG_CHANNEL_IDS = [shop.id]
    response = await api.get("/api/v1/filters")
    assert response.status_code == 200 and "raw_fixture_handle" not in response.text
    filters = response.json()
    assert filters["brands"] == [
        "Denim",
        "Dune",
        "Graphite",
        "Hill",
        "Slate",
        "Step",
        "Weave",
    ]
    assert {
        category["id"]: (category["parent_id"], category["sizes"], category["brands"])
        for category in filters["categories"]
    } == {
        8810: (
            None,
            ["32", "L", "M", "XL", "Единый"],
            ["Denim", "Dune", "Graphite", "Hill", "Slate", "Weave"],
        ),
        8811: (8810, ["L", "M", "XL"], ["Dune", "Graphite", "Hill", "Slate"]),
        8812: (8811, ["L", "M"], ["Dune", "Graphite", "Slate"]),
        8813: (8812, ["L", "M"], ["Dune", "Slate"]),
        8814: (8810, ["32"], ["Denim"]),
        8815: (None, ["41", "43"], ["Graphite", "Step"]),
        8820: (8810, ["Единый"], ["Weave"]),
    }

    async def brands(category_id, **params):
        response = await api.get(
            PRODUCTS_ROUTE, params={"category_id": category_id, **params}
        )
        assert response.status_code == 200, response.text
        return [item["brand"] for item in response.json()["items"]]

    assert set(await brands(8810)) == {
        "Denim",
        "Dune",
        "Graphite",
        "Hill",
        "Slate",
        "Weave",
    }
    assert await brands(8811, sort="price_asc", currency="RUB") == [
        "Dune",
        "Graphite",
        "Slate",
        "Hill",
    ]
    assert set(await brands(8812, q="куртка", size="M")) == {"Graphite", "Slate"}
    assert await brands(
        8813,
        q="куртка",
        brand="slate",
        size="m",
        currency="RUB",
        min_price=2500,
        max_price=3500,
    ) == ["Slate"]
    assert await brands(8814, size="L") == []
    assert await brands(8811, brand="Step") == []
    assert await brands(8812, brand="Denim") == []
    for category_id in (8816, 8818, 8821, 2**31 - 1):
        assert await brands(category_id) == []

    operator, operator_settings = http
    operator_settings.CATALOG_CHANNEL_IDS = [shop.id]
    exact = await operator.get(PRODUCTS_ROUTE, params={"category_id": 8811})
    assert exact.status_code == 200, exact.text
    assert [item["brand"] for item in exact.json()["items"]] == ["Hill"]

    settings.CATALOG_CHANNEL_IDS = []
    assert await brands(8810) == []
    assert (await api.get("/api/v1/filters")).json() == {
        "categories": [],
        "brands": [],
        "has_unbranded": False,
    }


async def test_storefront_stores_prices_without_guessing_currency(db, storefront):
    api, settings = storefront
    shop = Channel(
        id=-1000000000232, username="typed_prices", title="Prices", live_enabled=True
    )
    settings.CATALOG_CHANNEL_IDS = [shop.id]
    known = {
        "2.990₽": ("2990", "RUB", "2 990 ₽"),
        "2990 руб.": ("2990", "RUB", "2 990 ₽"),
        "2 990 р.": ("2990", "RUB", "2 990 ₽"),
        "RUB\n2 990": ("2990", "RUB", "2 990 ₽"),
        "2.990,50 РУБЛЯ": ("2990.50", "RUB", "2 990,50 ₽"),
        "2\u202f990,05 RUB": ("2990.05", "RUB", "2 990,05 ₽"),
        "₽ 0": ("0", "RUB", "0 ₽"),
        "US$1,234.05": ("1234.05", "USD", "1 234,05 $"),
    }
    unknown = ("2990", "$50", "3 000 ₽ / 100 BYN", "от 100 ₽", "1.234.56 ₽")
    unsafe = "7 900 ₽ @raw_money"
    async with db() as session:
        session.add_all([shop, Category(id=8944, name="Обувь")])
        service = PublicationService(session)
        for message_id, raw in enumerate((*known, *unknown, unsafe), start=1):
            await service.save(
                [snap(shop, message_id, raw)],
                "cloth_description",
                cards=[card("Обувь", raw)],
                category_ids={1: 8944},
                photos=[],
            )
        stored = {
            raw: (str(post_id), amount, currency)
            for raw, post_id, amount, currency in await session.execute(
                select(Post.price, Post.id, Post.price_amount, Post.price_currency)
                .join(Publication)
                .where(Publication.channel_id == shop.id)
            )
        }

    response = await api.get(PRODUCTS_ROUTE, params={"limit": 24})
    assert response.status_code == 200 and "raw_money" not in response.text
    listed = {item["id"]: item for item in response.json()["items"]}
    for raw, (amount, currency, label) in known.items():
        post_id, stored_amount, stored_currency = stored[raw]
        assert (stored_amount, stored_currency) == (Decimal(amount), currency)
        assert listed[post_id]["price_value"] == {
            "amount": float(amount),
            "currency": currency,
        }
        assert listed[post_id]["price"].replace("\u00a0", " ") == label
    for raw in (*unknown, unsafe):
        post_id, *normalized = stored[raw]
        assert normalized == [None, None]
        assert listed[post_id]["price_value"] is None
        assert listed[post_id]["price"] == (None if raw == unsafe else raw)

    response = await api.get(
        PRODUCTS_ROUTE,
        params={"currency": "RUB", "sort": "price_asc", "min_price": "2990.01"},
    )
    assert response.status_code == 200
    assert [item["price_value"]["amount"] for item in response.json()["items"]] == [
        2990.05,
        2990.5,
    ]

    response = await api.get(
        PRODUCTS_ROUTE, params={"currency": "USD", "sort": "price_desc"}
    )
    assert response.status_code == 200
    assert [item["price_value"] for item in response.json()["items"]] == [
        {"amount": 1234.05, "currency": "USD"}
    ]


async def test_deleted_post_restores_previous_price_and_base_via_real_queries(
    db, http, storefront, monkeypatch
):
    api, settings = http
    buyer, buyer_settings = storefront
    channel = tl.Channel(42, "Shop", tl.ChatPhotoEmpty(), FIRST, username="shop")
    channel_id = get_peer_id(channel)
    settings.CATALOG_CHANNEL_IDS = [channel_id]
    buyer_settings.CATALOG_CHANNEL_IDS = [channel_id]
    peer = tl.InputPeerChannel(channel.id, 123)

    async with db() as session:
        session.add_all(
            [
                Channel(id=channel_id, title="Shop", username="shop"),
                Category(id=401, name="Кардиган"),
            ]
        )

    def msg(id_, text, *, at=FIRST, edited=None, reply=None):
        return TelegramMessage(
            id=id_,
            peer_id=tl.PeerChannel(channel.id),
            date=at,
            message=text,
            edit_date=edited,
            reply_to=tl.MessageReplyHeader(reply_to_msg_id=reply) if reply else None,
        )

    first_event_time = FIRST + timedelta(minutes=1)
    change = msg(11, "3 500 ₽", at=first_event_time, reply=10)
    latest = msg(12, "3 000 ₽", at=first_event_time, reply=10)
    messages = {10: msg(10, "Кардиган 4 500 ₽"), 11: change, 12: latest}

    async def history(_, *, reverse, offset_id, limit=None):
        for id_ in sorted(messages, reverse=not reverse):
            if (id_ > offset_id) if reverse else (id_ < offset_id):
                yield messages[id_]

    async def fetch(_, ids):
        return ChannelMessages(
            {i: messages[i] for i in ids if i in messages}, set(ids) - messages.keys()
        )

    async def classify(text):
        return TextTypeClassification(
            text_type="cloth_description" if text.startswith("Кардиган ") else "price"
        )

    async def parse_price(text, kind):
        assert kind == "price"
        return Price(value=text, kind="delta" if text.startswith("-") else "absolute")

    async def parse_listing(text, kind, *, categories):
        assert kind == "cloth_description"
        # An unrelated edit must not advance the base price even if extraction drifts.
        listing = card(
            "Кардиган",
            "500 ₽" if text.endswith("!") else text.removeprefix("Кардиган "),
        )
        if not categories:
            return listing
        assert 401 in {category.id for category in categories}
        return CategorizedClothDescription(**listing.model_dump(), category_id=401)

    monkeypatch.setattr(observer, "analyze_type", classify)
    monkeypatch.setattr(observer, "analyze_text", parse_listing)
    monkeypatch.setattr(pricing, "analyze_text", parse_price)
    telegram = Mock(
        get_input_entity=AsyncMock(return_value=peer),
        iter_messages=history,
        set_receive_updates=AsyncMock(),
        catch_up=AsyncMock(),
    )
    service = Mock(get_client=Mock(return_value=telegram), fetch_channel_messages=fetch)
    watcher = observer.Observer(service)

    async def update_(event):
        await watcher._on_update(event)
        task = watcher._channels[channel_id].task
        assert task is not None
        await asyncio.wait_for(task, timeout=3)

    async def shown():
        response = await api.get("/api/v1/products")
        assert response.status_code == 200
        (product,) = response.json()["items"]
        return product

    async def buyer_price(post_id):
        response = await buyer.get(f"{PRODUCTS_ROUTE}/{post_id}")
        assert response.status_code == 200
        public_card = response.json()["card"]
        return public_card["price_value"], public_card["price_change"]

    await watcher.start()
    try:
        await watcher.synchronize_channel(channel, from_message_id=10)
        product = await shown()
        assert (product["price"], product["base_price"]) == ("3 000 ₽", "4 500 ₽")
        post_id = product["id"]
        assert await buyer_price(post_id) == ({"amount": 3000, "currency": "RUB"}, None)

        messages[12] = msg(
            12,
            "2 900 ₽",
            at=first_event_time,
            edited=FIRST + timedelta(minutes=2),
            reply=10,
        )
        await update_(tl.UpdateEditChannelMessage(messages[12], 1, 1))
        assert (await shown())["price"] == "2 900 ₽"
        assert await buyer_price(post_id) == ({"amount": 2900, "currency": "RUB"}, None)
        # An unrelated source edit does not advance the listing's price timestamp.
        messages[10] = msg(10, "Кардиган 4 500 ₽!", edited=FIRST + timedelta(minutes=3))
        await update_(tl.UpdateEditChannelMessage(messages[10], 2, 1))
        current = await shown()
        assert (current["price"], current["base_price"]) == ("2 900 ₽", "4 500 ₽")

        del messages[12]
        await update_(tl.UpdateDeleteChannelMessages(channel.id, [12], 3, 1))
        assert (await shown())["price"] == "3 500 ₽"
        assert await buyer_price(post_id) == ({"amount": 3500, "currency": "RUB"}, None)
        async with db() as session:
            archived = await session.get(Message, (12, channel_id))
            assert (
                archived is not None and archived.deleted and archived.text == "2 900 ₽"
            )
            assert (
                await session.get(PriceEvent, archived.publication_id)
            ).value == "2 900 ₽"

        # A missed deletion is corrected by the existing manual reconciliation.
        del messages[11]
        await watcher.synchronize_channel(channel)
        assert (await shown())["price"] == "4 500 ₽"
        assert await buyer_price(post_id) == ({"amount": 4500, "currency": "RUB"}, None)

        messages[13] = msg(13, "$50", at=FIRST + timedelta(minutes=4), reply=10)
        await update_(tl.UpdateNewChannelMessage(messages[13], 4, 1))
        assert (await shown())["price"] == "$50"
        assert await buyer_price(post_id) == (None, None)
        rub_list = await buyer.get(PRODUCTS_ROUTE, params={"currency": "RUB"})
        assert rub_list.status_code == 200 and rub_list.json()["items"] == []

        messages[14] = msg(14, "-500 ₽", at=FIRST + timedelta(minutes=5), reply=10)
        await update_(tl.UpdateNewChannelMessage(messages[14], 5, 1))
        current = await shown()
        assert current["price"] is None and current["price_event"] == {
            "kind": "delta",
            "value": "-500 ₽",
        }
        assert await buyer_price(post_id) == (None, "-500 ₽")

        messages[10] = msg(10, "Кардиган 4 100 ₽", edited=FIRST + timedelta(minutes=6))
        await update_(tl.UpdateEditChannelMessage(messages[10], 6, 1))
        current = await shown()
        assert (current["id"], current["price"], current["base_price"]) == (
            product["id"],
            "4 100 ₽",
            "4 100 ₽",
        )
        assert current["price_event"] is None
        assert await buyer_price(post_id) == ({"amount": 4100, "currency": "RUB"}, None)
    finally:
        await watcher.stop()


def snap(channel, id_, text, *, date=FIRST, reply=None):
    return MessageSnap(
        id=id_,
        channel_id=channel.id,
        text=text,
        grouped_id=None,
        published_at=date,
        reply_to_message_id=reply,
    )


async def test_private_panel_shows_registered_channels_and_cards_without_allowlist(
    db, http, monkeypatch
):
    api, settings = http
    assert settings.CATALOG_CHANNEL_IDS == []
    monitored = Channel(
        id=-1000000000044, username="private_shop", title="Private Shop"
    )
    joined = Channel(id=-1000000000045, username="join_only", title="Join Only")
    async with db() as session:
        channels = ChannelRepository(session)
        for channel in (monitored, joined):
            await channels.upsert(channel.id, channel.title, channel.username)
        assert await channels.enable_live(monitored.id, 1)
        service = PublicationService(session)
        # Keep these fixtures ahead of older lots in the shared test database.
        for message_id, name in ((1, "Active lot"), (2, "Sold lot")):
            await service.save(
                [snap(monitored, message_id, "private_source_text", date=NOW)],
                "cloth_description",
                cards=[card(name, "2 000 ₽", brand="Sample")],
                photos=[
                    StoredPhoto(
                        message_id, 100 + message_id, f"fake/panel-{message_id}.jpg"
                    )
                ],
            )
        await service.save(
            [snap(monitored, 3, "Продано", date=NOW, reply=2)],
            "sold",
            cards=[],
            photos=[],
        )
        ids = dict(
            (
                await session.execute(
                    select(Post.name, Post.id)
                    .join(Publication, Post.publication_id == Publication.id)
                    .where(Publication.channel_id == monitored.id)
                )
            ).all()
        )

    monkeypatch.setenv("CATALOG_LOOPBACK_ONLY", "1")
    monkeypatch.setenv("CATALOG_PRIVATE_PREVIEW_PHOTOS", "1")
    jpeg = JPEG_START + b"private photo fixture"
    reader = Mock(return_value=jpeg)
    monkeypatch.setattr("worker.api.read_preview_photo", reader)
    asset = preview_photo_path(ids["Active lot"], 1)
    detail = PREVIEW_DETAIL_ROUTE.format(post_id=ids["Active lot"])
    selected = {"channel_id": monitored.id}

    async def channel_rows():
        response = await api.get(PREVIEW_CHANNELS_ROUTE)
        assert (
            response.status_code == 200
            and response.headers["Cache-Control"] == "no-store"
        )
        return {row["id"]: row for row in response.json()["items"]}

    async def item_ids(route, params=None):
        response = await api.get(route, params=params)
        assert response.status_code == 200
        assert (
            "private_source_text" not in response.text
            and "demo_contact" not in response.text
        )
        return [UUID(item["id"]) for item in response.json()["items"]]

    registered = await channel_rows()
    assert registered[monitored.id] == {
        "id": monitored.id,
        "title": monitored.title,
        "username": monitored.username,
        "live_enabled": True,
    }
    assert registered[joined.id]["live_enabled"] is False
    assert await item_ids(ACTIVE_PREVIEW_ROUTE, selected) == [ids["Active lot"]]
    assert ids["Active lot"] in await item_ids(ACTIVE_PREVIEW_ROUTE)
    assert await item_ids(SOLD_PREVIEW_ROUTE, selected) == [ids["Sold lot"]]
    assert await item_ids(ACTIVE_PREVIEW_ROUTE, {"channel_id": joined.id}) == []
    assert await item_ids(PREVIEW_ROUTE) == []
    assert await item_ids("/api/v1/products") == []
    assert (await api.get(f"/api/v1/products/{ids['Active lot']}")).status_code == 404
    assert (await api.get("/api/v1/categories")).json() == []
    for invalid_id in (0, -(2**63) - 1):
        assert (
            await api.get(ACTIVE_PREVIEW_ROUTE, params={"channel_id": invalid_id})
        ).status_code == 422

    card_response = await api.get(detail)
    assert card_response.status_code == 200 and card_response.json()["can_contact"]
    assert card_response.json()["card"]["photos"] == [{"position": 1, "url": asset}]
    seller = await api.get(f"{detail}/telegram/seller")
    assert (
        seller.status_code == 303
        and urlsplit(seller.headers["Location"]).path == "/demo_contact"
    )
    assert (await api.get(f"{detail}/telegram/channel")).headers[
        "Location"
    ] == "https://t.me/private_shop/1"
    assert (await api.get(asset)).content == jpeg

    async with db() as session:
        await ChannelRepository(session).disactivate_channel(monitored.id)

    assert monitored.id not in await channel_rows()
    assert await item_ids(ACTIVE_PREVIEW_ROUTE, selected) == []
    assert await item_ids(SOLD_PREVIEW_ROUTE, selected) == []
    for route in (
        detail,
        f"{detail}/telegram/seller",
        f"{detail}/telegram/channel",
        asset,
    ):
        assert (await api.get(route)).status_code == 404
    reader.assert_called_once_with("fake/panel-1.jpg", preview=False)


async def test_catalog_visibility_search_prices_sales_pagination_and_photos(db, http):
    api, settings = http
    shop = Channel(
        id=-1000000000051,
        username="demo",
        title="Demo",
        live_enabled=True,
        timezone="UTC",
    )
    hidden = Channel(
        id=-1000000000052,
        username="hidden",
        title="Hidden",
        live_enabled=True,
        timezone="UTC",
    )
    left = Channel(
        id=-1000000000053,
        username="left",
        title="Left",
        is_active=False,
        live_enabled=True,
        timezone="UTC",
    )
    joined = Channel(
        id=-1000000000054, username="joined", title="Joined", live_enabled=False
    )

    async with db() as session:
        session.add_all(
            [shop, hidden, left, joined, Category(id=511, name="Верхняя одежда")]
        )
        service = PublicationService(session)
        for channel, id_, item in [
            (shop, 1, card("Куртка", "4 500 ₽")),
            (shop, 2, card("Пальто", "3\u202f100 ₽", size="L")),
            (shop, 3, card("Ботинки", "€80")),
            (shop, 4, card("Кепка", "3 000 ₽ / 100 BYN")),
            (shop, 5, card("В архиве", "600 ₽")),
            (shop, 6, card("Сумка", "3000")),
            (hidden, 1, card("Не публикуем", "25 EUR")),
            (left, 1, card("Канал отключён", "900 ₽")),
            (joined, 1, card("Канал без синхронизации", "800 ₽")),
        ]:
            await service.save(
                [snap(channel, id_, item.name, date=FIRST + timedelta(minutes=id_))],
                "cloth_description",
                cards=[item],
                category_ids={1: 511},
                photos=[StoredPhoto(1, n, f"fake/{n} sample.jpg") for n in (2, 1)]
                if channel is shop and id_ == 1
                else [],
            )
        await session.execute(
            update(Post).where(Post.name == "В архиве").values(active=False)
        )

        for id_, value, scope, starts, ends, reply in [
            (10, "-20%", True, NOW.date() - timedelta(days=1), NOW.date(), None),
            (11, "-40%", True, None, NOW.date() - timedelta(days=2), None),
            (12, "-30%", True, NOW.date() + timedelta(days=1), None, None),
            (13, "-10%", False, None, None, 1),
            (14, "-60%", False, None, None, None),
        ]:
            text = "Скидка 20 процентов" if id_ == 10 else f"Скидка {value}"
            event = make_event(
                Sale(value=value, is_all=scope, date_start=starts, date_end=ends),
                text,
                shop,
                id_,
                reply_ids=(reply,) if reply else (),
            )
            assert event is not None
            await service.save(
                [snap(shop, id_, text, reply=reply)],
                "sale",
                cards=[],
                photos=[],
                pricing=PricingAnalysis(event),
            )

    assert (await api.get("/api/v1/products")).json()["items"] == []
    assert (await api.get("/api/v1/preview")).json()["items"] == []
    settings.CATALOG_CHANNEL_IDS = [shop.id, left.id, joined.id]

    async def items(params=None):
        response = await api.get("/api/v1/products", params=params)
        assert response.status_code == 200
        return response.json()["items"]

    products = await items()
    assert [row["name"] for row in products] == [
        "Сумка",
        "Кепка",
        "Ботинки",
        "Пальто",
        "Куртка",
    ]
    preview = (await api.get("/api/v1/preview")).json()["items"]
    assert [row["id"] for row in preview] == [row["id"] for row in products]
    assert all(not row.keys() & {"name", "seller", "source_url"} for row in preview)
    assert preview[-1]["category"] == "Верхняя одежда"
    products = await items(
        {
            "q": "КУРТКА test",
            "brand": "TEST",
            "channel": "@DEMO",
            "size": "m",
            "category_id": 511,
        }
    )
    (coat,) = products
    assert coat["price"] == "4 500 ₽" and coat["base_price"] == "4 500 ₽"
    assert [photo["url"] for photo in coat["photos"]] == [
        "https://photos.invalid/catalog/fake/2%20sample.jpg",
        "https://photos.invalid/catalog/fake/1%20sample.jpg",
    ]
    assert {sale["value"] for sale in coat["sales"]} == {"-20%", "-10%"}
    settings.CATALOG_CHANNEL_IDS.append(hidden.id)
    (other_channel_item,) = await items({"channel": hidden.username})
    assert other_channel_item["sales"] == []
    settings.CATALOG_CHANNEL_IDS.remove(hidden.id)
    assert coat["source_url"] == "https://t.me/demo/1"
    assert (await api.get(f"/api/v1/products/{coat['id']}")).json() == coat
    assert await items({"q": "%"}) == []
    assert [
        row["name"]
        for row in await items(
            {"currency": "RUB", "sort": "price_asc", "max_price": 5000}
        )
    ] == ["Пальто", "Куртка"]
    assert [
        row["name"] for row in await items({"currency": "EUR", "sort": "price_desc"})
    ] == ["Ботинки"]
    assert (
        len(await items({"on_sale": True})) == 5
        and await items({"on_sale": False}) == []
    )
    page = (await api.get("/api/v1/products?limit=1&offset=1&sort=oldest")).json()
    assert page["has_more"] and page["items"][0]["name"] == "Пальто"
    assert (await api.get("/api/v1/categories")).json() == [
        {"id": 511, "name": "Верхняя одежда", "parent_id": None}
    ]

    async with db() as session:
        await session.execute(
            update(Message)
            .where(Message.channel_id == shop.id, Message.id == 10)
            .values(deleted=True)
        )
    assert [row["name"] for row in await items({"on_sale": True})] == ["Куртка"]
    assert len(await items({"on_sale": False})) == 4


async def test_multi_lot_album_pins_cover_and_keeps_photo_owners_after_deletion(
    db, http, monkeypatch
):
    api, settings = http
    shop = Channel(
        id=-1000000000062, username="photos", title="Photos", live_enabled=True
    )
    settings.CATALOG_CHANNEL_IDS = [shop.id]
    items = [card(name, "1 000 ₽") for name in ("Куртка", "Рубашка", "Пальто", "Сумка")]
    messages = [snap(shop, i, "Лоты" if i == 30 else None) for i in range(30, 36)]
    photos = [
        StoredPhoto(i, i + 100, f"fake/{i}.jpg", lot_position)
        for i, lot_position in enumerate((2, 4, 2, 1, None, 4), start=30)
    ]
    async with db() as session:
        session.add(shop)
        await PublicationService(session).save(
            messages, "multiple_clothes", cards=items, photos=photos
        )

    async def products():
        response = await api.get("/api/v1/products")
        assert response.status_code == 200
        return {row["name"]: row for row in response.json()["items"]}

    def album_photos(rows):
        return {
            name: [
                (ph["position"], ph["url"].rsplit("/", 1)[-1]) for ph in row["photos"]
            ]
            for name, row in rows.items()
        }

    before = await products()
    assert album_photos(before) == {
        "Куртка": [(1, "30.jpg"), (4, "33.jpg")],
        "Рубашка": [(3, "32.jpg")],
        "Пальто": [],
        "Сумка": [(2, "31.jpg"), (6, "35.jpg")],
    }
    names = {row["id"]: name for name, row in before.items()}

    async def previews(*, panel=False):
        response = await api.get(
            ACTIVE_PREVIEW_ROUTE if panel else PREVIEW_ROUTE,
            params={"channel_id": shop.id} if panel else None,
        )
        assert response.status_code == 200
        return {names[row["id"]]: row for row in response.json()["items"]}

    assert album_photos(await previews()) == album_photos(before)

    jacket = UUID(before["Куртка"]["id"])
    detail = PREVIEW_DETAIL_ROUTE.format(post_id=jacket)
    original_cover = preview_photo_path(jacket, 1)
    monkeypatch.setenv("CATALOG_PRIVATE_PREVIEW_PHOTOS", "1")
    monkeypatch.delenv("CATALOG_LOOPBACK_ONLY", raising=False)
    assert (await api.get(original_cover)).status_code == 404
    assert (await api.get(detail)).status_code == 404
    assert (await api.get(f"{detail}/telegram/seller")).status_code == 404

    monkeypatch.setenv("CATALOG_LOOPBACK_ONLY", "1")
    jpeg = JPEG_START + b"demo"
    reader = Mock(return_value=jpeg)
    monkeypatch.setattr("worker.api.read_preview_photo", reader)
    public_base = settings.S3_PUBLIC_BASE_URL
    settings.S3_PUBLIC_BASE_URL = ""
    private = await previews(panel=True)
    assert private["Куртка"]["photos"] == [
        {"position": pos, "url": preview_photo_path(jacket, pos)} for pos in (1, 4)
    ]
    assert (await products())["Куртка"]["photos"] == []
    card_detail = await api.get(detail)
    assert card_detail.status_code == 200 and "demo_contact" not in card_detail.text
    card_json = card_detail.json()
    assert card_json["card"] == private["Куртка"]
    assert card_json["can_contact"] and card_json["can_open_source"]
    seller = await api.get(f"{detail}/telegram/seller")
    draft = urlsplit(seller.headers["Location"])
    assert seller.status_code == 303 and draft.path == "/demo_contact"
    assert parse_qs(draft.query)["text"][0].endswith("https://t.me/photos/30")
    settings.S3_PUBLIC_BASE_URL = public_base
    response = await api.get(original_cover)
    assert response.status_code == 200 and response.content == jpeg
    assert response.headers["Content-Type"] == "image/jpeg"
    assert response.headers["Cache-Control"] == "no-store"
    assert (await api.get(original_cover, params={"size": "preview"})).content == jpeg
    assert (await api.get(preview_photo_path(jacket, 2))).status_code == 404
    assert (await api.get(preview_photo_path(jacket, 5))).status_code == 404
    async with db() as session:
        await session.execute(
            update(Channel).where(Channel.id == shop.id).values(live_enabled=False)
        )
    assert (await api.get(original_cover)).status_code == 404
    assert (
        await api.get(original_cover, params={"size": "preview"})
    ).status_code == 404
    assert (await api.get(detail)).status_code == 404
    assert (await api.get(f"{detail}/telegram/channel")).status_code == 404
    async with db() as session:
        assert await ChannelRepository(session).enable_live(shop.id, 1)
    assert [call.kwargs for call in reader.call_args_list] == [
        {"preview": False},
        {"preview": True},
    ]

    # Compose's panel uses the private service hostname. A direct remote request does not.
    monkeypatch.setenv("CATALOG_TRUST_PANEL_HOST", "1")
    async with AsyncClient(
        transport=ASGITransport(app, client=("172.30.0.5", 12345)),
        base_url="http://api",
    ) as panel:
        assert (await panel.get(f"http://127.0.0.1{original_cover}")).status_code == 404
        assert (await panel.get(original_cover)).status_code == 200
    reader.assert_called_with("fake/30.jpg", preview=False)

    async with db() as session:
        saved = await PublicationRepository(session).find(shop.id, [30], None)
        assert saved is not None
        assert [photo.message_id for photo in saved.photos] == list(range(30, 36))
        assert saved.photos[4].post_id is None
        await PublicationService(session).revise(
            saved,
            messages[1:],
            {30},
            "multiple_clothes",
            cards=None,
            photos=[StoredPhoto(31, 131, "fake/31.jpg", 1), *photos[2:]],
        )

    after = await products()
    assert {name: row["id"] for name, row in after.items()} == {
        name: row["id"] for name, row in before.items()
    }
    assert album_photos(after) == {
        "Куртка": [(3, "33.jpg")],
        "Рубашка": [(2, "32.jpg")],
        "Пальто": [],
        "Сумка": [(1, "31.jpg"), (5, "35.jpg")],
    }
    assert (await api.get(original_cover)).status_code == 404
    remaining = preview_photo_path(jacket, 3)
    assert (await previews(panel=True))["Куртка"]["photos"] == [
        {"position": 3, "url": remaining}
    ]
    source = await api.get(f"{detail}/telegram/channel")
    assert (
        source.status_code == 303
        and source.headers["Location"] == "https://t.me/photos/31"
    )
    assert (await api.get(remaining)).status_code == 200
    reader.assert_called_with("fake/33.jpg", preview=False)
    async with db() as session:
        saved = await PublicationRepository(session).find(shop.id, [31], None)
        assert saved is not None
        await PublicationService(session).revise(
            saved,
            [],
            set(range(31, 36)),
            "multiple_clothes",
            cards=None,
            photos=None,
        )
    assert (await api.get(remaining)).status_code == 404
    assert (await api.get(detail)).status_code == 404
    assert (await api.get(f"{detail}/telegram/channel")).status_code == 404
    assert reader.call_count == 4


async def test_album_categories_use_text_then_owned_photos_and_only_write_new_lots(
    db, monkeypatch
):
    shop = Channel(id=-1000000000098, username="category_test", title="Category test")
    async with db() as session:
        session.add_all(
            [
                shop,
                Category(id=601, name="Верх"),
                Category(id=602, name="Зипка", parent_id=601),
                Category(id=603, name="Худи", parent_id=601),
                Category(id=604, name="Шапка"),
            ]
        )

    def extracted(name, price, category_id=None):
        return CategorizedClothDescription(
            **card(name, price).model_dump(), category_id=category_id
        )

    zip_hoodie = extracted("Худи", "4\u202f500 ₽", 602).model_copy(
        update={"measures": "Плечи 42.5 см"}
    )
    model, unknown = extracted("Модель A", "€80"), extracted("Верх", "900 ₽", 601)
    original_text = (
        "Худи на молнии — 4\u202f500 ₽\nМодель A — €80\nВерх — 900 ₽\n@demo_contact"
    )
    messages = [
        snap(shop, id_, original_text if id_ == 10 else None).model_copy(
            update={
                "grouped_id": 40,
                "images": [
                    tl.MessageMediaPhoto(
                        photo=tl.Photo(id_ + 100, 0, b"", FIRST, [], 1)
                    )
                ],
            }
        )
        for id_ in (10, 11, 12, 13)
    ]
    service = Mock(
        get_client=Mock(),
        download_image=AsyncMock(
            side_effect=lambda media: ImageSnap(b"test", "test", media.photo.id)
        ),
    )
    watcher = observer.Observer(service)
    monkeypatch.setattr(
        observer,
        "analyze_type",
        AsyncMock(return_value=TextTypeClassification(text_type="multiple_clothes")),
    )
    extract = AsyncMock(return_value=[zip_hoodie, model, unknown])
    assign = AsyncMock(return_value={3: 2, 4: 1})
    vision = AsyncMock(return_value=ImageAnalysis(clothes_type=603, image_numbers=[1]))
    upload = Mock(side_effect=lambda _, _channel, _message, id_: f"fake/{id_}.jpg")
    monkeypatch.setattr(observer, "analyze_text", extract)
    monkeypatch.setattr(observer, "match_album_photos", assign)
    monkeypatch.setattr(observer, "analyze_images", vision)
    monkeypatch.setitem(sys.modules, "worker.s3", SimpleNamespace(s3_put_image=upload))

    async def get_album() -> Publication:
        async with db() as session:
            saved = await PublicationRepository(session).find(shop.id, [10], 40)
            assert saved is not None
            return saved

    await watcher._persist_publication(
        shop.id, None, messages, set(), None, lambda: False
    )
    first = await get_album()
    assert [(lot.name, lot.kind) for lot in first.posts] == [
        ("Худи", 602),
        ("Модель A", 603),
    ]
    ids = {lot.name: lot.id for lot in first.posts}
    owners = [ids["Худи"], None, ids["Модель A"], ids["Худи"]]
    assert [photo.post_id for photo in first.photos] == owners
    (photos,) = vision.await_args.args
    assert [image.image_id for image in photos] == [112]
    extract_args = extract.await_args
    assert extract_args.args == (original_text, "multiple_clothes")
    categories = extract_args.kwargs["categories"]
    leaf_ids = {category.id for category in categories}
    assert {602, 603, 604} <= leaf_ids and 601 not in leaf_ids
    assert vision.await_args.kwargs["categories"] is categories

    hat = extracted("Шапка", "400 ₽", 604)
    revised_model = model.model_copy(update={"price": "€75", "category_id": 602})
    new_unknown = extracted("Модель B", "120 ₽")
    # The model order differs from source order, and both captures include unknown lots.
    extract.return_value = [zip_hoodie, revised_model, unknown, new_unknown, hat]
    # A clearer type in the edited caption must not recategorize the saved model.
    revised_text = (
        "Шапка — 400 ₽\nМодель B — 120 ₽\nВерх — 900 ₽\n"
        "Худи на молнии — 4\u202f500 ₽\nМодель A — Зипка — €75\n@demo_contact"
    )
    revised = [
        messages[0].model_copy(update={"text": revised_text, "edit_date": NOW}),
        *messages[1:],
    ]
    await watcher._persist_publication(
        shop.id, first, revised, set(), None, lambda: False
    )
    after = await get_album()

    assert [(lot.name, lot.kind, lot.price) for lot in after.posts] == [
        ("Шапка", 604, "400 ₽"),
        ("Худи", 602, "4\u202f500 ₽"),
        ("Модель A", 603, "€75"),
    ]
    assert {lot.name: lot.id for lot in after.posts if lot.name != "Шапка"} == ids
    assert [lot.position for lot in after.posts] == [1, 3, 4]
    assert after.posts[1].measures == "Плечи 42.5 см"
    assert [photo.post_id for photo in after.photos] == owners
    assert service.download_image.await_count == upload.call_count == 4
    assign.assert_awaited_once()
    vision.assert_awaited_once()


async def test_sold_preview_is_private_preserves_lots_and_excludes_full_deletions(
    db, http, monkeypatch
):
    api, settings = http
    shop = Channel(
        id=-1000000000071, username="stock", title="Stock", live_enabled=True
    )
    hidden = Channel(
        id=-1000000000072, username="notallowed", title="Hidden", live_enabled=True
    )
    left = Channel(
        id=-1000000000073,
        username="notactive",
        title="Left",
        is_active=False,
        live_enabled=True,
    )
    joined = Channel(
        id=-1000000000074, username="notlive", title="Joined", live_enabled=False
    )
    settings.CATALOG_CHANNEL_IDS = [shop.id, left.id, joined.id]
    settings.S3_PUBLIC_BASE_URL = ""
    scarf = card("Шарф", "1 500 ₽")
    async with db() as session:
        session.add_all([shop, hidden, left, joined])
        service = PublicationService(session)
        for channel, id_, name in [
            (shop, 1, "Пальто"),
            (shop, 2, "Сапоги"),
            (hidden, 1, "Скрытый канал"),
            (left, 1, "Отключённый канал"),
            (joined, 1, "Канал без импорта"),
        ]:
            await service.save(
                [snap(channel, id_, name)],
                "cloth_description",
                cards=[card(name, "4 500 ₽")],
                photos=[StoredPhoto(id_, id_ + 100, f"fake/{id_}.jpg")],
            )
        await service.save(
            [
                snap(
                    shop,
                    3,
                    "Куртка — 4 500 ₽\nШарф — 1 500 ₽",
                    date=FIRST + timedelta(minutes=1),
                ),
                snap(shop, 4, None),
            ],
            "multiple_clothes",
            cards=[card("Куртка", "4 500 ₽"), scarf],
            photos=[
                StoredPhoto(3, 103, "fake/3.jpg", 1),
                StoredPhoto(4, 104, "fake/4.jpg", 2),
            ],
        )
    before = {
        row["name"]: UUID(row["id"])
        for row in (await api.get("/api/v1/products")).json()["items"]
    }
    assert set(before) == {"Пальто", "Сапоги", "Куртка", "Шарф"}

    async with db() as session:
        service = PublicationService(session)
        repo = PublicationRepository(session)
        # Same-channel replies sell each single lot without generating a new card.
        for channel in (shop, hidden, left, joined):
            await service.save(
                [snap(channel, 5, "Продано", reply=1)],
                "sold",
                cards=[],
                photos=[],
            )
        album = await repo.find(shop.id, [3], None)
        deleted = await repo.find(shop.id, [2], None)
        assert album is not None and deleted is not None
        await service.revise(
            album,
            [snap(shop, 3, "Куртка — продано\nШарф — 1 500 ₽"), snap(shop, 4, None)],
            set(),
            "multiple_clothes",
            cards=[scarf],
            photos=None,
        )
        await service.revise(
            deleted,
            [],
            {2},
            "cloth_description",
            cards=None,
            photos=None,
        )

    monkeypatch.delenv("CATALOG_LOOPBACK_ONLY", raising=False)
    assert (await api.get(SOLD_PREVIEW_ROUTE)).status_code == 404
    assert [
        UUID(row["id"]) for row in (await api.get("/api/v1/preview")).json()["items"]
    ] == [before["Шарф"]]
    products = (await api.get("/api/v1/products")).json()["items"]
    assert [(row["name"], UUID(row["id"])) for row in products] == [
        ("Шарф", before["Шарф"])
    ]
    assert (await api.get(f"/api/v1/products/{before['Куртка']}")).status_code == 404
    assert (await api.get("/api/v1/products?status=sold")).status_code == 422

    monkeypatch.setenv("CATALOG_LOOPBACK_ONLY", "1")
    monkeypatch.setenv("CATALOG_TRUST_PANEL_HOST", "1")
    monkeypatch.setenv("CATALOG_PRIVATE_PREVIEW_PHOTOS", "0")
    # The sold tab does not require S3 access or private-photo mode.
    listing = await api.get(
        SOLD_PREVIEW_ROUTE, params={"limit": 1, "channel_id": shop.id}
    )
    assert listing.status_code == 200 and listing.headers["Cache-Control"] == "no-store"
    assert listing.json()["has_more"]
    assert [
        (UUID(item["id"]), item["status"], item["photos"])
        for item in listing.json()["items"]
    ] == [
        (before["Куртка"], "sold", []),
    ]

    monkeypatch.setenv("CATALOG_PRIVATE_PREVIEW_PHOTOS", "1")
    jpeg = JPEG_START + b"demo"
    reader = Mock(return_value=jpeg)
    monkeypatch.setattr("worker.api.read_preview_photo", reader)
    asset = preview_photo_path(before["Куртка"], 1)
    detail = PREVIEW_DETAIL_ROUTE.format(post_id=before["Куртка"])
    async with AsyncClient(
        transport=ASGITransport(app, client=("172.30.0.5", 12345)),
        base_url="http://api:8000",
    ) as panel:
        listing = await panel.get(SOLD_PREVIEW_ROUTE, params={"channel_id": shop.id})
        assert listing.status_code == 200 and "demo_contact" not in listing.text
        sold = listing.json()["items"]
        assert [(UUID(item["id"]), item["status"]) for item in sold] == [
            (before["Куртка"], "sold"),
            (before["Пальто"], "sold"),
        ]
        sold_detail = await panel.get(detail)
        assert sold_detail.status_code == 200
        assert sold_detail.json() == {
            "card": sold[0],
            "can_contact": False,
            "can_open_source": True,
        }
        assert (await panel.get(f"{detail}/telegram/seller")).status_code == 404
        assert (await panel.get(f"{detail}/telegram/channel")).headers[
            "Location"
        ] == "https://t.me/stock/3"
        assert sold[0]["photos"] == [{"position": 1, "url": asset}]
        assert (await panel.get(asset)).content == jpeg
        assert (
            await panel.get(preview_photo_path(before["Куртка"], 2))
        ).status_code == 404
        assert (
            await panel.get(preview_photo_path(before["Сапоги"], 1))
        ).status_code == 404
    async with AsyncClient(
        transport=ASGITransport(app, client=("8.8.8.8", 12345)),
        base_url="http://api:8000",
    ) as remote:
        assert (await remote.get(SOLD_PREVIEW_ROUTE)).status_code == 404
        assert (await remote.get(asset)).status_code == 404
        assert (await remote.get(detail)).status_code == 404
        assert (await remote.get(f"{detail}/telegram/channel")).status_code == 404
    reader.assert_called_once_with("fake/3.jpg", preview=False)


async def test_price_event_on_a_multi_lot_publication_changes_only_named_lot(db, http):
    api, settings = http
    shop = Channel(
        id=-1000000000055, username="multi", title="Multi", live_enabled=True
    )
    settings.CATALOG_CHANNEL_IDS = [shop.id]
    async with db() as session:
        session.add(shop)
        service = PublicationService(session)
        await service.save(
            [snap(shop, 10, "Худи размер S — 4 000 ₽\nХуди размер L — 4 500 ₽")],
            "multiple_clothes",
            cards=[
                card("Худи", "4 000 ₽", size="S"),
                card("Худи", "4 500 ₽", size="L"),
            ],
            photos=[],
        )
        for id_, text, value, reply in [
            (
                11,
                "Худи размер S: 3 000 ₽ [лот](https://t.me/multi/10)",
                "3 000 ₽",
                None,
            ),
            (12, "Худи: 2 000 ₽", "2 000 ₽", 10),
        ]:
            event = make_event(
                Price(value=value, kind="absolute"),
                text,
                shop,
                id_,
                reply_ids=(reply,) if reply else (),
            )
            assert event is not None and event.target_message_id == 10
            await service.save(
                [snap(shop, id_, text, reply=reply)],
                "price",
                cards=[],
                photos=[],
                pricing=PricingAnalysis(event),
            )

    async def by_size():
        response = await api.get("/api/v1/products")
        assert response.status_code == 200
        return {
            row["size"][0]: (row["id"], row["price"])
            for row in response.json()["items"]
        }

    current = await by_size()
    assert {size: price for size, (_, price) in current.items()} == {
        "S": "3 000 ₽",
        "L": "4 500 ₽",
    }
    async with db() as session:
        await session.execute(
            update(Message)
            .where(Message.channel_id == shop.id, Message.id == 11)
            .values(deleted=True)
        )
    assert await by_size() == {"S": (current["S"][0], "4 000 ₽"), "L": current["L"]}


async def test_late_listing_and_bounded_backfill_without_telegram(
    db, http, monkeypatch
):
    api, settings = http
    shop = Channel(
        id=-1000000000061,
        username="late",
        title="Late",
        live_enabled=True,
        timezone="UTC",
    )
    settings.CATALOG_CHANNEL_IDS = [shop.id]
    async with db() as session:
        session.add(shop)
        service = PublicationService(session)
        event = make_event(
            Price(value="3000", kind="absolute"), "3000", shop, 11, reply_ids=(10,)
        )
        await service.save(
            [snap(shop, 11, "3000", reply=10)],
            "price",
            cards=[],
            photos=[],
            pricing=PricingAnalysis(event),
        )
        await service.save(
            [snap(shop, 10, "Куртка")],
            "cloth_description",
            cards=[card("Куртка", "4000")],
            photos=[],
        )
        await service.save(
            [snap(shop, 12, "2500", date=FIRST + timedelta(minutes=1), reply=10)],
            "price",
            cards=[],
            photos=[],
        )
        await service.save(
            [snap(shop, 13, "Цена завтра", reply=10)],
            "price",
            cards=[],
            photos=[],
        )

    async def price():
        (row,) = (await api.get("/api/v1/products")).json()["items"]
        return row["price"]

    assert await price() == "3000"
    analyze = AsyncMock(
        side_effect=lambda text, _: Price(
            value=text if text.isdecimal() else None,
            kind="absolute" if text.isdecimal() else None,
        )
    )
    monkeypatch.setattr(pricing, "analyze_text", analyze)
    assert await backfill_price_events.backfill(shop.id, 1) == 1
    assert await price() == "2500"
    assert await backfill_price_events.backfill(shop.id, 5) == 1
    assert await backfill_price_events.backfill(shop.id, 5) == 0
    assert analyze.await_count == 2
    async with db() as session:
        assert (
            await session.scalar(
                select(Publication.pricing_checked).where(
                    Publication.channel_id == shop.id,
                    Publication.first_message_id == 13,
                )
            )
            is True
        )


async def test_storefront_unbranded_matches_blank_public_lots_and_category_branches(
    db, storefront
):
    api, settings = storefront
    shop = Channel(
        id=-1000000000230, username="blank_shop", title="Blank", live_enabled=True
    )
    hidden = Channel(
        id=-1000000000231, username="blank_hidden", title="Hidden", live_enabled=True
    )
    settings.CATALOG_CHANNEL_IDS = [shop.id]
    async with db() as session:
        session.add_all(
            [
                shop,
                hidden,
                Category(id=8940, name="Трикотаж"),
                Category(id=8941, name="Верх", parent_id=8940),
                Category(id=8942, name="Джемперы", parent_id=8941),
                Category(id=8943, name="Худи", parent_id=8940),
            ]
        )
        service = PublicationService(session)
        lots = (
            (
                shop,
                8942,
                card("Плотный джемпер", "3 000 ₽", brand=None).model_copy(
                    update={"size": []}
                ),
            ),
            (shop, 8942, card("Лёгкий джемпер", "2 500 ₽", brand=" \t\u00a0\u202f")),
            (shop, 8942, card("Тонкий джемпер", "2 000 ₽", brand="", size="L")),
            (shop, 8943, card("Худи", "1 500 ₽", brand="Acme")),
            (
                shop,
                8943,
                card("Худи со скрытым брендом", "1 250 ₽", brand="@raw_brand_marker"),
            ),
            (hidden, 8943, card("Скрытое худи", "1 100 ₽", brand=None)),
            (shop, 8943, card("Проданное худи", "1 000 ₽", brand=None)),
        )
        for msg, (channel, kind, item) in enumerate(lots, start=1):
            publication = await service.save(
                [snap(channel, msg, "source")],
                "cloth_description",
                cards=[item],
                category_ids={1: kind},
                photos=[],
            )
            assert publication is not None
            if item.name == "Проданное худи":
                await session.execute(
                    update(Post)
                    .where(Post.publication_id == publication)
                    .values(active=False)
                )

    response = await api.get("/api/v1/filters")
    assert response.status_code == 200 and "raw_brand_marker" not in response.text
    filters = response.json()
    assert filters["has_unbranded"] is True and filters["brands"] == ["Acme"]
    assert {
        category["id"]: category["has_unbranded"] for category in filters["categories"]
    } == {8940: True, 8941: True, 8942: True, 8943: False}

    async def page(**params):
        response = await api.get(PRODUCTS_ROUTE, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    by_price = {"currency": "RUB", "sort": "price_desc"}
    first = await page(unbranded=1, limit=2, **by_price)
    assert [
        (item["price_value"]["amount"], item["brand"], item["size"])
        for item in first["items"]
    ] == [
        (3000, None, []),
        (2500, None, ["M"]),
    ]
    assert first["next_offset"] == 2
    second = await page(unbranded=1, limit=2, offset=first["next_offset"], **by_price)
    assert [item["price_value"]["amount"] for item in second["items"]] == [2000]
    assert second["next_offset"] is None

    combined = await page(
        unbranded=1, category_id=8940, q="джемпер", size="M", **by_price
    )
    assert [item["price_value"]["amount"] for item in combined["items"]] == [2500]
    assert (await page(unbranded=1, category_id=8943))["items"] == []
    assert [item["brand"] for item in (await page(brand="Acme"))["items"]] == ["Acme"]
    assert (
        await api.get(PRODUCTS_ROUTE, params={"unbranded": "1", "brand": "Acme"})
    ).status_code == 422
