from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient, MockTransport

from worker import monitor_catalog
from worker.api import app as catalog_api
from worker.api import catalog_repository
from worker.catalog_telegram import TelegramActions
from worker.monitor import create_app
from worker.schemas.catalog import (
    ACTIVE_PREVIEW_ROUTE,
    JPEG_START,
    PREVIEW_ACTION_ROUTE,
    PREVIEW_CHANNELS_ROUTE,
    PREVIEW_DETAIL_ROUTE,
    SOLD_PREVIEW_ROUTE,
    PreviewCard,
    PreviewDetail,
    PreviewPage,
    Product,
    ProductPage,
    preview_photo_path,
)

_TEST_PHOTOS = "https://photos.invalid"


def _lot(**changes):
    return Product.model_validate(
        {
            "id": uuid4(),
            "name": "private_parsed_name_marker",
            "brand": "Марка <ателье>",
            "description": "private_description_marker",
            "size": ["M", "L"],
            "measures": "Плечи 42 см\nРукав 60 см",
            "seller": "@private_seller_marker",
            "category": {"id": 17, "name": "Куртки", "parent_id": None},
            "base_price": "4.500₽",
            "price": "2.990₽",
            "price_event": {"kind": "absolute", "value": "2.990₽"},
            "sales": [
                {"value": "-10%", "is_all": True, "date_start": None, "date_end": None}
            ],
            "channel": {
                "username": "private_channel_marker",
                "title": "private_title_marker",
            },
            "published_at": None,
            "source_url": "https://t.me/private_source_marker/1",
            "photos": [
                {"position": 1, "url": f"{_TEST_PHOTOS}/cover.jpg"},
                {
                    "position": 2,
                    "url": "https://user:private_credential_marker@photos.invalid/a.jpg",  # pragma: allowlist secret
                },
                {
                    "position": 3,
                    "url": "https://photos.invalid/b.jpg?secret=private_signed_marker",
                },
                {"position": 4, "url": f"{_TEST_PHOTOS}/back.jpg"},
            ],
            **changes,
        }
    )


@pytest.fixture
def repository(monkeypatch):
    items = [
        _lot(),
        _lot(
            name="Рубашка",
            brand="контакт @private_handle_marker",
            category=None,
            price=None,
            price_event={"kind": "delta", "value": "-300₽"},
            size=None,
            sales=[],
            photos=[],
        ),
    ]

    async def list_products(query, **_):
        return ProductPage(
            items=items, limit=query.limit, offset=query.offset, has_more=True
        )

    repo = SimpleNamespace(list_products=AsyncMock(side_effect=list_products))
    monkeypatch.setitem(
        catalog_api.dependency_overrides, catalog_repository, lambda: repo
    )

    @asynccontextmanager
    async def snapshot(*, panel=False):
        assert panel
        yield repo

    monkeypatch.setattr("worker.api._catalog_snapshot", snapshot)
    monkeypatch.setenv("CATALOG_LOOPBACK_ONLY", "1")
    return repo


@pytest.mark.asyncio
async def test_preview_api_preserves_display_values_but_omits_private_fields(
    repository,
):
    async with AsyncClient(
        transport=ASGITransport(catalog_api), base_url="http://127.0.0.1"
    ) as client:
        reply = await client.get("/api/v1/preview", params={"limit": 2, "offset": 5})
        assert reply.status_code == 200 and reply.headers["Cache-Control"] == "no-store"
        assert "private_" not in reply.text
        first, second = reply.json()["items"]
        assert first["category"] == "Куртки" and "name" not in first
        assert first["price"] == "2.990₽" and first["sales"] == ["-10%"]
        assert first["measures"] == "Плечи 42 см\nРукав 60 см"
        assert [p["position"] for p in first["photos"]] == [1, 4]
        assert second["price"] is None and second["price_change"] == "-300₽"
        assert second["brand"] is None
        query = repository.list_products.await_args.args[0]
        assert (query.limit, query.offset, query.sort) == (2, 5, "newest")
        assert (await client.get("/api/v1/preview?limit=13")).status_code == 422


@pytest.mark.asyncio
async def test_main_and_catalog_show_brand_category_and_only_one_cover_per_lot(
    repository, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        monitor_catalog,
        "AsyncClient",
        partial(AsyncClient, transport=ASGITransport(catalog_api)),
    )
    panel = create_app(tmp_path / "missing-worker.json", "http://127.0.0.1:8000")
    async with AsyncClient(
        transport=ASGITransport(panel), base_url="http://127.0.0.1"
    ) as client:
        main = await client.get("/")
        assert (
            "Нет данных от воркера" in main.text
            and "Предпросмотр карточек" in main.text
        )
        assert '<a href="/catalog">Карточки</a>' in main.text
        assert 'class="card-price">2.990₽' in main.text
        assert '<span class="card-brand">Марка &lt;ателье&gt;</span></a>' in main.text
        assert main.text.count('<span class="card-sizes card-meta">') == 1
        assert (
            '>Куртки</a></h3><span class="card-sizes card-meta">M · L</span></div>'
            in main.text
        )
        assert main.text.count('<p class="card-chips">') == 1
        assert '<span class="card-chip card-sale">Акция -10%</span>' in main.text
        assert f'src="{_TEST_PHOTOS}/cover.jpg"' in main.text
        assert "back.jpg" not in main.text and "Фото:" not in main.text
        assert (
            "img-src https://photos.invalid" in main.headers["Content-Security-Policy"]
        )

        full = await client.get("/catalog", params={"offset": 12})
        assert full.status_code == 200
        assert full.text.count("<img ") == 1 and "back.jpg" not in full.text
        assert "Фото:" not in full.text
        assert "Плечи 42 см" not in full.text
        assert 'class="card-cover" href="/catalog/' in full.text
        assert (
            "Итоговая цена не указана" in full.text and "Изменение: -300₽" in full.text
        )
        assert (
            'href="/catalog?offset=0"' in full.text
            and 'href="/catalog?offset=24"' in full.text
        )
        assert 'http-equiv="refresh"' not in full.text
        assert "private_" not in main.text + full.text
        assert (await client.post("/catalog")).status_code == 405
        assert (
            await client.get("/catalog", headers={"Host": "untrusted.invalid"})
        ).status_code == 400
    assert [
        (call.args[0].limit, call.args[0].offset)
        for call in repository.list_products.await_args_list
    ] == [(6, 0), (12, 12)]


@pytest.mark.parametrize(
    ("brand", "has_category", "title"),
    [
        ("Марка <ателье>", True, "Марка &lt;ателье&gt;"),
        (None, True, None),
        ("@private_handle_marker", True, None),
        ("Марка <ателье>", False, "Марка &lt;ателье&gt;"),
        (None, False, "Объявление"),
    ],
)
def test_gallery_moves_brand_to_cover_without_changing_detail_heading(
    brand, has_category, title
):
    category = {"id": 17, "name": "Тип <одежды>", "parent_id": None}
    card = PreviewCard.from_product(
        _lot(
            brand=brand,
            category=category if has_category else None,
            size=None,
            sales=[],
            photos=[],
        )
    )
    gallery, _ = monitor_catalog.render_gallery(
        PreviewPage(items=[card], has_more=False), configured=True
    )
    detail, _ = monitor_catalog.render_card_detail(
        PreviewDetail(card=card, can_contact=False, can_open_source=False)
    )

    if card.brand:
        assert f'<span class="card-brand">{title}</span></a>' in gallery
    else:
        assert '<span class="card-brand">' not in gallery
    category_label = "Тип &lt;одежды&gt;" if has_category else None
    gallery_label = category_label or (None if card.brand else "Объявление")
    if gallery_label:
        assert (
            f'<div class="card-meta-row"><h3><a class="card-heading card-meta" '
            f'href="/catalog/{card.id}">{gallery_label}</a></h3></div>' in gallery
        )
    else:
        assert '<div class="card-meta-row">' not in gallery
    assert '<span class="lot-title">' not in gallery
    assert '<span class="card-sizes card-meta">' not in gallery
    assert '<p class="card-price">2.990₽</p></div></article>' in gallery

    heading = (
        '<span class="card-meta lot-label">Тип &lt;одежды&gt;</span>'
        if has_category
        else ""
    )
    if title:
        heading += f'<span class="lot-title">{title}</span>'
    assert f"<h1>{heading}</h1>" in detail
    assert "private_" not in gallery + detail


def test_gallery_shows_sizes_even_without_a_saved_category():
    card = PreviewCard.from_product(
        _lot(category=None, size=["M", "L <46>"], sales=[], photos=[])
    )
    gallery, _ = monitor_catalog.render_gallery(
        PreviewPage(items=[card], has_more=False), configured=True
    )
    assert (
        '<div class="card-meta-row"><span class="card-sizes card-meta">'
        'M · L &lt;46&gt;</span></div><p class="card-price">' in gallery
    )


@pytest.mark.asyncio
async def test_sold_tab_shows_marked_cards_and_preserves_status_in_pagination(
    tmp_path, monkeypatch
):
    photo = preview_photo_path(uuid4(), 1)
    sold = PreviewCard.from_product(
        _lot(photos=[{"position": 1, "url": photo}]), status="sold"
    )
    requests = []

    def mock(request):
        requests.append(request.url)
        page = (
            PreviewPage(items=[sold], has_more=True)
            if request.url.path == SOLD_PREVIEW_ROUTE
            else PreviewPage(items=[], has_more=False)
        )
        return httpx.Response(200, json=page.model_dump(mode="json"))

    monkeypatch.setattr(
        monitor_catalog,
        "AsyncClient",
        partial(AsyncClient, transport=MockTransport(mock)),
    )
    panel = create_app(tmp_path / "worker.json", "http://api:8000")
    async with AsyncClient(
        transport=ASGITransport(panel), base_url="http://localhost"
    ) as client:
        active = await client.get("/catalog")
        assert '<a href="/catalog" aria-current="page">Активные</a>' in active.text
        assert '<a href="/catalog?status=sold">Проданные</a>' in active.text
        assert "Куртки" not in active.text

        page = await client.get("/catalog", params={"status": "sold", "offset": 12})
        assert page.status_code == 200
        assert 'href="/catalog?status=sold" aria-current="page"' in page.text
        assert 'class="card-chip card-sold">Продано</span>' in page.text
        assert '<span class="card-brand">Марка &lt;ателье&gt;</span></a>' in page.text
        assert (
            '>Куртки</a></h3><span class="card-sizes card-meta">M · L</span>'
            in page.text
        )
        assert 'class="card-price">2.990₽' in page.text
        assert f'src="{photo}?size=preview"' in page.text
        assert "img-src 'self'" in page.headers["Content-Security-Policy"]
        assert "Акция" not in page.text and "private_" not in page.text
        assert 'href="/catalog?status=sold&amp;offset=0"' in page.text
        assert 'href="/catalog?status=sold&amp;offset=24"' in page.text
        assert (await client.get("/catalog?status=invalid")).status_code == 422

    assert requests == [
        httpx.URL(f"http://api:8000{ACTIVE_PREVIEW_ROUTE}?limit=12&offset=0"),
        httpx.URL(f"http://api:8000{SOLD_PREVIEW_ROUTE}?limit=12&offset=12"),
    ]


@pytest.mark.asyncio
async def test_channel_list_links_to_filtered_catalog_and_preserves_filter(
    tmp_path, monkeypatch
):
    channel_id = -1000000000042
    joined_id = -1000000000043
    card = PreviewCard.from_product(_lot(photos=[]), status="sold")
    requests = []

    def mock(request):
        requests.append(request.url)
        if request.url.path == PREVIEW_CHANNELS_ROUTE:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": channel_id,
                            "title": "Канал <винтаж>",
                            "username": "vintage",
                            "live_enabled": True,
                        },
                        {
                            "id": joined_id,
                            "title": "Только добавлен",
                            "username": "",
                            "live_enabled": False,
                        },
                    ]
                },
            )
        if request.url.path == PREVIEW_DETAIL_ROUTE.format(post_id=card.id):
            detail = PreviewDetail(card=card, can_contact=False, can_open_source=False)
            return httpx.Response(200, json=detail.model_dump(mode="json"))
        page = PreviewPage(
            items=[card] if request.url.path == SOLD_PREVIEW_ROUTE else [],
            has_more=True,
        )
        return httpx.Response(200, json=page.model_dump(mode="json"))

    monkeypatch.setattr(
        monitor_catalog,
        "AsyncClient",
        partial(AsyncClient, transport=MockTransport(mock)),
    )
    panel = create_app(tmp_path / "worker.json", "http://api:8000")
    async with AsyncClient(
        transport=ASGITransport(panel), base_url="http://localhost"
    ) as client:
        channels = await client.get("/channels")
        assert (
            channels.status_code == 200
            and channels.headers["Cache-Control"] == "no-store"
        )
        assert '<a href="/channels">Каналы</a>' in channels.text
        assert (
            f'<a href="/catalog?channel_id={channel_id}">Канал &lt;винтаж&gt;</a>'
            in channels.text
        )
        assert "@vintage" in channels.text and "Отслеживается" in channels.text
        assert str(joined_id) in channels.text and "Ожидает /sync" in channels.text
        assert "t.me/" not in channels.text and "<винтаж>" not in channels.text

        active = await client.get("/catalog", params={"channel_id": channel_id})
        assert 'href="/catalog">Карточки всех каналов' in active.text
        assert (
            f'href="/catalog?status=sold&amp;channel_id={channel_id}">Проданные'
            in active.text
        )
        assert "CATALOG_CHANNEL_IDS" not in active.text

        sold = await client.get(
            "/catalog",
            params={"channel_id": channel_id, "status": "sold", "offset": 12},
        )
        assert (
            f'href="/catalog?status=sold&amp;channel_id={channel_id}&amp;offset=24"'
            in sold.text
        )
        assert f'href="/catalog/{card.id}?channel_id={channel_id}"' in sold.text
        detail = await client.get(
            f"/catalog/{card.id}", params={"channel_id": channel_id}
        )
        assert (
            f'href="/catalog?status=sold&amp;channel_id={channel_id}">← К карточкам'
            in detail.text
        )
        assert (
            await client.get("/catalog", params={"channel_id": "invalid"})
        ).status_code == 422

    assert requests == [
        httpx.URL(f"http://api:8000{PREVIEW_CHANNELS_ROUTE}"),
        httpx.URL(
            f"http://api:8000{ACTIVE_PREVIEW_ROUTE}?limit=12&offset=0&channel_id={channel_id}"
        ),
        httpx.URL(
            f"http://api:8000{SOLD_PREVIEW_ROUTE}?limit=12&offset=12&channel_id={channel_id}"
        ),
        httpx.URL(f"http://api:8000{PREVIEW_DETAIL_ROUTE.format(post_id=card.id)}"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "notice"),
    [
        (httpx.Response(200, json={"items": []}), "Пока нет подключённых каналов"),
        (
            httpx.Response(503, text="private_upstream_marker"),
            "Не удалось загрузить каналы",
        ),
        (
            httpx.Response(200, json={"items": ["private_invalid_marker"]}),
            "Не удалось загрузить каналы",
        ),
    ],
)
async def test_channel_list_distinguishes_empty_from_unavailable(
    tmp_path, monkeypatch, reply, notice
):
    monkeypatch.setattr(
        monitor_catalog,
        "AsyncClient",
        partial(AsyncClient, transport=MockTransport(lambda _: reply)),
    )
    panel = create_app(tmp_path / "worker.json", "http://api:8000")
    async with AsyncClient(
        transport=ASGITransport(panel), base_url="http://localhost"
    ) as client:
        response = await client.get("/channels")
        assert response.status_code == 200 and notice in response.text
        assert "private_" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "notice"),
    [
        (
            httpx.Response(200, json={"items": [], "has_more": False}),
            "Нет доступных карточек",
        ),
        (
            httpx.Response(503, text="private_upstream_error_marker"),
            "API каталога недоступен",
        ),
        (
            httpx.Response(302, headers={"Location": "https://untrusted.invalid/"}),
            "API каталога недоступен",
        ),
        (
            httpx.Response(200, json={"items": "private_invalid_marker"}),
            "API каталога недоступен",
        ),
    ],
)
async def test_panel_reports_empty_catalog_separately_from_unavailable_api(
    tmp_path, monkeypatch, response, notice
):
    requests = []

    def mock(request):
        requests.append(request)
        return response

    monkeypatch.setattr(
        monitor_catalog,
        "AsyncClient",
        partial(AsyncClient, transport=MockTransport(mock)),
    )
    panel = create_app(tmp_path / "worker.json", "http://api:8000")
    async with AsyncClient(
        transport=ASGITransport(panel), base_url="http://localhost"
    ) as client:
        reply = await client.get("/")
        assert reply.status_code == 200 and notice in reply.text
        assert "Нет данных от воркера" in reply.text
        assert "private_" not in reply.text
        assert "img-src" not in reply.headers["Content-Security-Policy"]
        worker_status = await client.get("/worker-status")
        assert "Нет данных от воркера" in worker_status.json()["summary"]
        assert (await client.get("/healthz")).status_code == 204
        assert (await client.get("/usage")).status_code == 200
    (request,) = requests
    assert request.url == httpx.URL(
        f"http://api:8000{ACTIVE_PREVIEW_ROUTE}?limit=6&offset=0"
    )


@pytest.mark.asyncio
async def test_panel_relays_private_photos_at_its_own_origin(tmp_path, monkeypatch):
    asset = preview_photo_path(uuid4(), 1)
    jpeg = JPEG_START + b"demo"
    page = PreviewPage(
        items=[PreviewCard.from_product(_lot(photos=[{"position": 1, "url": asset}]))],
        has_more=False,
    )
    requests = []

    def mock(request):
        requests.append(request.url)
        if request.url.path == asset:
            return httpx.Response(
                200, content=jpeg, headers={"Content-Type": "image/jpeg"}
            )
        return httpx.Response(200, json=page.model_dump(mode="json"))

    monkeypatch.setattr(
        monitor_catalog,
        "AsyncClient",
        partial(AsyncClient, transport=MockTransport(mock)),
    )
    panel = create_app(tmp_path / "worker.json", "http://api:8000")
    async with AsyncClient(
        transport=ASGITransport(panel), base_url="http://127.0.0.1"
    ) as client:
        main = await client.get("/")
        assert f'src="{asset}?size=preview"' in main.text
        assert "img-src 'self'" in main.headers["Content-Security-Policy"]
        assert 'http-equiv="refresh"' not in main.text
        image = await client.get(asset, params={"ignored": "demo"})
        assert image.status_code == 200 and image.content == jpeg
        assert image.headers["Content-Type"] == "image/jpeg"
        assert image.headers["Cache-Control"] == "no-store"
        assert (await client.get(asset, params={"size": "preview"})).content == jpeg
        assert (await client.get(f"{asset}23456789012")).status_code == 404
    assert requests == [
        httpx.URL(f"http://api:8000{ACTIVE_PREVIEW_ROUTE}?limit=6&offset=0"),
        httpx.URL(f"http://api:8000{asset}"),
        httpx.URL(f"http://api:8000{asset}?size=preview"),
    ]


@pytest.mark.asyncio
async def test_card_has_full_details_preview_urls_and_only_private_telegram_actions(
    tmp_path, monkeypatch
):
    post_id = uuid4()
    asset = preview_photo_path(post_id, 1)
    other = preview_photo_path(post_id, 3)
    lot = _lot(
        id=post_id,
        photos=[{"position": 1, "url": asset}, {"position": 3, "url": other}],
    )
    targets = TelegramActions.from_listing(
        peer_id=-1000000000042,
        channel="private_source_marker",
        message_id=41,
        contact=lot.seller,
    )
    detail = PreviewDetail(
        card=PreviewCard.from_product(lot), can_contact=True, can_open_source=True
    )
    requests = []

    def mock(request):
        requests.append(request.url)
        if request.url.path == PREVIEW_DETAIL_ROUTE.format(post_id=post_id):
            return httpx.Response(200, json=detail.model_dump(mode="json"))
        for action, target in (
            ("seller", targets.seller),
            ("channel", targets.channel),
        ):
            if request.url.path == PREVIEW_ACTION_ROUTE.format(
                post_id=post_id, action=action
            ):
                return httpx.Response(303, headers={"Location": target})
        return httpx.Response(404, text="private_upstream_error")

    monkeypatch.setattr(
        monitor_catalog,
        "AsyncClient",
        partial(AsyncClient, transport=MockTransport(mock)),
    )
    panel = create_app(tmp_path / "worker.json", "http://api:8000")
    route = f"/catalog/{post_id}"
    async with AsyncClient(
        transport=ASGITransport(panel), base_url="http://localhost"
    ) as client:
        reply = await client.get(route)
        assert reply.status_code == 200 and "private_" not in reply.text
        assert "Куртки" in reply.text and "Марка &lt;ателье&gt;" in reply.text
        assert "Плечи 42 см\nРукав 60 см" in reply.text
        assert "2.990₽" in reply.text and "Акция -10%" in reply.text
        assert reply.text.count("<img src=") == 1
        assert (
            f'<span class="photo-frame"><img src="{asset}?size=preview"' in reply.text
        )
        for photo in (asset, other):
            assert (
                f'<span data-original="{photo}" data-preview="{photo}?size=preview"></span>'
                in reply.text
            )
            assert f'src="{photo}"' not in reply.text
        assert 'data-photo-swipe><span class="photo-frame"></span>' in reply.text
        assert requests == [
            httpx.URL(f"http://api:8000{PREVIEW_DETAIL_ROUTE.format(post_id=post_id)}")
        ]
        assert 'aria-haspopup="dialog" aria-controls="photo-viewer"' in reply.text
        assert '<dialog class="photo-viewer" id="photo-viewer"' in reply.text
        assert 'aria-label="Закрыть фото"' in reply.text
        assert reply.text.count('aria-label="Предыдущее фото"') == 2
        assert reply.text.count('aria-label="Следующее фото"') == 2
        assert reply.text.count('role="status">1 / 2</span>') == 2
        assert 'target="_blank"' not in reply.text and "photo-step" not in reply.text
        assert (
            f'href="{route}/telegram/seller"' in reply.text
            and "Написать продавцу" in reply.text
        )
        assert (
            f'href="{route}/telegram/channel"' in reply.text
            and "Посмотреть в канале" in reply.text
        )
        assert "img-src 'self'" in reply.headers["Content-Security-Policy"]

        seller = await client.get(f"{route}/telegram/seller")
        draft = urlsplit(seller.headers["Location"])
        assert (
            seller.status_code == 303
            and seller.headers["Referrer-Policy"] == "no-referrer"
        )
        assert draft.netloc == "t.me" and draft.path == "/private_seller_marker"
        assert parse_qs(draft.query) == {
            "text": [
                "Здравствуйте! Объявление ещё актуально?\nhttps://t.me/private_source_marker/41"
            ]
        }
        channel = await client.get(f"{route}/telegram/channel")
        assert (
            channel.status_code == 303
            and channel.headers["Location"] == targets.channel
        )
        assert (await client.get(f"/catalog/{uuid4()}")).status_code == 404
    assert all(request.host == "api" for request in requests)


def test_single_photo_has_fullscreen_viewer_without_navigation():
    photo = f"{_TEST_PHOTOS}/cover.jpg"
    lot = _lot(photos=[{"position": 1, "url": photo}])
    detail = PreviewDetail(
        card=PreviewCard.from_product(lot), can_contact=False, can_open_source=False
    )
    content, origins = monitor_catalog.render_card_detail(detail)
    assert origins == {_TEST_PHOTOS}
    assert 'aria-label="Открыть фото на весь экран"' in content
    assert '<dialog class="photo-viewer"' in content
    assert content.count(f'<img src="{photo}"') == 1
    assert f'<span data-original="{photo}" data-preview="{photo}"></span>' in content
    assert 'class="photo-count"' not in content
    assert 'aria-label="Предыдущее фото"' not in content
    assert 'aria-label="Следующее фото"' not in content


@pytest.mark.asyncio
async def test_sold_detail_hides_seller_and_panel_rechecks_the_redirect(
    tmp_path, monkeypatch
):
    card = PreviewCard.from_product(_lot(photos=[]), status="sold")
    detail = PreviewDetail(card=card, can_contact=False, can_open_source=True)

    def mock(request):
        if request.url.path == PREVIEW_DETAIL_ROUTE.format(post_id=card.id):
            return httpx.Response(200, json=detail.model_dump(mode="json"))
        return httpx.Response(
            303, headers={"Location": "https://t.me.evil.invalid/shop/42"}
        )

    monkeypatch.setattr(
        monitor_catalog,
        "AsyncClient",
        partial(AsyncClient, transport=MockTransport(mock)),
    )
    panel = create_app(tmp_path / "worker.json", "http://api:8000")
    async with AsyncClient(
        transport=ASGITransport(panel), base_url="http://localhost"
    ) as client:
        route = f"/catalog/{card.id}"
        reply = await client.get(route)
        assert (
            reply.status_code == 200
            and "Продано" in reply.text
            and "Нет фото" in reply.text
        )
        assert "<dialog" not in reply.text and "<img " not in reply.text
        assert "img-src" not in reply.headers["Content-Security-Policy"]
        assert "Написать продавцу" not in reply.text
        redirect = await client.get(f"{route}/telegram/channel")
        assert redirect.status_code == 404 and "Location" not in redirect.headers
        assert "evil.invalid" not in redirect.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"Location": "http://untrusted.invalid/photo.jpg"}),
        httpx.Response(200, text="private_upstream_marker"),
        httpx.Response(
            200,
            content=b"private_upstream_marker",
            headers={"Content-Type": "image/jpeg"},
        ),
    ],
)
async def test_panel_does_not_forward_invalid_photo_bodies_or_redirects(
    tmp_path, monkeypatch, response
):
    def mock(request):
        assert request.url.host == "api"
        return response

    monkeypatch.setattr(
        monitor_catalog,
        "AsyncClient",
        partial(AsyncClient, transport=MockTransport(mock)),
    )
    panel = create_app(tmp_path / "worker.json", "http://api:8000")
    async with AsyncClient(
        transport=ASGITransport(panel), base_url="http://localhost"
    ) as client:
        image = await client.get(preview_photo_path(uuid4(), 1))
    assert image.status_code == 404 and not image.content
    assert "Location" not in image.headers


@pytest.mark.parametrize(
    "origin",
    [
        "https://untrusted.invalid",
        "http://localhost:8000/path",
        "http://localhost:8000?token=test",
        "http://user:password@localhost",  # pragma: allowlist secret
        "http://api:99999",
        "",
    ],
)
def test_panel_config_cannot_fetch_an_external_or_credentialed_origin(origin):
    assert monitor_catalog.local_catalog_origin(origin) is None
