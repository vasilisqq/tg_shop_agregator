import asyncio
from contextlib import asynccontextmanager
from html import escape
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from asyncpg.exceptions import InvalidPasswordError
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from worker.catalog_telegram import TelegramActions
from worker.repositories.storefront_repo import _detail_text
from worker.schemas.storefront import StorefrontCard, StorefrontDetail
from worker.settings import StorefrontDatabaseSettings, StorefrontStorageSettings
from worker.storefront import _PhotoLoader, app
from worker.storefront_pages import render_product

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "value",
    [
        "Напиши demo_contact",
        "Напиши ＠другой",
        "Телефон +7 (999) 123-45-67",
        "Почта test@example.org",
        "Ссылка https：／／storage.invalid/object.jpeg",
        "Фото storage.invalid/object.jpeg",
        "Купить tg://resolve?domain=otherseller",
        "Снимок s3://fixture/object.jpeg",
        " ",
        "а" * 2001,
    ],
)
async def test_public_detail_omits_contact_and_link_text(value):
    seller = "https://t.me/demo_contact"
    assert _detail_text(value, seller, 2000) is None
    clean = "Хлопок с подкладкой.\nСостояние 8.5/10."
    assert _detail_text(clean, seller, 2000) == clean


@pytest.mark.parametrize(
    ("category", "heading"),
    [("Куртки & пальто", "Куртки &amp; пальто"), (None, "Объявление")],
)
async def test_product_page_titles_the_lot_by_category_not_full_name(category, heading):
    detail = StorefrontDetail(
        card=StorefrontCard(
            id=uuid4(), brand="Acme", category=category, price="2 900 ₽", price_change=None,
            size=[], sales=[], cover=None,
        ),
        name="Тёмная куртка с подкладкой",
        description=None,
        measures=None,
        photos=[],
        can_contact=False,
        can_open_source=False,
    )
    markup = render_product({}, detail)
    assert f"<title>{heading}</title>" in markup and f"<h1>{heading}</h1>" in markup
    assert detail.name not in markup and 'class="product-category"' not in markup
    assert "<span>Бренд</span> <strong>Acme</strong>" in markup


@pytest.mark.parametrize(
    ("measures", "is_short"),
    [
        ("42 × 28 × 14 см", True),
        ("Плечи 47 см\nДлина 64 см", False),
        ("Плечи 47 см, длина 64 см, полуобхват груди 54 см, рукав 60 см", False),
    ],
)
async def test_product_page_keeps_long_details_below_the_overview(measures, is_short):
    detail = StorefrontDetail(
        card=StorefrontCard(
            id=uuid4(), brand=None, category="Свитер", price="2 900 ₽", price_change=None,
            size=["M"], sales=[], cover=None,
        ),
        name="Свитер из шерсти",
        description="Шерсть & хлопок.\n\nВторой абзац.",
        measures=measures,
        photos=[],
        can_contact=False,
        can_open_source=False,
    )
    markup = render_product({}, detail)
    first, notes = markup.split('<div class="product-details">')
    assert '<div class="product-overview">' in first
    assert "<h1>Свитер</h1>" in first and "<li>M</li>" in first
    assert "<h2>Описание</h2>" not in first
    assert markup.count("<h2>Замеры</h2>") == 1
    assert f"<h2>Замеры</h2><p>{escape(measures)}</p>" in (first if is_short else notes)
    assert "<h2>Описание</h2><p>Шерсть &amp; хлопок.\n\nВторой абзац.</p>" in notes
    assert '<div class="product-details">' not in render_product(
        {}, detail.model_copy(update={"description": None, "measures": measures if is_short else None})
    )


async def test_unavailable_product_has_a_neutral_page_and_keeps_the_catalog_filters(monkeypatch):
    lot_id = uuid4()

    async def detail(post_id):
        assert post_id == lot_id

    @asynccontextmanager
    async def snapshot(_request):
        yield SimpleNamespace(detail=detail)

    monkeypatch.setattr("worker.storefront._snapshot", snapshot)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="https://catalog.test"
    ) as web:
        html = await web.get(
            f"/products/{lot_id}",
            params={
                "q": "Acme & Co",
                "category": "731",
                "unbranded": "1",
                "size": "M",
                "sort": "price_asc",
            },
        )
        detail_json = await web.get(f"/api/v1/products/{lot_id}")

    assert html.status_code == detail_json.status_code == 404
    assert html.headers["Cache-Control"] == "no-store"
    assert "Объявление уже неактуально" in html.text
    assert "Возможно, товар уже продан или ссылка больше не действует." in html.text
    assert (
        'href="/?q=Acme+%26+Co&amp;category=731&amp;unbranded=1&amp;size=M&amp;sort=price_asc"'
        in html.text
    )
    assert 'id="product-startup" hidden' in html.text
    main = html.text.split('<main class="shell product-page">', 1)[1].split("</main>", 1)[0]
    assert all(marker not in main for marker in ("product-gallery", "product-actions", "Повторить"))
    assert detail_json.json() == {"detail": "Not found"}


async def test_storefront_serves_only_public_routes_and_assets(monkeypatch):
    def unexpected(_request):
        raise AssertionError("No database access")

    monkeypatch.setattr("worker.storefront._snapshot", unexpected)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="https://catalog.test"
    ) as web:
        home = await web.get("/")
        assert home.status_code == 200 and "/js/app.mjs" in home.text
        assert 'id="startup"' in home.text
        assert 'id="product-startup" hidden' in home.text
        assert "data.mjs" not in home.text
        assert "frame-ancestors 'none'" in home.headers["Content-Security-Policy"]
        for path in (
            "/styles.css",
            "/assets/catalog.svg",
            "/js/app.mjs",
            "/js/category-picker.mjs",
            "/js/filter-picker.mjs",
            "/js/loading.mjs",
            "/js/product.mjs",
            "/js/telegram-actions.mjs",
            "/js/photo-swipe.mjs",
        ):
            asset = await web.get(path)
            assert asset.status_code == 200
            assert asset.headers["X-Content-Type-Options"] == "nosniff"
        for path in (
            "/usage",
            "/worker-status",
            "/catalog",
            "/channels",
            "/docs",
            "/openapi.json",
            "/api/v1/preview",
            "/api/v1/preview/active",
            "/api/v1/preview/sold",
            f"/api/v1/preview/cards/{uuid4()}",
            "/js/data.mjs",
            "/product.html",
            "/assets/photos/leather-320.webp",
        ):
            assert (await web.get(path)).status_code == 404
        assert (await web.post("/api/v1/products")).status_code == 405


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/products/?limit=5",  # Disabled slash redirects, even behind TLS termination.
        "/api/v1/products?secret_marker=raw_value",
        "/api/v1/products?currency=secret_marker",
        "/api/v1/products?sort=price_asc",
        "/api/v1/products?brand=%00secret_marker",
        "/api/v1/products?limit=25",
        "/api/v1/products?offset=10001",
        "/api/v1/products/secret_marker",
        f"/api/v1/products/{uuid4()}/photos/1/secret_marker",
        f"/api/v1/products/{uuid4()}/photos/1/{'0' * 24}?size=secret_marker",
    ],
)
async def test_public_validation_does_not_echo_request(path, caplog):
    async with AsyncClient(
        transport=ASGITransport(app), base_url="https://catalog.test"
    ) as web:
        response = await web.get(path)
    if path.startswith("/api/v1/products/?"):
        assert response.status_code == 404
    else:
        assert response.status_code == 422 and response.json() == {
            "detail": "Invalid request"
        }
    assert response.headers["Cache-Control"] == "no-store"
    assert "secret_marker" not in response.text and "secret_marker" not in caplog.text


async def test_seller_link_returns_the_same_draft_to_the_native_telegram_client(
    monkeypatch,
):
    lot_id = uuid4()
    actions = TelegramActions.from_listing(
        peer_id=-1000000008248,
        channel="test_shop",
        message_id=17,
        contact=" https://t.me/seller_demo/ ",
    )
    checked = []

    async def telegram_actions(post_id):
        checked.append(post_id)
        return actions

    @asynccontextmanager
    async def snapshot(_request):
        yield SimpleNamespace(telegram_actions=telegram_actions)

    monkeypatch.setattr("worker.storefront._snapshot", snapshot)
    path = f"/api/v1/products/{lot_id}/telegram"
    header = "X-Storefront-Telegram-Link"
    async with AsyncClient(
        transport=ASGITransport(app), base_url="https://catalog.test"
    ) as web:
        seller = await web.get(f"{path}/seller")
        native = await web.get(f"{path}/seller", headers={header: "1"})
        channel = await web.get(f"{path}/channel", headers={header: "1"})

    # Never resolve a link without rechecking the listing.
    assert checked == [lot_id] * 3
    assert seller.status_code == 303 and header not in seller.headers
    assert native.status_code == 204 and not native.content
    assert native.headers[header] == seller.headers["Location"]
    assert native.headers["Cache-Control"] == "no-store"
    assert seller.headers["Vary"] == native.headers["Vary"] == header
    target = urlsplit(native.headers[header])
    assert target.netloc == "t.me" and target.path == "/seller_demo"
    assert parse_qs(target.query) == {
        "text": ["Здравствуйте! Объявление ещё актуально?\nhttps://t.me/test_shop/17"]
    }
    assert channel.status_code == 303 and channel.headers["Location"] == actions.channel
    assert header not in channel.headers


@pytest.mark.parametrize("contact", [None, "@seller_demo"])
async def test_native_seller_link_does_not_expose_private_or_unavailable_actions(
    monkeypatch, contact
):
    async def telegram_actions(_post_id):
        return TelegramActions.from_listing(
            peer_id=-1000000008248,
            channel="test_shop" if contact is None else "",
            message_id=17,
            contact=contact,
        )

    @asynccontextmanager
    async def snapshot(_request):
        yield SimpleNamespace(telegram_actions=telegram_actions)

    monkeypatch.setattr("worker.storefront._snapshot", snapshot)
    header = "X-Storefront-Telegram-Link"
    async with AsyncClient(
        transport=ASGITransport(app), base_url="https://catalog.test"
    ) as web:
        reply = await web.get(
            f"/api/v1/products/{uuid4()}/telegram/seller", headers={header: "1"}
        )
    assert reply.status_code == 404
    assert header not in reply.headers and "Location" not in reply.headers
    assert reply.json() == {"detail": "Not found"}


async def test_photo_loader_coalesces_waiters_and_serializes_sizes(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def render(_reader, key, *, size):
        calls.append((key, size))
        if size == "cover":
            started.set()
            await release.wait()
        return size.encode()

    monkeypatch.setattr("worker.storefront.run_in_threadpool", render)
    monkeypatch.setattr("worker.storefront.cached_storefront_photo", lambda *_: None)
    loader = _PhotoLoader()
    first = asyncio.create_task(loader.read("shared.jpg", "cover"))
    await asyncio.wait_for(started.wait(), timeout=1)
    same = asyncio.create_task(loader.read("shared.jpg", "cover"))
    preview = asyncio.create_task(loader.read("shared.jpg", "preview"))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert calls == [("shared.jpg", "cover")]
    release.set()
    assert await asyncio.gather(same, preview) == [b"cover", b"preview"]
    assert calls == [("shared.jpg", "cover"), ("shared.jpg", "preview")]


async def test_warm_photo_does_not_wait_for_cold_slots(monkeypatch):
    saturated = asyncio.Event()
    release = asyncio.Event()
    started = []

    async def render(_reader, key, *, size):
        started.append(key)
        if len(started) == 4:
            saturated.set()
        await release.wait()
        return b"cold"

    def cached(key, size):
        return b"warm" if (key, size) == ("warm.jpg", "cover") else None

    monkeypatch.setattr("worker.storefront.run_in_threadpool", render)
    monkeypatch.setattr("worker.storefront.cached_storefront_photo", cached)
    loader = _PhotoLoader()
    cold = [asyncio.create_task(loader.read(str(i), "original")) for i in range(4)]
    try:
        await asyncio.wait_for(saturated.wait(), timeout=1)
        assert await asyncio.wait_for(loader.read("warm.jpg", "cover"), 1) == b"warm"
    finally:
        release.set()
        await asyncio.gather(*cold)


@pytest.mark.parametrize("failure", [OSError, InvalidPasswordError])
async def test_db_error_has_safe_html_or_json_and_a_request_id(
    monkeypatch, caplog, failure
):
    @asynccontextmanager
    async def failed_db():
        raise failure("secret_db_error_marker")
        yield  # pragma: no cover

    monkeypatch.setattr(app.state, "sessions", failed_db, raising=False)
    monkeypatch.setattr(app.state, "catalog", SimpleNamespace(), raising=False)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="https://catalog.test"
    ) as web:
        reply = await web.get("/api/v1/products")
        html = await web.get(f"/products/{uuid4()}")
        health = await web.get("/healthz")
    assert reply.status_code == html.status_code == health.status_code == 503
    assert reply.json() == {"detail": "Catalog unavailable"}
    assert "Не удалось загрузить товар" in html.text and "Повторить" in html.text
    assert "Объявление уже неактуально" not in html.text
    assert 'id="product-startup" hidden' in html.text
    assert (
        "secret_db_error_marker" not in html.text
        and "secret_db_error_marker" not in caplog.text
    )
    assert reply.headers["X-Request-ID"]


async def test_storefront_credentials_cannot_fall_back_to_worker_credentials(
    monkeypatch,
):
    for key, value in {
        "POSTGRES_HOST": "localhost",
        "POSTGRES_PORT": "5432",
        "POSTGRES_DATABASE": "fixture",
        "POSTGRES_USER": "writer",
        "POSTRES_PASSWORD": "writer-secret",  # pragma: allowlist secret
        "S3_ENDPOINT_URL": "https://storage.invalid",
        "S3_REGION": "auto",
        "S3_BUCKET": "fixture",
        "S3_ACCESS_KEY_ID": "writer",
        "S3_SECRET_ACCESS_KEY": "writer-secret",  # pragma: allowlist secret
    }.items():
        monkeypatch.setenv(key, value)
    for key in (
        "STOREFRONT_DB_USER",
        "STOREFRONT_DB_PASSWORD",
        "STOREFRONT_S3_READ_ACCESS_KEY_ID",
        "STOREFRONT_S3_READ_SECRET_ACCESS_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ValidationError):
        StorefrontDatabaseSettings(_env_file=None)
    with pytest.raises(ValidationError):
        StorefrontStorageSettings(_env_file=None)
