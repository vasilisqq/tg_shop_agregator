import logging
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from worker.api import app, catalog_repository
from worker.schemas.catalog import (
    ACTIVE_PREVIEW_ROUTE,
    PREVIEW_CHANNELS_ROUTE,
    SOLD_PREVIEW_ROUTE,
    ProductPage,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def repository(monkeypatch):
    repo = SimpleNamespace(
        get_product=AsyncMock(return_value=None), list_products=AsyncMock()
    )

    async def listing(query):
        return ProductPage(
            items=[], limit=query.limit, offset=query.offset, has_more=False
        )

    repo.list_products.side_effect = listing
    monkeypatch.setitem(app.dependency_overrides, catalog_repository, lambda: repo)
    return repo


async def test_catalog_passes_validated_query_to_repository(repository):
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://test"
    ) as client:
        reply = await client.get(
            "/api/v1/products?limit=5&offset=10&sort=price_asc&currency=RUB&q=coat"
        )
    assert reply.status_code == 200
    assert reply.headers["Cache-Control"] == "no-store"
    assert reply.json() == {"items": [], "limit": 5, "offset": 10, "has_more": False}
    query = repository.list_products.await_args.args[0]
    assert (query.sort, query.currency, query.q) == ("price_asc", "RUB", "coat")


@pytest.mark.parametrize(
    "query",
    [
        "limit=101",
        "sort=price_asc",
        "min_price=100",
        "currency=RUB&min_price=100&max_price=99",
        "unknown=1",
        "q=%00",
    ],
)
async def test_catalog_rejects_invalid_query(repository, query):
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://test"
    ) as client:
        reply = await client.get(f"/api/v1/products?{query}")
    assert reply.status_code == 422
    repository.list_products.assert_not_awaited()


async def test_unknown_product_is_404_and_bad_id_is_422(repository):
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://test"
    ) as client:
        product_id = uuid4()
        assert (await client.get(f"/api/v1/products/{product_id}")).status_code == 404
        assert (await client.get("/api/v1/products/bad-id")).status_code == 422
        assert (await client.post("/api/v1/products")).status_code == 405
    repository.get_product.assert_awaited_once_with(product_id)


@pytest.mark.parametrize(
    ("mode", "host", "peer", "trust_panel_host"),
    [
        ("0", "127.0.0.1", "127.0.0.1", "1"),
        ("1", "api", "8.8.8.8", "1"),
        ("1", "127.0.0.1", "172.30.0.5", "1"),
        ("1", "api", "172.30.0.5", "0"),
    ],
)
async def test_panel_lists_require_private_access_before_snapshot(
    monkeypatch, mode, host, peer, trust_panel_host
):
    monkeypatch.setenv("CATALOG_LOOPBACK_ONLY", mode)
    monkeypatch.setenv("CATALOG_TRUST_PANEL_HOST", trust_panel_host)

    def unexpected(**_):
        raise AssertionError("Denied request must not open a DB snapshot")

    monkeypatch.setattr("worker.api._catalog_snapshot", unexpected)
    async with AsyncClient(
        transport=ASGITransport(app, client=(peer, 12345)), base_url=f"http://{host}"
    ) as client:
        for route in (ACTIVE_PREVIEW_ROUTE, SOLD_PREVIEW_ROUTE, PREVIEW_CHANNELS_ROUTE):
            reply = await client.get(route)
            assert (
                reply.status_code == 404
                and reply.headers["Cache-Control"] == "no-store"
            )
            assert route not in app.openapi()["paths"]


async def test_request_logs_only_templates_validated_metadata_and_server_id(
    repository, caplog
):
    caplog.set_level(logging.DEBUG, logger="worker.api")
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://test"
    ) as client:
        reply = await client.get(
            "/api/v1/products",
            params={"q": "private_search_marker", "brand": "private_brand_marker"},
            headers={"X-Request-ID": "untrusted_header_marker"},
        )
        rejected = await client.get(
            "/api/v1/products/private_path_marker?brand=private_brand_marker"
        )
        unmatched = await client.get("/private_unmatched_marker")

    id_ = reply.headers["X-Request-ID"]
    assert reply.status_code == 200 and UUID(id_).version == 4
    assert rejected.status_code == 422 and unmatched.status_code == 404
    assert f"request_id={id_}" in caplog.text
    assert "has_search=true" in caplog.text and "has_brand_filter=true" in caplog.text
    assert "route=/api/v1/products status=200" in caplog.text
    assert "route=/api/v1/products/{post_id} status=422" in caplog.text
    assert "route=unmatched status=404" in caplog.text
    for value in (
        "private_search_marker",
        "private_brand_marker",
        "untrusted_header_marker",
        "private_path_marker",
        "private_unmatched_marker",
    ):
        assert value not in caplog.text


async def test_request_failure_is_correlated_without_exposing_the_exception(
    repository, caplog
):
    repository.list_products.side_effect = RuntimeError("private_exception_marker")
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://test"
    ) as client:
        reply = await client.get("/api/v1/products")

    assert reply.status_code == 500
    assert reply.json() == {"detail": "Internal Server Error"}
    assert f"request_id={reply.headers['X-Request-ID']}" in caplog.text
    assert (
        "outcome=failed status=500 response_started=false error_type=RuntimeError"
        in caplog.text
    )
    assert "private_exception_marker" not in caplog.text


async def test_health_check_failure_does_not_expose_database_errors(
    monkeypatch, caplog
):
    @asynccontextmanager
    async def db():
        yield SimpleNamespace(
            execute=AsyncMock(side_effect=OSError("private_password_marker"))
        )

    monkeypatch.setitem(sys.modules, "worker.db", SimpleNamespace(AsyncSessionLocal=db))
    monkeypatch.setattr("worker.api.catalog_settings", lambda: None)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://test"
    ) as client:
        reply = await client.get("/healthz")

    assert reply.status_code == 503
    assert reply.json() == {"status": "unavailable"}
    assert reply.headers["Cache-Control"] == "no-store"
    assert "event=catalog.health" in caplog.text
    assert "outcome=unavailable error_type=OSError" in caplog.text
    assert "private_password_marker" not in caplog.text
