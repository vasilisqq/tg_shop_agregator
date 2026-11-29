from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient, MockTransport

from worker import monitor_catalog
from worker.api import app as catalog_api
from worker.api import catalog_repository
from worker.monitor import create_app
from worker.schemas.catalog import Product, ProductPage

_TEST_PHOTOS = "https://photos.invalid"


def _lot(**changes):
    return Product.model_validate(
        {
            "id": uuid4(),
            "name": "Куртка <модель>",
            "brand": "Марка",
            "description": "private_description_marker",
            "size": ["M", "L"],
            "measures": "Плечи 42 см\nРукав 60 см",
            "seller": "@private_seller_marker",
            "category": None,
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
                    "url": "https://user:private_credential_marker@photos.invalid/a.jpg", # pragma: allowlist secret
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
            price=None,
            price_event={"kind": "delta", "value": "-300₽"},
            photos=[],
        ),
    ]

    async def list_products(query):
        return ProductPage(
            items=items, limit=query.limit, offset=query.offset, has_more=True
        )

    repo = SimpleNamespace(list_products=AsyncMock(side_effect=list_products))
    monkeypatch.setitem(
        catalog_api.dependency_overrides, catalog_repository, lambda: repo
    )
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
        assert first["price"] == "2.990₽" and first["sales"] == ["-10%"]
        assert first["measures"] == "Плечи 42 см\nРукав 60 см"
        assert [p["position"] for p in first["photos"]] == [1, 4]
        assert second["price"] is None and second["price_change"] == "-300₽"
        assert second["brand"] is None
        query = repository.list_products.await_args.args[0]
        assert (query.limit, query.offset, query.sort) == (2, 5, "newest")
        assert (await client.get("/api/v1/preview?limit=13")).status_code == 422


@pytest.mark.asyncio
async def test_main_panel_shows_latest_cards_without_worker_and_full_catalog_shows_all_lot_photos(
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
        assert "Куртка &lt;модель&gt;" in main.text and "<модель>" not in main.text
        assert f'src="{_TEST_PHOTOS}/cover.jpg"' in main.text
        assert "back.jpg" not in main.text and "Фото: 2" in main.text
        assert (
            "img-src https://photos.invalid" in main.headers["Content-Security-Policy"]
        )

        full = await client.get("/catalog", params={"offset": 12})
        assert full.status_code == 200
        assert f'src="{_TEST_PHOTOS}/back.jpg"' in full.text
        assert "Плечи 42 см\nРукав 60 см" in full.text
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
        assert (await client.get("/healthz")).status_code == 204
        assert (await client.get("/usage")).status_code == 200
    (request,) = requests
    assert request.url == httpx.URL("http://api:8000/api/v1/preview?limit=6&offset=0")


@pytest.mark.parametrize(
    "origin",
    [
        "https://untrusted.invalid",
        "http://localhost:8000/path",
        "http://localhost:8000?token=test",
        "http://user:password@localhost", # pragma: allowlist secret
        "http://api:99999",
        "",
    ],
)
def test_panel_config_cannot_fetch_an_external_or_credentialed_origin(origin):
    assert monitor_catalog.local_catalog_origin(origin) is None
