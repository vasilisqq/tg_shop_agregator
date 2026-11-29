"""Read and render the private catalog preview without DB or provider credentials."""

from asyncio import timeout
from html import escape
from urllib.parse import urlsplit

from httpx import AsyncClient, HTTPError

from worker.schemas.catalog import PREVIEW_LIMIT, PreviewCard, PreviewPage, photo_origin

DEFAULT_CATALOG_ORIGIN = "http://127.0.0.1:8000"
DASHBOARD_CARDS = 6
_MAX_RESPONSE_BYTES = 512 * 1024

CARD_STYLES = """
  .gallery { margin-block: 1.8rem; }
  .gallery-heading, .gallery-pages { display: flex; flex-wrap: wrap; gap: .6rem 1.4rem; align-items: baseline; }
  .gallery-heading h2 { margin: 0; }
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


async def read_catalog_preview(
    origin: str | None, limit: int, offset: int
) -> PreviewPage | None:
    if origin is None:
        return None
    try:
        async with (
            timeout(2),
            AsyncClient(trust_env=False, follow_redirects=False) as client,
            client.stream(
                "GET",
                f"{origin}/api/v1/preview",
                params={"limit": limit, "offset": offset},
            ) as response,
        ):
            if response.status_code != 200:
                return None
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                    return None
                body.extend(chunk)
        page = PreviewPage.model_validate_json(bytes(body))
        return page if len(page.items) <= limit else None
    except (HTTPError, TimeoutError, ValueError):
        # The rest of the panel remains usable; no raw upstream response is shown or logged.
        return None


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
        if (origin := photo_origin(photo.url))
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
        f'<p class="card-price">{escape(price)}</p>{change}{chips}{measures}{count}</div></article>'
    )


def render_gallery(
    page: PreviewPage | None,
    *,
    configured: bool,
    full: bool = False,
    offset: int = 0,
) -> tuple[str, set[str]]:
    origins: set[str] = set()
    heading = (
        '<div class="gallery-heading"><h2 id="cards-title">Предпросмотр карточек</h2>'
        '<a href="/catalog">Все карточки</a></div>'
    )
    if full:
        heading = '<h2 id="cards-title">Каталог</h2>'

    if not configured:
        content = '<p class="gallery-note">Источник карточек не настроен.</p>'
    elif page is None:
        content = '<p class="gallery-note">API каталога недоступен. Это не означает, что карточек нет.</p>'
    elif not page.items:
        content = (
            '<p class="gallery-note">На этой странице нет карточек.</p>'
            if offset
            else '<p class="gallery-note">Нет доступных карточек. Проверь список каналов в CATALOG_CHANNEL_IDS и активность карточек.</p>'
        )
    else:
        rows = "".join(_card(item, origins, full=full) for item in page.items)
        label = "Только доступные в каталоге карточки; исходные сообщения и контакты скрыты."
        if not full:
            label = "Последние карточки из каталога."
        content = f'<p class="gallery-note">{label}</p><div class="cards">{rows}</div>'

    links = []
    if full and offset:
        links.append(
            f'<a href="/catalog?offset={max(0, offset - PREVIEW_LIMIT)}">← Назад</a>'
        )
    if full and page is not None and page.has_more and offset + PREVIEW_LIMIT <= 10_000:
        links.append(f'<a href="/catalog?offset={offset + PREVIEW_LIMIT}">Дальше →</a>')
    pagination = (
        f'<nav class="gallery-pages" aria-label="Страницы каталога">{"".join(links)}</nav>'
        if links
        else ""
    )
    return (
        f'<section class="gallery" aria-labelledby="cards-title">{heading}{content}{pagination}</section>',
        origins,
    )
