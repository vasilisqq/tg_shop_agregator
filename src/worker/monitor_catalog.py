"""Read and render the private catalog preview without DB or provider credentials."""

from asyncio import timeout
from html import escape
from urllib.parse import urlsplit

from httpx import AsyncClient, HTTPError

from worker.schemas.catalog import (
    JPEG_START,
    PREVIEW_LIMIT,
    PREVIEW_PHOTO_MAX_BYTES,
    PREVIEW_ROUTE,
    SOLD_PREVIEW_ROUTE,
    PreviewCard,
    PreviewPage,
    PreviewStatus,
    parse_preview_photo_path,
    photo_origin,
    preview_image_origin,
)

DEFAULT_CATALOG_ORIGIN = "http://127.0.0.1:8000"
DASHBOARD_CARDS = 6
_MAX_RESPONSE_BYTES = 512 * 1024

CARD_STYLES = """
  .gallery { margin-block: 1.8rem; }
  .gallery-heading, .gallery-pages { display: flex; flex-wrap: wrap; gap: .6rem 1.4rem; align-items: baseline; }
  .gallery-heading h2 { margin: 0; }
  .gallery-tabs { margin-block: .65rem 1rem; }
  .gallery-tabs [aria-current="page"] { font-weight: 700; }
  .gallery-note { opacity: .8; }
  .cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 15rem), 1fr)); gap: 1rem; }
  .card { border: 1px solid #7c879a66; border-radius: 1rem; overflow: hidden; min-width: 0; }
  .card-cover { display: grid; place-items: center; aspect-ratio: 4 / 5; background: #7c879a20; position: relative; }
  .card-cover img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .card-thumbs { display: flex; overflow-x: auto; gap: .4rem; padding: .5rem .8rem 0; }
  .card-thumbs img { display: block; width: 3.3rem; height: 3.3rem; object-fit: cover; border-radius: .4rem; }
  .card-body { padding: .85rem; overflow-wrap: anywhere; }
  .card-body h3, .card-body p { margin: 0 0 .55rem; }
  .card-meta { font-size: .875rem; opacity: .8; }
  .card-price { font-size: 1.25rem; font-weight: 700; white-space: pre-wrap; }
  .card-chip { display: inline-block; padding: .18rem .55rem; border-radius: 1rem; background: #7c879a22; margin: 0 .25rem .25rem 0; }
  .card-sale { background: #21865226; }
  .card-sold { background: #c46c1633; font-weight: 700; }
  .card-measures { white-space: pre-wrap; font-size: .875rem; }
  .gallery-pages { margin-top: 1rem; }
"""


def local_catalog_origin(value: str | None) -> str | None:
    if not value or not (origin := photo_origin(value)) or value.rstrip("/") != origin:
        return None
    # Don't let a page parameter or a proxy turn the operator panel into an HTTP relay.
    return (
        origin
        if urlsplit(origin).hostname in ("127.0.0.1", "localhost", "api")
        else None
    )


async def _read_catalog_body(
    origin: str | None,
    path: str,
    *,
    media_type: str,
    max_bytes: int,
    seconds: int,
    params: dict[str, int] | None = None,
) -> bytes | None:
    if origin is None:
        return None
    try:
        async with (
            timeout(seconds),
            AsyncClient(trust_env=False, follow_redirects=False) as client,
            client.stream(
                "GET",
                f"{origin}{path}",
                params=params,
                headers={"Accept-Encoding": "identity"},
            ) as response,
        ):
            if (
                response.status_code != 200
                or response.headers.get("Content-Type", "").partition(";")[0].lower()
                != media_type
                or response.headers.get("Content-Encoding", "identity").lower()
                != "identity"
            ):
                return None
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > max_bytes:
                    return None
                body.extend(chunk)
        return bytes(body)
    except (HTTPError, TimeoutError):
        # The rest of the panel remains usable; no raw upstream response is shown or logged.
        return None


async def read_catalog_preview(
    origin: str | None, limit: int, offset: int, *, status: PreviewStatus = "active"
) -> PreviewPage | None:
    body = await _read_catalog_body(
        origin,
        SOLD_PREVIEW_ROUTE if status == "sold" else PREVIEW_ROUTE,
        params={"limit": limit, "offset": offset},
        media_type="application/json",
        max_bytes=_MAX_RESPONSE_BYTES,
        seconds=2,
    )
    if body is None:
        return None
    try:
        page = PreviewPage.model_validate_json(body)
    except ValueError:
        return None
    if len(page.items) > limit or any(item.status != status for item in page.items):
        return None
    return page


async def read_catalog_photo(origin: str | None, path: str) -> bytes | None:
    if parse_preview_photo_path(path) is None:
        return None
    body = await _read_catalog_body(
        origin,
        path,
        media_type="image/jpeg",
        max_bytes=PREVIEW_PHOTO_MAX_BYTES,
        seconds=7,
    )
    return body if body is not None and body.startswith(JPEG_START) else None


def _photo(url: str, number: int, *, cover: bool) -> str:
    src = escape(url, quote=True)
    css = ' class="card-cover"' if cover else ""
    return (
        f'<a{css} href="{src}" target="_blank" rel="noopener noreferrer">'
        f'<img src="{src}" loading="lazy" decoding="async" alt="Фото {number}"></a>'
    )


def _card(card: PreviewCard, origins: set[str], *, full: bool) -> str:
    photos = [
        (photo.url, origin)
        for photo in card.photos
        if (origin := preview_image_origin(photo.url))
    ]
    shown = photos if full else photos[:1]
    origins.update(origin for _, origin in shown)
    cover = (
        _photo(shown[0][0], 1, cover=True)
        if shown
        else '<div class="card-cover card-meta">Нет фото</div>'
    )
    thumbs = "".join(
        _photo(url, n, cover=False) for n, (url, _) in enumerate(shown[1:], 2)
    )
    if thumbs:
        thumbs = (
            f'<div class="card-thumbs" aria-label="Дополнительные фото">{thumbs}</div>'
        )

    title = escape(card.name or "Без названия")
    brand = f'<p class="card-meta">{escape(card.brand)}</p>' if card.brand else ""
    badge = (
        '<p><span class="card-chip card-sold">Продано</span></p>'
        if card.status == "sold"
        else ""
    )
    price = card.price or "Итоговая цена не указана"
    change = (
        f'<p class="card-meta">Изменение: {escape(card.price_change)}</p>'
        if card.price_change and not card.price
        else ""
    )
    sizes = "".join(
        f'<span class="card-chip">{escape(size)}</span>' for size in card.size
    )
    sales = "".join(
        f'<span class="card-chip card-sale">Акция {escape(sale)}</span>'
        for sale in card.sales
    )
    measures = (
        f'<p class="card-measures">{escape(card.measures)}</p>'
        if full and card.measures
        else ""
    )
    count = f'<p class="card-meta">Фото: {len(photos)}</p>' if len(photos) > 1 else ""
    chips = f"<p>{sizes}{sales}</p>" if sizes or sales else ""
    return (
        f'<article class="card">{cover}{thumbs}<div class="card-body">{brand}<h3>{title}</h3>'
        f'{badge}<p class="card-price">{escape(price)}</p>{change}{chips}{measures}{count}</div></article>'
    )


def render_gallery(
    page: PreviewPage | None,
    *,
    configured: bool,
    full: bool = False,
    offset: int = 0,
    status: PreviewStatus = "active",
) -> tuple[str, set[str]]:
    origins: set[str] = set()
    sold = status == "sold"
    heading = (
        '<div class="gallery-heading"><h2 id="cards-title">Предпросмотр карточек</h2>'
        '<a href="/catalog">Все карточки</a><a href="/catalog?status=sold">Проданные</a>'
        '<a href="/">Обновить карточки</a></div>'
    )
    if full:
        current = ' aria-current="page"'
        heading = (
            '<h2 id="cards-title">Каталог</h2>'
            '<nav class="gallery-tabs" aria-label="Статус карточек">'
            f'<a href="/catalog"{current if not sold else ""}>Активные</a>'
            f'<a href="/catalog?status=sold"{current if sold else ""}>Проданные</a></nav>'
        )

    if not configured:
        content = '<p class="gallery-note">Источник карточек не настроен.</p>'
    elif page is None:
        content = '<p class="gallery-note">API каталога недоступен. Это не означает, что карточек нет.</p>'
    elif not page.items:
        if offset:
            note = "На этой странице нет карточек."
        elif sold:
            note = "Нет сохранённых проданных карточек."
        else:
            note = "Нет доступных карточек. Проверь список каналов в CATALOG_CHANNEL_IDS и активность карточек."
        content = f'<p class="gallery-note">{note}</p>'
    else:
        rows = "".join(_card(item, origins, full=full) for item in page.items)
        label = "Только доступные в каталоге карточки; исходные сообщения и контакты скрыты."
        if sold:
            label = (
                "Сохранённые проданные карточки. Цена карточки не означает цену сделки."
            )
        elif not full:
            label = "Последние карточки из каталога."
        content = f'<p class="gallery-note">{label}</p><div class="cards">{rows}</div>'

    links = []
    page_url = "/catalog?" + ("status=sold&amp;" if sold else "") + "offset="
    if full and offset:
        links.append(
            f'<a href="{page_url}{max(0, offset - PREVIEW_LIMIT)}">← Назад</a>'
        )
    if full and page is not None and page.has_more and offset + PREVIEW_LIMIT <= 10_000:
        links.append(f'<a href="{page_url}{offset + PREVIEW_LIMIT}">Дальше →</a>')
    pagination = (
        f'<nav class="gallery-pages" aria-label="Страницы каталога">{"".join(links)}</nav>'
        if links
        else ""
    )
    return (
        f'<section class="gallery" aria-labelledby="cards-title">{heading}{content}{pagination}</section>',
        origins,
    )
