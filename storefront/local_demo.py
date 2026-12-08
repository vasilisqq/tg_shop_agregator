"""Loopback-only storefront preview with fictional listings and bundled photos."""

from argparse import ArgumentParser
from asyncio import sleep
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from io import BytesIO
from typing import Annotated
from uuid import NAMESPACE_URL, UUID, uuid5

import uvicorn
from fastapi import FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from starlette.concurrency import run_in_threadpool
from starlette.types import Scope

from worker.schemas.catalog import PreviewAction
from worker.schemas.storefront import (
    PHOTO_ROUTE,
    PRODUCT_ROUTE,
    PRODUCTS_ROUTE,
    TELEGRAM_ROUTE,
    StorefrontCard,
    StorefrontCategory,
    StorefrontDetail,
    StorefrontFilters,
    StorefrontPage,
    StorefrontPhotoSize,
    StorefrontPrice,
    StorefrontQuery,
)
from worker.storefront_pages import ASSETS, render_product
from worker.storefront_stats import EVENTS_ROUTE

CATEGORIES: dict[int, tuple[int | None, str]] = {
    1: (None, "Верхняя одежда"),
    2: (None, "Верх"),
    3: (None, "Брюки"),
    4: (None, "Обувь"),
    5: (None, "Аксессуары"),
    11: (1, "Кожанка"),
    12: (1, "Тренч"),
    21: (2, "Худи"),
    22: (2, "Свитер"),
    23: (2, "Футболка"),
    31: (3, "Карго"),
    32: (3, "Брюки широкие"),
    41: (4, "Кроссовки"),
    42: (4, "Ботинки"),
    51: (5, "Рюкзак"),
    52: (5, "Шапка"),
    53: (5, "Очки"),
}
SAMPLES = (
    (
        "leather",
        "Кожаная куртка",
        "NULL FORM",
        11,
        24900,
        ["M"],
        "Плечи 47 см\nДлина 64 см",
    ),
    (
        "runner",
        "Кроссовки Runner 01",
        "NORTH SIGNAL",
        41,
        11900,
        ["42"],
        "Стелька 27 см",
    ),
    ("trench", "Длинный тренч", "MUTE EDITION", 12, 18500, ["S", "M"], "Длина 119 см"),
    (
        "rolltop",
        "Рюкзак Rolltop",
        "OBJECT SYSTEM",
        51,
        7800,
        ["Единый"],
        "42 × 28 × 14 см",
    ),
    ("hoodie", "Худи Heavyweight", None, 21, 8600, ["L", "XL"], None),
    ("cargo", "Брюки Utility Cargo", "DISTRICT 09", 31, 9900, ["32", "34"], None),
    ("combat", "Ботинки Combat", "NORTH SIGNAL", 42, 15600, ["43"], "Стелька 28 см"),
    ("knit", "Шерстяной свитер", "MUTE EDITION", 22, 6400, ["M"], None),
    ("beanie", "Шапка Rib Knit", None, 52, 2900, ["Единый"], None),
    ("tee", "Футболка Box Fit", "DISTRICT 09", 23, 3500, ["L"], None),
    ("frames", "Очки Frame 02", "OBJECT SYSTEM", 53, 4600, ["Единый"], None),
    ("wide", "Свободные брюки", "MUTE EDITION", 32, 7200, ["S"], None),
)
ROLLTOP_DESCRIPTION = """Это тестовая карточка, не предложение о продаже. Длинное описание добавлено, чтобы проверить, как карточка выглядит, когда текст занимает больше места, чем фотографии.

Рюкзак Rolltop показан в спокойной, лаконичной стилистике. На общем кадре удобнее оценивать силуэт, а на более близких — рассматривать детали. Верх, который сворачивается, здесь интересен тем, как он меняет форму рюкзака: это проще заметить, перелистывая снимки, чем по одному общему виду.

В примере объявления полезно разделять впечатление от вещи и то, что можно проверить по фотографии. Если хочется описать оттенок, стоит помнить, что он зависит от освещения и экрана. Если речь о видимой детали, лучше пояснить, где именно её искать на снимке, чем повторять общие слова из названия.

Отдельный абзац можно посвятить состоянию: что заметно сразу, какие места стоит рассмотреть крупным планом и почему общий вид не заменяет дополнительный кадр. Здесь это пример структуры, а не оценка реального рюкзака. Числовые параметры оставлены в разделе «Замеры», чтобы их было легко найти отдельно от текста.

Ещё один вопрос, который возникает при выборе рюкзака, — как он будет выглядеть в повседневном использовании. По снимкам можно составить представление о пропорциях, но лучше не делать выводов о вместимости без сверки с замерами. Это особенно важно, если нужно носить вещи определённого формата каждый день.

На широком экране можно начать с галереи слева и затем дочитать описание справа. Если окно низкое, нижние абзацы должны оставаться доступными при обычной прокрутке страницы. Узкое окно, наоборот, должно сохранять привычный порядок: сначала фотографии, затем вся информация о товаре.

При увеличении масштаба браузера строки станут короче, но абзацы должны оставаться раздельными. Можно сравнить, как переносятся длинные предложения при изменении ширины окна, а затем открыть любое фото на весь экран и вернуться к месту, где остановилось чтение.

Конец тестового описания."""
ACTION_LABELS = {"seller": "Написать продавцу", "channel": "Посмотреть в канале"}
NO_STORE = {"Cache-Control": "no-store"}


@dataclass(frozen=True, slots=True)
class DemoLot:
    asset: str
    category_id: int
    price: int
    detail: StorefrontDetail


def _make_lot(
    asset: str,
    name: str,
    brand: str | None,
    category_id: int,
    price: int,
    sizes: list[str],
    measures: str | None,
) -> tuple[UUID, DemoLot]:
    post_id = uuid5(NAMESPACE_URL, f"storefront-local-demo/{asset}")
    photos = [
        PHOTO_ROUTE.format(post_id=post_id, position=n, revision=f"{n:024x}")
        for n in (1, 2, 3)
    ]
    price_value = StorefrontPrice(amount=Decimal(price), currency="RUB")
    card = StorefrontCard(
        id=post_id,
        brand=brand,
        category=CATEGORIES[category_id][1],
        price=price_value.display(),
        price_value=price_value,
        price_change=None,
        size=sizes,
        sales=[],
        cover=photos[0] + "?size=cover",
    )
    detail = StorefrontDetail(
        card=card,
        name=name,
        measures=measures,
        photos=photos,
        description=ROLLTOP_DESCRIPTION
        if asset == "rolltop"
        else "Тестовая карточка. Не является предложением о продаже.",
        can_contact=True,
        can_open_source=True,
    )
    return post_id, DemoLot(asset, category_id, price, detail)


LOTS = dict(_make_lot(*sample) for sample in SAMPLES)


class DemoScripts(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers.update(NO_STORE)
        return response


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
app.mount("/js", DemoScripts(directory=ASSETS / "js"))


def _get_lot(post_id: UUID) -> DemoLot:
    lot = LOTS.get(post_id)
    if lot is None:
        raise HTTPException(status_code=404, detail="Not found")
    return lot


def _category_matches(category_id: int, lot: DemoLot) -> bool:
    current: int | None = lot.category_id
    while current is not None:
        if current == category_id:
            return True
        current = CATEGORIES[current][0]
    return False


def _matches(lot: DemoLot, query: StorefrontQuery) -> bool:
    card = lot.detail.card
    searchable = " ".join(
        part
        for part in (lot.detail.name, card.brand, card.category, *card.size)
        if part
    ).casefold()
    return not (
        (query.q and not all(word in searchable for word in query.q.casefold().split()))
        or (query.category_id and not _category_matches(query.category_id, lot))
        or (query.brand and query.brand.casefold() != (card.brand or "").casefold())
        or (query.unbranded and card.brand is not None)
        or (
            query.size
            and query.size.casefold() not in {size.casefold() for size in card.size}
        )
        or query.currency not in (None, "RUB")
        or (query.min_price is not None and lot.price < query.min_price)
        or (query.max_price is not None and lot.price > query.max_price)
    )


@app.get("/healthz")
def health() -> Response:
    return Response(status_code=204)


@app.post(EVENTS_ROUTE, status_code=204)
def discard_event() -> Response:
    return Response(status_code=204, headers=NO_STORE)


@app.api_route("/", methods=["GET", "HEAD"])
def index() -> FileResponse:
    return FileResponse(ASSETS / "index.html", media_type="text/html", headers=NO_STORE)


@app.api_route("/styles.css", methods=["GET", "HEAD"])
def styles() -> FileResponse:
    return FileResponse(ASSETS / "styles.css", media_type="text/css", headers=NO_STORE)


@app.get("/assets/catalog.svg")
def icon() -> FileResponse:
    return FileResponse(ASSETS / "assets" / "catalog.svg", media_type="image/svg+xml")


@app.get("/products/{post_id:uuid}", response_class=HTMLResponse)
def product_page(post_id: UUID, request: Request) -> HTMLResponse:
    lot = LOTS.get(post_id)
    status = 200 if lot else 404
    return HTMLResponse(
        render_product(
            request.query_params, lot.detail if lot else None, status=status
        ),
        status_code=status,
        headers=NO_STORE,
    )


@app.get(PRODUCTS_ROUTE)
async def products(query: Annotated[StorefrontQuery, Query()]) -> StorefrontPage:
    await sleep(0.24)  # Leave enough time to preview the loading indicator.
    matches = [lot for lot in LOTS.values() if _matches(lot, query)]
    if query.sort in ("price_asc", "price_desc"):
        matches.sort(key=lambda lot: lot.price, reverse=query.sort == "price_desc")
    elif query.sort == "oldest":
        matches.reverse()
    end = query.offset + query.limit
    return StorefrontPage(
        items=[lot.detail.card for lot in matches[query.offset : end]],
        next_offset=end if end < len(matches) else None,
    )


@app.get("/api/v1/filters")
def filters() -> StorefrontFilters:
    categories = []
    for category_id, (parent, name) in CATEGORIES.items():
        cards = [
            lot.detail.card
            for lot in LOTS.values()
            if _category_matches(category_id, lot)
        ]
        if not cards:
            continue
        categories.append(
            StorefrontCategory(
                id=category_id,
                parent_id=parent,
                name=name,
                sizes=sorted({size for card in cards for size in card.size}),
                brands=sorted({brand for card in cards if (brand := card.brand)}),
                has_unbranded=any(card.brand is None for card in cards),
            )
        )
    return StorefrontFilters(
        categories=categories,
        brands=sorted(
            {brand for lot in LOTS.values() if (brand := lot.detail.card.brand)}
        ),
        has_unbranded=any(lot.detail.card.brand is None for lot in LOTS.values()),
    )


@app.get(PRODUCT_ROUTE)
def product(post_id: UUID) -> StorefrontDetail:
    return _get_lot(post_id).detail


@app.get(TELEGRAM_ROUTE, response_class=PlainTextResponse)
def telegram(post_id: UUID, action: PreviewAction) -> PlainTextResponse:
    _get_lot(post_id)
    return PlainTextResponse(
        f"Тестовое действие «{ACTION_LABELS[action]}». Telegram не открывается.",
        headers=NO_STORE,
    )


@lru_cache(maxsize=96)
def _jpeg(asset: str, position: int, size: StorefrontPhotoSize) -> bytes:
    with Image.open(ASSETS / "assets" / "photos" / f"{asset}-640.webp") as source:
        image = source.convert("RGB")
    w, h = image.size
    if position == 2:
        image = image.crop((w // 12, h // 4, w * 11 // 12, h * 3 // 4))
    elif position == 3:
        image = image.crop((w // 4, h // 5, w * 3 // 4, h * 4 // 5))
    if size == "cover":
        image = ImageOps.fit(image, (416, 520))
    elif size == "preview":
        image.thumbnail((480, 480))
    with BytesIO() as output:
        image.save(output, "JPEG", quality=91 if size == "original" else 78)
        return output.getvalue()


@app.get(PHOTO_ROUTE)
async def photo(
    post_id: UUID,
    position: Annotated[int, Path(ge=1)],
    revision: Annotated[str, Path(pattern=r"^[0-9a-f]{24}$")],
    size: StorefrontPhotoSize = "preview",
) -> Response:
    lot = _get_lot(post_id)
    if position > len(lot.detail.photos) or revision != f"{position:024x}":
        return Response(status_code=404, headers=NO_STORE)
    await sleep(0.3 if size == "original" else 0.16)
    image = await run_in_threadpool(_jpeg, lot.asset, position, size)
    return Response(image, media_type="image/jpeg", headers=NO_STORE)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args()
    uvicorn.run(
        app, host="127.0.0.1", port=args.port, proxy_headers=False, access_log=False
    )
