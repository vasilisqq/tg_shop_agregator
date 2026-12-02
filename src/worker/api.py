from asyncio import CancelledError, timeout
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import ip_address
from os import getenv
from time import perf_counter
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from worker.observability import (
    EventLogger,
    configure_logging,
    elapsed_ms,
    log_context,
    request_id,
)
from worker.preview_storage import read_preview_photo
from worker.repositories.catalog_repo import CatalogRepository
from worker.schemas.catalog import (
    ACTIVE_PREVIEW_ROUTE,
    PREVIEW_ACTION_ROUTE,
    PREVIEW_CHANNELS_ROUTE,
    PREVIEW_DETAIL_ROUTE,
    PREVIEW_LIMIT,
    PREVIEW_PHOTO_ROUTE,
    PREVIEW_ROUTE,
    SOLD_PREVIEW_ROUTE,
    CatalogCategory,
    PreviewAction,
    PreviewCard,
    PreviewChannelId,
    PreviewChannels,
    PreviewDetail,
    PreviewPage,
    PreviewPhotoSize,
    PreviewStatus,
    Product,
    ProductPage,
    ProductQuery,
    parse_preview_photo_path,
)
from worker.settings import catalog_settings

log = EventLogger(__name__)
_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"})
_PREVIEW_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


class CatalogRequestLog:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = perf_counter()
        id_ = request_id()  # Don't echo a caller-supplied request ID into the logs.
        method = scope["method"] if scope["method"] in _HTTP_METHODS else "OTHER"
        status: int | None = None

        def route_template() -> str:
            # An unmatched path or a malformed SKU may itself contain confidential input.
            return getattr(scope.get("route"), "path", "unmatched")

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = id_
            await send(message)

        with log_context(request_id=id_, method=method):
            try:
                await self.app(scope, receive, send_with_id)
            except CancelledError:
                log.info(
                    "catalog.request",
                    route=route_template(),
                    outcome="cancelled",
                    elapsed_ms=elapsed_ms(started),
                )
                raise
            except Exception as error:  # noqa: BLE001 - exception envelopes can contain search input or row data
                log.error(
                    "catalog.request",
                    route=route_template(),
                    outcome="failed",
                    status=500 if status is None else status,
                    response_started=status is not None,
                    error_type=type(error).__name__,
                    elapsed_ms=elapsed_ms(started),
                )
                if status is not None:
                    # A second response would corrupt the protocol. Let the server end the stream.
                    raise RuntimeError(
                        "Catalog response failed after headers were sent"
                    ) from None
                await JSONResponse(
                    {"detail": "Internal Server Error"},
                    status_code=500,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send_with_id)
            else:
                route = route_template()
                report = (
                    log.debug if route == "/healthz" and status == 200 else log.info
                )
                report(
                    "catalog.request",
                    route=route,
                    status=status,
                    outcome="rejected"
                    if status is not None and status >= 400
                    else "completed",
                    elapsed_ms=elapsed_ms(started),
                )


@asynccontextmanager
async def catalog_lifespan(_app: FastAPI) -> AsyncIterator[None]:
    configure_logging("api")
    log.info("catalog.lifecycle", outcome="ready")
    try:
        yield
    finally:
        log.info("catalog.lifecycle", outcome="stopping")


app = FastAPI(title="Telegram Catalog API", version="1.0.0", lifespan=catalog_lifespan)
if getenv("CATALOG_LOOPBACK_ONLY") == "1":
    hosts = ["127.0.0.1", "localhost"]
    if getenv("CATALOG_TRUST_PANEL_HOST") == "1":
        hosts.append("api")  # Private Compose DNS name, not a wildcard.
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=hosts,
        www_redirect=False,
    )
app.add_middleware(CatalogRequestLog)


@asynccontextmanager
async def _catalog_snapshot(*, panel: bool = False) -> AsyncIterator[CatalogRepository]:
    from worker.db import AsyncSessionLocal

    settings = catalog_settings()
    started = perf_counter()
    async with AsyncSessionLocal() as db:
        # Product selection, photos and sale details must see the same worker snapshot.
        await db.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        )
        log.debug(
            "catalog.snapshot",
            outcome="opened",
            allowed_channels=None if panel else len(settings.CATALOG_CHANNEL_IDS),
            elapsed_ms=elapsed_ms(started),
        )
        yield CatalogRepository(
            db, settings.CATALOG_CHANNEL_IDS, settings.S3_PUBLIC_BASE_URL, panel=panel
        )


async def catalog_repository() -> AsyncIterator[CatalogRepository]:
    async with _catalog_snapshot() as repository:
        yield repository


Catalog = Annotated[CatalogRepository, Depends(catalog_repository)]


@app.get("/healthz", include_in_schema=False)
async def catalog_health() -> JSONResponse:
    # Check a catalog table, not just the HTTP process. Never expose DB errors.
    headers = {"Cache-Control": "no-store"}
    try:
        from worker.db import AsyncSessionLocal

        catalog_settings()
        async with timeout(3), AsyncSessionLocal() as db:
            await db.execute(text("SELECT 1 FROM posts LIMIT 1"))
    except Exception as error:  # noqa: BLE001 - health responses must not expose secrets
        log.warning(
            "catalog.health", outcome="unavailable", error_type=type(error).__name__
        )
        return JSONResponse({"status": "unavailable"}, status_code=503, headers=headers)
    return JSONResponse({"status": "ok"}, headers=headers)


@app.get("/api/v1/products")
async def list_products(
    query: Annotated[ProductQuery, Query()], catalog: Catalog, response: Response
) -> ProductPage:
    response.headers["Cache-Control"] = "no-store"
    page = await catalog.list_products(query)
    log.debug(
        "catalog.products",
        outcome="listed",
        count=len(page.items),
        has_more=page.has_more,
        limit=query.limit,
        offset=query.offset,
        sort=query.sort,
        currency=query.currency,
        has_search=query.q is not None,
        has_channel_filter=query.channel is not None,
        has_category_filter=query.category_id is not None,
        has_brand_filter=query.brand is not None,
        has_size_filter=query.size is not None,
        has_sale_filter=query.on_sale is not None,
        has_price_range=query.min_price is not None or query.max_price is not None,
    )
    return page


def _private_panel_access(request: Request) -> bool:
    if getenv("CATALOG_LOOPBACK_ONLY") != "1" or request.client is None:
        return False
    try:
        peer = ip_address(request.client.host)
    except ValueError:
        return False
    return peer.is_loopback or (
        peer.is_private
        and getenv("CATALOG_TRUST_PANEL_HOST") == "1"
        and request.url.hostname == "api"
    )


def _private_preview_enabled(request: Request) -> bool:
    return getenv("CATALOG_PRIVATE_PREVIEW_PHOTOS") == "1" and _private_panel_access(
        request
    )


@app.get(PREVIEW_ROUTE)
async def preview_products(
    catalog: Catalog,
    request: Request,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=PREVIEW_LIMIT)] = PREVIEW_LIMIT,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
) -> PreviewPage:
    # Keep this existing endpoint on the buyer-facing allowlist.
    response.headers["Cache-Control"] = "no-store"
    query = ProductQuery.model_validate({"limit": limit, "offset": offset})
    page = await catalog.list_products(
        query, private_photos=_private_preview_enabled(request)
    )
    return PreviewPage.from_products(page)


def _preview_not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Not found", headers=_PREVIEW_HEADERS)


@asynccontextmanager
async def _panel_snapshot(request: Request) -> AsyncIterator[CatalogRepository]:
    if not _private_panel_access(request):
        raise _preview_not_found()
    async with _catalog_snapshot(panel=True) as catalog:
        yield catalog


async def _panel_products(
    request: Request,
    response: Response,
    status: PreviewStatus,
    limit: int,
    offset: int,
    channel_id: int | None,
) -> PreviewPage:
    query = ProductQuery.model_validate({"limit": limit, "offset": offset})
    async with _panel_snapshot(request) as catalog:
        page = await catalog.list_products(
            query,
            private_photos=_private_preview_enabled(request),
            status=status,
            channel_id=channel_id,
        )
    response.headers.update(_PREVIEW_HEADERS)
    return PreviewPage.from_products(page, status=status)


@app.get(ACTIVE_PREVIEW_ROUTE, include_in_schema=False)
async def active_preview_products(
    request: Request,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=PREVIEW_LIMIT)] = PREVIEW_LIMIT,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    channel_id: PreviewChannelId | None = None,
) -> PreviewPage:
    return await _panel_products(request, response, "active", limit, offset, channel_id)


@app.get(SOLD_PREVIEW_ROUTE, include_in_schema=False)
async def sold_preview_products(
    request: Request,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=PREVIEW_LIMIT)] = PREVIEW_LIMIT,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    channel_id: PreviewChannelId | None = None,
) -> PreviewPage:
    return await _panel_products(request, response, "sold", limit, offset, channel_id)


@app.get(PREVIEW_CHANNELS_ROUTE, include_in_schema=False)
async def preview_channels(request: Request, response: Response) -> PreviewChannels:
    async with _panel_snapshot(request) as catalog:
        items = await catalog.list_preview_channels()
    response.headers.update(_PREVIEW_HEADERS)
    return PreviewChannels(items=items)


@app.get(PREVIEW_DETAIL_ROUTE, include_in_schema=False)
async def preview_product(
    post_id: UUID, request: Request, response: Response
) -> PreviewDetail:
    async with _panel_snapshot(request) as catalog:
        found = await catalog.get_preview_product(
            post_id, private_photos=_private_preview_enabled(request)
        )
        if found is None:
            raise _preview_not_found()
        product, status = found
        actions = await catalog.get_preview_actions(post_id)
    response.headers.update(_PREVIEW_HEADERS)
    return PreviewDetail(
        card=PreviewCard.from_product(product, status=status),
        can_contact=actions.seller is not None,
        can_open_source=actions.channel is not None,
    )


@app.get(PREVIEW_ACTION_ROUTE, include_in_schema=False)
async def preview_telegram(
    post_id: UUID, action: PreviewAction, request: Request
) -> Response:
    async with _panel_snapshot(request) as catalog:
        actions = await catalog.get_preview_actions(post_id)
    target = actions.seller if action == "seller" else actions.channel
    if target is None:
        raise _preview_not_found()
    return RedirectResponse(target, status_code=303, headers=_PREVIEW_HEADERS)


@app.get(PREVIEW_PHOTO_ROUTE, include_in_schema=False)
async def preview_photo(
    request: Request, size: PreviewPhotoSize = "original"
) -> Response:
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    ref = parse_preview_photo_path(request.url.path)
    if ref is None or not _private_preview_enabled(request):
        return Response(status_code=404, headers=headers)
    async with _catalog_snapshot(panel=True) as catalog:
        key = await catalog.get_preview_photo_key(*ref)
    if key is None:
        return Response(status_code=404, headers=headers)
    # Release the read-only DB snapshot before the bounded network call to S3.
    image = await run_in_threadpool(read_preview_photo, key, preview=size == "preview")
    if image is None:
        return Response(status_code=502, headers=headers)
    return Response(image, media_type="image/jpeg", headers=headers)


@app.get("/api/v1/products/{post_id}")
async def get_product(post_id: UUID, catalog: Catalog, response: Response) -> Product:
    product = await catalog.get_product(post_id)
    log.debug(
        "catalog.product",
        post_id=post_id,
        outcome="found" if product is not None else "not_found_or_hidden",
    )
    if product is None:
        raise HTTPException(
            status_code=404,
            detail="Product not found",
            headers={"Cache-Control": "no-store"},
        )
    response.headers["Cache-Control"] = "no-store"
    return product


@app.get("/api/v1/categories")
async def list_categories(
    catalog: Catalog, response: Response
) -> list[CatalogCategory]:
    response.headers["Cache-Control"] = "no-store"
    categories = await catalog.list_categories()
    log.debug("catalog.categories", outcome="listed", count=len(categories))
    return categories
