"""Public storefront process. It does not mount or call the operator API."""

from asyncio import Semaphore, Task, create_task, shield, timeout
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from sqlite3 import Error as SQLiteError
from typing import Annotated
from uuid import UUID

from asyncpg.exceptions import PostgresError
from fastapi import FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.concurrency import run_in_threadpool
from starlette.staticfiles import StaticFiles

from worker.catalog_http import CatalogRequestLog
from worker.catalog_telegram import valid_telegram_redirect
from worker.observability import EventLogger, configure_logging
from worker.preview_storage import cached_storefront_photo, read_storefront_photo
from worker.repositories.storefront_repo import StorefrontRepository
from worker.schemas.catalog import PreviewAction
from worker.schemas.storefront import (
    PHOTO_ROUTE,
    PRODUCT_ROUTE,
    PRODUCTS_ROUTE,
    TELEGRAM_ROUTE,
    StorefrontDetail,
    StorefrontFilters,
    StorefrontPage,
    StorefrontPhotoSize,
    StorefrontQuery,
)
from worker.settings import StorefrontDatabaseSettings, catalog_settings
from worker.storefront_pages import ASSETS, render_product
from worker.storefront_stats import (
    EVENT_HEADER,
    EVENTS_ROUTE,
    StorefrontEvent,
    initialize_stats,
    record_event,
    stats_path,
)

log = EventLogger(__name__)
_TELEGRAM_LINK_HEADER = "X-Storefront-Telegram-Link"
_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    ),
}


class _PhotoLoader:
    """Coalesce work per source, after each request's own access check."""

    def __init__(self):
        self._slots = Semaphore(4)
        self._pending: dict[str, tuple[StorefrontPhotoSize, Task[bytes | None]]] = {}

    async def read(self, key: str, size: StorefrontPhotoSize) -> bytes | None:
        while (cached := cached_storefront_photo(key, size)) is None:
            pending = self._pending.get(key)
            if pending is None:
                work = create_task(self._render(key, size))
                self._pending[key] = (size, work)
                # A cancelled buyer request must not cancel work that others are using.
                return await shield(work)
            other_size, work = pending
            image = await shield(work)
            if size == other_size:
                return image
            # A different rendition can now reuse the source bytes.
        return cached

    async def _render(self, key: str, size: StorefrontPhotoSize) -> bytes | None:
        try:
            async with timeout(2):
                await self._slots.acquire()
            try:
                return await run_in_threadpool(read_storefront_photo, key, size=size)
            finally:
                self._slots.release()
        finally:
            self._pending.pop(key, None)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging("storefront")
    app.state.catalog = catalog_settings()
    engine = create_async_engine(
        StorefrontDatabaseSettings.from_env().database_url,
        hide_parameters=True,
        pool_size=4,
        max_overflow=0,
        pool_timeout=2,
        pool_pre_ping=True,
        connect_args={"timeout": 3, "server_settings": {"statement_timeout": "4000"}},
    )
    app.state.sessions = async_sessionmaker(engine, expire_on_commit=False)
    app.state.photos = _PhotoLoader()
    app.state.stats_path = stats_path()
    app.state.stats_slot = Semaphore(1)
    try:
        if app.state.stats_path is not None:
            try:
                await run_in_threadpool(initialize_stats, app.state.stats_path)
            except (OSError, SQLiteError) as error:
                log.warning(
                    "storefront.stats",
                    outcome="unavailable",
                    error_type=type(error).__name__,
                )
        yield
    finally:
        await engine.dispose()


app = FastAPI(
    title="Storefront",
    lifespan=_lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    redirect_slashes=False,
)
app.add_middleware(
    CatalogRequestLog,
    logger=log,
    headers=_HEADERS,
    quiet_routes=("/healthz", EVENTS_ROUTE),
)
app.mount("/js", StaticFiles(directory=ASSETS / "js"), name="storefront-scripts")


@app.exception_handler(RequestValidationError)
async def _invalid_request(
    _request: Request, _error: RequestValidationError
) -> JSONResponse:
    return JSONResponse({"detail": "Invalid request"}, status_code=422)


@asynccontextmanager
async def _snapshot(request: Request) -> AsyncIterator[StorefrontRepository]:
    settings = request.app.state.catalog
    sessions = request.app.state.sessions
    try:
        async with timeout(6), sessions() as db:
            await db.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            )
            yield StorefrontRepository(
                db, settings.CATALOG_CHANNEL_IDS, settings.S3_PUBLIC_BASE_URL
            )
    except (TimeoutError, OSError, PostgresError, DBAPIError, PoolTimeout) as error:
        log.warning(
            "storefront.database",
            outcome="unavailable",
            error_type=type(error).__name__,
        )
        raise HTTPException(status_code=503, detail="Catalog unavailable") from None


@app.get("/healthz")
async def health(request: Request) -> Response:
    async with _snapshot(request) as catalog:
        await catalog.db.execute(text("SELECT id FROM posts LIMIT 1"))
    return Response(status_code=204)


@app.api_route("/", methods=["GET", "HEAD"])
async def index() -> FileResponse:
    return FileResponse(ASSETS / "index.html", media_type="text/html")


@app.api_route("/styles.css", methods=["GET", "HEAD"])
async def styles() -> FileResponse:
    return FileResponse(
        ASSETS / "styles.css",
        media_type="text/css",
        headers={"Cache-Control": "no-cache"},
    )


@app.api_route("/assets/catalog.svg", methods=["GET", "HEAD"])
async def icon() -> FileResponse:
    return FileResponse(ASSETS / "assets" / "catalog.svg", media_type="image/svg+xml")


@app.get("/products/{post_id:uuid}", response_class=HTMLResponse)
async def product_page(post_id: UUID, request: Request) -> HTMLResponse:
    try:
        async with _snapshot(request) as catalog:
            detail = await catalog.detail(post_id)
    except HTTPException as error:
        if error.status_code != 503:
            raise
        return HTMLResponse(
            render_product(request.query_params, None, status=503), status_code=503
        )
    status = 200 if detail is not None else 404
    return HTMLResponse(
        render_product(request.query_params, detail, status=status), status_code=status
    )


@app.get(PRODUCTS_ROUTE)
async def products(
    query: Annotated[StorefrontQuery, Query()], request: Request
) -> StorefrontPage:
    async with _snapshot(request) as catalog:
        return await catalog.page(query)


@app.get("/api/v1/filters")
async def filters(request: Request) -> StorefrontFilters:
    async with _snapshot(request) as catalog:
        return await catalog.filters()


@app.post(EVENTS_ROUTE, status_code=204)
async def storefront_event(request: Request) -> Response:
    # A custom header needs a CORS preflight from other origins; this app does not
    # allow it. Legacy WebViews may omit Fetch Metadata. No body or IDs are needed.
    headers = request.headers
    purpose = f"{headers.get('sec-purpose', '')} {headers.get('purpose', '')}".lower()
    if (
        headers.get("sec-fetch-site", "same-origin") != "same-origin"
        or "prefetch" in purpose
        or "prerender" in purpose
    ):
        return Response(status_code=403)
    try:
        event = StorefrontEvent(headers.get(EVENT_HEADER, ""))
    except ValueError:
        return Response(status_code=400)
    path = getattr(request.app.state, "stats_path", None)
    if path is not None:
        day = datetime.now(UTC).date()
        # Keep a burst of events from occupying the catalog DB pool or all of the
        # threads used for files and galleries. The buyer flow does not await this.
        try:
            async with timeout(1), request.app.state.stats_slot:
                await run_in_threadpool(record_event, path, event, day)
        except (OSError, SQLiteError, TimeoutError) as error:
            log.warning(
                "storefront.stats",
                outcome="not_recorded",
                error_type=type(error).__name__,
            )
            return Response(status_code=503)
    return Response(status_code=204)


@app.get(PRODUCT_ROUTE)
async def product(post_id: UUID, request: Request) -> StorefrontDetail:
    async with _snapshot(request) as catalog:
        detail = await catalog.detail(post_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Not found")
    return detail


@app.get(TELEGRAM_ROUTE)
async def telegram(post_id: UUID, action: PreviewAction, request: Request) -> Response:
    async with _snapshot(request) as catalog:
        actions = await catalog.telegram_actions(post_id)
    target = actions.seller if action == "seller" else actions.channel
    if target is None or not valid_telegram_redirect(target, action, public_only=True):
        raise HTTPException(status_code=404, detail="Not found")
    headers = {"Vary": _TELEGRAM_LINK_HEADER} if action == "seller" else {}
    if action == "seller" and request.headers.get(_TELEGRAM_LINK_HEADER) == "1":
        # Fetch cannot read Location on a manual redirect. Give the same checked
        # URL to the native Telegram bridge without putting contacts in card data.
        headers[_TELEGRAM_LINK_HEADER] = target
        return Response(status_code=204, headers=headers)
    return RedirectResponse(target, status_code=303, headers=headers)


@app.get(PHOTO_ROUTE)
async def photo(
    post_id: UUID,
    position: Annotated[int, Path(ge=1, le=2**31 - 1)],
    revision: Annotated[str, Path(pattern=r"^[0-9a-f]{24}$")],
    request: Request,
    size: StorefrontPhotoSize = "preview",
) -> Response:
    async with _snapshot(request) as catalog:
        key = await catalog.photo_key(post_id, position, revision)
    if key is None:
        return Response(status_code=404)
    # Authorize every request, even a cache hit, and don't hold a DB connection during S3 IO.
    loader: _PhotoLoader = request.app.state.photos
    try:
        image = await loader.read(key, size)
    except TimeoutError:
        return Response(status_code=503)
    if image is None:
        return Response(status_code=502)
    return Response(image, media_type="image/jpeg")
