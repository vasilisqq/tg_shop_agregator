"""Read and render the private catalog preview without DB or provider credentials."""

from asyncio import timeout
from contextlib import asynccontextmanager
from html import escape
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from httpx import AsyncClient, HTTPError

from worker.catalog_telegram import valid_telegram_redirect
from worker.schemas.catalog import (
    ACTIVE_PREVIEW_ROUTE,
    JPEG_START,
    PREVIEW_ACTION_ROUTE,
    PREVIEW_CHANNELS_ROUTE,
    PREVIEW_DETAIL_ROUTE,
    PREVIEW_LIMIT,
    PREVIEW_PHOTO_MAX_BYTES,
    SOLD_PREVIEW_ROUTE,
    PreviewAction,
    PreviewCard,
    PreviewChannels,
    PreviewDetail,
    PreviewPage,
    PreviewPhotoSize,
    PreviewStatus,
    parse_preview_photo_path,
    photo_origin,
    preview_image_origin,
)

DEFAULT_CATALOG_ORIGIN = "http://127.0.0.1:8000"
DASHBOARD_CARDS = 6
CARD_DETAIL_ROUTE = "/catalog/{post_id}"
CARD_ACTION_ROUTE = f"{CARD_DETAIL_ROUTE}/telegram/{{action}}"
_MAX_RESPONSE_BYTES = 512 * 1024

CARD_STYLES = """
  .gallery { margin-block: 1.8rem; }
  .gallery-heading, .gallery-pages { display: flex; flex-wrap: wrap; gap: .6rem 1.4rem; align-items: baseline; }
  .gallery-heading h2 { margin: 0; }
  .gallery-tabs { margin-block: .65rem 1rem; }
  .gallery-tabs [aria-current="page"] { font-weight: 700; }
  .gallery-note { opacity: .8; }
  .channel-list { display: grid; gap: .75rem; list-style: none; margin: 1rem 0; padding: 0; }
  .channel-row { border: 1px solid #7c879a66; border-radius: .75rem; padding: .85rem 1rem; overflow-wrap: anywhere; }
  .channel-row small { display: block; margin-top: .35rem; opacity: .8; }
  .cards, .lot-detail {
    --card-surface: light-dark(#fff, #202630);
    --card-border: light-dark(#dce2ed, #404b5b);
    --card-image: light-dark(#eef1f7, #2a3240);
    --card-muted: light-dark(#505d71, #acbbcf);
    --action-primary: #1d54c5;
  }
  .cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 14rem), 1fr)); gap: 1rem; }
  .card, .lot-info { border: 1px solid var(--card-border); border-radius: 1rem; background: var(--card-surface); min-width: 0; }
  .card { display: flex; flex-direction: column; overflow: hidden; }
  .card-cover, .detail-cover {
    display: grid; place-items: center; position: relative; background: var(--card-image);
    color: var(--card-muted); text-decoration: none; text-align: center;
  }
  .card-cover { aspect-ratio: 4 / 5; flex: none; }
  .card-cover img, .detail-cover img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .card-cover:focus-visible { outline-offset: -4px; }
  .card-brand {
    position: absolute; inset-inline-start: .5rem; inset-block-end: .5rem; z-index: 1;
    box-sizing: border-box; max-inline-size: calc(100% - 1rem);
    padding: .25rem .55rem; border-radius: .55rem; color: #fff; background: #101622e6;
    font-size: .8125rem; font-weight: 700; line-height: 1.25; text-align: start;
  }
  .card-body {
    display: grid; grid-template-columns: minmax(0, 1fr); align-content: center;
    flex: 1; gap: .35rem; padding: 1rem; overflow-wrap: anywhere;
  }
  .card-body h3, .card-body p { margin: 0; }
  .card-meta-row { display: flex; align-items: baseline; gap: .5rem; }
  .card-meta-row h3 { min-inline-size: 0; flex: 1; }
  .card-brand, .card-heading, .card-sizes { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .card-heading {
    display: block; font-weight: 400; line-height: 1.4; text-decoration: none; text-underline-offset: .2em;
  }
  .card-heading:is(:hover, :focus-visible) { text-decoration: underline; }
  .card-sizes { margin-inline-start: auto; min-inline-size: 0; max-inline-size: 50%; line-height: 1.4; font-weight: 600; text-align: end; }
  .card-sizes:only-child { max-inline-size: 100%; }
  .card-meta { font-size: .875rem; color: var(--card-muted); }
  .lot-label { display: block; font-weight: 400; line-height: 1.4; }
  .lot-title { display: block; }
  .card-price { font-size: 1.25rem; font-weight: 700; white-space: pre-wrap; }
  .card-chip { display: inline-block; padding: .2rem .65rem; border-radius: 1rem; background: var(--card-image); margin: 0 .25rem .25rem 0; }
  .card-chips { display: flex; flex-wrap: wrap; gap: .25rem; }
  .card-body .card-chip { margin: 0; }
  .card-sale { background: #21865230; }
  .card-sold { background: #c46c1644; font-weight: 700; }
  .gallery-pages { margin-top: 1rem; }
  .lot-detail { max-width: 65rem; margin: 1.6rem auto; }
  .lot-back { display: inline-block; padding: .5rem 0; margin-bottom: .75rem; text-underline-offset: .2em; }
  .lot-layout { display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr); gap: 1.15rem; align-items: start; }
  .detail-gallery { min-width: 0; margin: 0; }
  .photo-carousel { position: relative; }
  .detail-cover { aspect-ratio: 4 / 3; border-radius: 1rem; overflow: hidden; }
  .detail-cover img { object-fit: contain; }
  button.detail-cover { inline-size: 100%; border: 0; padding: 0; font: inherit; cursor: zoom-in; }
  button.detail-cover:focus-visible { outline-offset: -3px; }
  [data-photo-swipe] { touch-action: pan-y pinch-zoom; user-select: none; }
  .photo-frame { position: absolute; inset: 0; pointer-events: none; }
  .photo-control, .photo-expand, .photo-count {
    position: absolute; color: #fff; background: #101622ed; border-radius: .7rem;
  }
  .photo-control {
    min-inline-size: 2.75rem; min-block-size: 2.75rem; padding: .35rem .7rem;
    border: 1px solid #ffffff60; font: inherit; cursor: pointer; touch-action: manipulation;
  }
  .photo-control:focus-visible { outline: 2px solid #fff; outline-offset: 2px; }
  .photo-prev, .photo-next, .photo-close { font-size: 1.65rem; line-height: 1; }
  .photo-prev, .photo-next { inset-block-start: 50%; transform: translateY(-50%); }
  .photo-prev { inset-inline-start: .55rem; }
  .photo-next { inset-inline-end: .55rem; }
  .photo-close, .photo-expand { inset-block-start: .55rem; inset-inline-end: .55rem; }
  .photo-expand { padding: .3rem .55rem; font-size: 1.1rem; line-height: 1; }
  .photo-count, .photo-retry { inset-inline-start: 50%; transform: translateX(-50%); }
  .photo-count { inset-block-end: .55rem; padding: .3rem .65rem; font-size: .8125rem; pointer-events: none; }
  .photo-retry { inset-block-start: calc(50% + 1rem); white-space: nowrap; }
  .photo-viewer {
    position: fixed; inset: 0; box-sizing: border-box; margin: 0; padding: 0; border: 0;
    width: 100%; height: 100%; height: 100dvh; max-width: none; max-height: none; overflow: hidden;
    background: #0b0e13; color: #fff; --card-muted: #d1d8e4;
  }
  .photo-viewer:not([open]) { display: none; }
  .photo-viewer::backdrop { background: #0b0e13; }
  :root:has(.photo-viewer[open]) { overflow: hidden; }
  .photo-viewer-stage {
    position: absolute; inset: 0; display: grid; place-items: center; text-align: center; touch-action: pinch-zoom;
  }
  .photo-viewer-stage img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; }
  .photo-viewer-stage [data-photo-error] { position: relative; padding: .3rem .65rem; border-radius: .6rem; background: #101622ed; }
  .lot-info { padding: clamp(1.15rem, 3vw, 2rem); overflow-wrap: anywhere; }
  .lot-info h1 { font-size: clamp(1.65rem, 4vw, 2.5rem); line-height: 1.1; margin: .25rem 0 .9rem; }
  .lot-info .lot-label + .lot-title { margin-top: .25rem; }
  .lot-info .card-price { font-size: clamp(1.5rem, 3vw, 2rem); margin: 1rem 0 .3rem; }
  .lot-specs { border-top: 1px solid var(--card-border); margin-top: 1rem; }
  .lot-specs h2 { font-size: 1rem; margin: 1rem 0 .45rem; }
  .lot-specs p { margin: 0; white-space: pre-wrap; }
  .lot-actions { display: grid; gap: .65rem; margin-top: 1.4rem; }
  .lot-action { padding: .85rem 1rem; text-align: center; text-decoration: none; font-weight: 700; border-radius: .8rem; }
  .lot-action-primary { background: var(--action-primary); color: #fff; }
  .lot-action-secondary { color: inherit; border: 1px solid var(--card-border); }
  .lot-action:hover { text-decoration: underline; }
  @media (max-width: 44rem) { .lot-layout { grid-template-columns: minmax(0, 1fr); } }
  @media (max-width: 34rem) {
    .cards { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .65rem; }
    .card-body { padding: .7rem; }
  }
"""

PHOTO_SCRIPT = """
(() => {
  const coverSelector = ".card-cover img[data-card-photo]";
  function setCoverError(image, failed) {
    image.hidden = failed;
    image.parentElement.querySelector("[data-photo-error]").hidden = !failed;
  }
  document.addEventListener("error", event => {
    if (event.target.matches?.(coverSelector)) setCoverError(event.target, true);
  }, true);
  document.addEventListener("load", event => {
    if (event.target.matches?.(coverSelector)) setCoverError(event.target, false);
  }, true);
  for (const image of document.querySelectorAll(coverSelector)) {
    if (image.complete && !image.naturalWidth) setCoverError(image, true);
  }

  function bindSwipe(stage, move) {
    let start;
    let swiped = false;
    stage.addEventListener("pointerdown", event => {
      if (!event.isPrimary) {
        start = null;
        return;
      }
      swiped = false;
      if (event.pointerType === "mouse") return;
      start = {id: event.pointerId, x: event.clientX, y: event.clientY};
    });
    stage.addEventListener("pointercancel", () => { start = null; });
    stage.addEventListener("pointerup", event => {
      if (start?.id !== event.pointerId) return;
      const dx = event.clientX - start.x;
      const dy = event.clientY - start.y;
      start = null;
      if (Math.abs(dx) >= 40 && Math.abs(dx) > Math.abs(dy) * 1.25) {
        swiped = true;
        move(dx < 0 ? 1 : -1);
      }
    });
    // A swipe should not also activate the photo button on touch browsers.
    stage.addEventListener("click", event => {
      if (swiped && event.detail > 0) event.stopImmediatePropagation();
    }, true);
  }

  const gallery = document.querySelector(".detail-gallery");
  if (!gallery) return;
  const carousel = gallery.querySelector(".photo-carousel");
  const dialog = gallery.querySelector(".photo-viewer");
  const entries = gallery.querySelector("template").content.querySelectorAll("[data-original]");
  const photos = Array.from(entries, (entry, n) => ({
    original: entry.dataset.original,
    preview: entry.dataset.preview,
    alt: `Фото ${n + 1} из ${entries.length}`,
    image: null,
  }));
  const [inline, fullscreen] = [carousel, dialog].map(container => ({
    container,
    stage: container.querySelector("[data-photo-swipe]"),
    frame: container.querySelector(".photo-frame"),
    count: container.querySelector(".photo-count"),
    error: container.querySelector("[data-photo-error]"),
    loading: container.querySelector("[data-photo-loading]"),
    retry: container.querySelector("[data-photo-retry]"),
  }));
  const opener = inline.stage;
  const closer = dialog.querySelector(".photo-close");
  const maxPendingPreviews = 3;
  let index = 0;
  let pending = 0;
  let originalImage = null;

  function requestImage(url, alt, priority) {
    const image = new Image();
    image.decoding = "async";
    image.fetchPriority = priority;
    image.alt = alt;
    image.src = url;
    return image;
  }

  function whenSettled(image) {
    if (image.complete) return Promise.resolve();
    return new Promise(resolve => {
      image.onload = image.onerror = () => {
        image.onload = image.onerror = null;
        resolve();
      };
    });
  }

  function photoState(image) {
    if (!image?.complete) return "loading";
    return image.naturalWidth ? "ready" : "error";
  }

  function paint() {
    const view = dialog.open ? fullscreen : inline;
    const preview = photos[index].image;
    const original = dialog.open ? originalImage : null;
    const previewState = photoState(preview);
    const originalState = original ? photoState(original) : null;
    const useOriginal = originalState === "ready";
    const shown = useOriginal ? original : preview;
    const state = originalState ?? previewState;
    if (shown) shown.hidden = !useOriginal && previewState !== "ready";
    if (view.frame.firstElementChild !== shown) {
      if (shown) view.frame.replaceChildren(shown);
      else view.frame.replaceChildren();
    }
    const count = `${index + 1} / ${photos.length}`;
    if (view.count && view.count.textContent !== count) view.count.textContent = count;
    view.loading.hidden = state !== "loading" || previewState === "ready";
    view.error.hidden = view.retry.hidden = state !== "error";
    if (!view.error.hidden && view === fullscreen) {
      view.error.textContent = original ? "Оригинал не загрузился" : "Фото не загрузилось";
    }
  }

  async function retainPreview(photo, image) {
    // Keep the actual image for this page; assigning its URL again may refetch a no-store JPEG.
    photo.image = image;
    pending += 1;
    await whenSettled(image);
    pending -= 1;
    if (photo === photos[index]) paint();
    preload();
  }

  function preload() {
    const current = photos[index];
    while (pending < maxPendingPreviews) {
      const next = current.image ? photos.find(photo => !photo.image) : current;
      if (!next) return;
      const priority = next === current ? "high" : "low";
      retainPreview(next, requestImage(next.preview, next.alt, priority));
    }
  }

  function discardOriginal() {
    originalImage?.removeAttribute("src");
    originalImage = null;
  }

  function showSelection(retry = false) {
    const photo = photos[index];
    discardOriginal();
    if (dialog.open && photo.original !== photo.preview) {
      const image = originalImage = requestImage(photo.original, photo.alt, "high");
      whenSettled(image).then(() => {
        if (originalImage === image && dialog.open) paint();
      });
    } else if (retry && photoState(photo.image) === "error") {
      photo.image = null;
    }
    preload();
    paint();
  }

  function move(step) {
    if (photos.length < 2) return;
    index = (index + step + photos.length) % photos.length;
    showSelection();
  }

  const initial = inline.frame.querySelector("img");
  initial.alt = photos[0].alt;
  retainPreview(photos[0], initial);
  preload();
  paint();
  opener.addEventListener("click", () => {
    dialog.showModal();
    showSelection();
  });
  closer.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    discardOriginal();
    fullscreen.frame.replaceChildren();
    paint();
    opener.focus({preventScroll: true});
  });
  for (const view of [inline, fullscreen]) {
    view.container.querySelector(".photo-prev")?.addEventListener("click", () => move(-1));
    view.container.querySelector(".photo-next")?.addEventListener("click", () => move(1));
    view.retry.addEventListener("click", () => {
      (view === fullscreen ? closer : opener).focus({preventScroll: true});
      showSelection(true);
    });
    bindSwipe(view.stage, move);
  }
  gallery.addEventListener("keydown", event => {
    if (photos.length < 2 || event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      event.preventDefault();
      move(event.key === "ArrowLeft" ? -1 : 1);
    }
  });
})();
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


@asynccontextmanager
async def _catalog_response(
    origin: str,
    path: str,
    *,
    seconds: int,
    params: dict[str, int | str] | None = None,
):
    async with (
        timeout(seconds),
        AsyncClient(trust_env=False, follow_redirects=False) as client,
        client.stream(
            "GET",
            f"{origin}{path}",
            params=params,
            headers={"Accept-Encoding": "identity"},
            timeout=seconds,
        ) as response,
    ):
        yield response


async def _read_catalog_body(
    origin: str | None,
    path: str,
    *,
    media_type: str,
    max_bytes: int,
    seconds: int,
    params: dict[str, int | str] | None = None,
) -> tuple[int, bytes | None]:
    if origin is None:
        return 503, None
    try:
        async with _catalog_response(
            origin, path, seconds=seconds, params=params
        ) as response:
            if response.status_code != 200:
                return response.status_code, None
            if (
                response.headers.get("Content-Type", "").partition(";")[0].lower()
                != media_type
                or response.headers.get("Content-Encoding", "identity").lower()
                != "identity"
            ):
                return 502, None
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > max_bytes:
                    return 502, None
                body.extend(chunk)
        return 200, bytes(body)
    except (HTTPError, TimeoutError):
        # The rest of the panel remains usable; no raw upstream response is shown or logged.
        return 503, None


async def read_catalog_preview(
    origin: str | None,
    limit: int,
    offset: int,
    *,
    status: PreviewStatus = "active",
    channel_id: int | None = None,
) -> PreviewPage | None:
    params: dict[str, int | str] = {"limit": limit, "offset": offset}
    if channel_id is not None:
        params["channel_id"] = channel_id
    _, body = await _read_catalog_body(
        origin,
        SOLD_PREVIEW_ROUTE if status == "sold" else ACTIVE_PREVIEW_ROUTE,
        params=params,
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


async def read_catalog_channels(origin: str | None) -> PreviewChannels | None:
    _, body = await _read_catalog_body(
        origin,
        PREVIEW_CHANNELS_ROUTE,
        media_type="application/json",
        max_bytes=_MAX_RESPONSE_BYTES,
        seconds=2,
    )
    if body is None:
        return None
    try:
        return PreviewChannels.model_validate_json(body)
    except ValueError:
        return None


async def read_catalog_detail(
    origin: str | None, post_id: UUID
) -> tuple[PreviewDetail | None, int]:
    status, body = await _read_catalog_body(
        origin,
        PREVIEW_DETAIL_ROUTE.format(post_id=post_id),
        media_type="application/json",
        max_bytes=_MAX_RESPONSE_BYTES,
        seconds=2,
    )
    if body is None:
        return None, 404 if status == 404 else 503
    try:
        detail = PreviewDetail.model_validate_json(body)
    except ValueError:
        return None, 503
    return (detail, 200) if detail.card.id == post_id else (None, 503)


async def read_catalog_telegram(
    origin: str | None, post_id: UUID, action: PreviewAction
) -> str | None:
    if origin is None:
        return None
    path = PREVIEW_ACTION_ROUTE.format(post_id=post_id, action=action)
    try:
        async with _catalog_response(origin, path, seconds=2) as response:
            if response.status_code == 303:
                target = response.headers.get("Location", "")
                if valid_telegram_redirect(target, action):
                    return target
    except (HTTPError, TimeoutError):
        pass
    return None


async def read_catalog_photo(
    origin: str | None, path: str, *, size: PreviewPhotoSize = "original"
) -> bytes | None:
    if parse_preview_photo_path(path) is None:
        return None
    _, body = await _read_catalog_body(
        origin,
        path,
        params={"size": size} if size == "preview" else None,
        media_type="image/jpeg",
        max_bytes=PREVIEW_PHOTO_MAX_BYTES,
        seconds=14,
    )
    return body if body is not None and body.startswith(JPEG_START) else None


def _preview_url(url: str) -> str:
    return f"{url}?size=preview" if parse_preview_photo_path(url) is not None else url


_PHOTO_ERROR = (
    '<span class="card-meta" data-photo-error hidden>Фото не загрузилось</span>'
)
_PHOTO_LOADING = (
    '<span class="card-meta" data-photo-loading hidden>Загрузка фото…</span>'
)


def _photo(url: str, *, primary: bool) -> str:
    src = escape(_preview_url(url), quote=True)
    priority = 'loading="eager" fetchpriority="high"' if primary else 'loading="lazy"'
    return f'<img src="{src}" {priority} decoding="async" alt="Фото 1" data-card-photo>'


def _title(card: PreviewCard) -> str:
    return escape(card.brand or card.category or "Объявление")


def _lot_heading(card: PreviewCard) -> str:
    category = (
        f'<span class="card-meta lot-label">{escape(card.category)}</span>'
        if card.category
        else ""
    )
    title = (
        f'<span class="lot-title">{_title(card)}</span>'
        if card.brand or not card.category
        else ""
    )
    return category + title


def _photos(card: PreviewCard) -> list[tuple[str, str]]:
    return [
        (photo.url, origin)
        for photo in card.photos
        if (origin := preview_image_origin(photo.url))
    ]


def _catalog_href(
    status: PreviewStatus = "active",
    channel_id: int | None = None,
    *,
    offset: int | None = None,
) -> str:
    params: dict[str, int | str] = {}
    if status == "sold":
        params["status"] = status
    if channel_id is not None:
        params["channel_id"] = channel_id
    if offset is not None:
        params["offset"] = offset
    return f"/catalog?{escape(urlencode(params))}" if params else "/catalog"


def render_channels(channels: PreviewChannels | None, *, configured: bool) -> str:
    heading = "<h1>Каналы</h1>"
    if not configured:
        return heading + "<p>Источник списка каналов не настроен.</p>"
    if channels is None:
        return (
            heading + "<p>Не удалось загрузить каналы. Попробуй обновить страницу.</p>"
        )
    if not channels.items:
        return (
            heading
            + "<p>Пока нет подключённых каналов. Добавь канал через <code>/join</code> в боте.</p>"
        )
    rows = []
    for channel in channels.items:
        link = _catalog_href(channel_id=channel.id)
        name = escape(channel.title.strip() or str(channel.id))
        username = channel.username.removeprefix("@")
        identity = (
            f"@{escape(username)} · {channel.id}" if username else str(channel.id)
        )
        state = "Отслеживается" if channel.live_enabled else "Ожидает /sync"
        rows.append(
            f'<li class="channel-row"><a href="{link}">{name}</a>'
            f"<small>{identity} · {state}</small></li>"
        )
    return heading + f'<ul class="channel-list">{"".join(rows)}</ul>'


def _card_metadata(card: PreviewCard, href: str) -> str:
    category = card.category or (None if card.brand else "Объявление")
    heading = (
        f'<h3><a class="card-heading card-meta" href="{href}">{escape(category)}</a></h3>'
        if category
        else ""
    )
    sizes = (
        f'<span class="card-sizes card-meta">{escape(" · ".join(card.size))}</span>'
        if card.size
        else ""
    )
    return (
        f'<div class="card-meta-row">{heading}{sizes}</div>' if heading or sizes else ""
    )


def _card(
    card: PreviewCard,
    origins: set[str],
    *,
    primary: bool,
    channel_id: int | None,
) -> str:
    photos = _photos(card)
    href = CARD_DETAIL_ROUTE.format(post_id=card.id)
    if channel_id is not None:
        href += f"?channel_id={channel_id}"
    if photos:
        origins.add(photos[0][1])
    cover = (
        f"{_photo(photos[0][0], primary=primary)}{_PHOTO_ERROR}"
        if photos
        else '<span class="card-meta">Нет фото</span>'
    )
    brand = (
        f'<span class="card-brand">{escape(card.brand)}</span>' if card.brand else ""
    )
    sales = _sale_chips(card)
    sale_badges = f'<p class="card-chips">{sales}</p>' if sales else ""
    return (
        f'<article class="card"><a class="card-cover" href="{href}" '
        f'aria-label="Открыть карточку: {_title(card)}">{cover}{brand}</a>'
        f'<div class="card-body">{_card_metadata(card, href)}'
        f"{_badge(card)}{_price(card)}{sale_badges}</div></article>"
    )


def _badge(card: PreviewCard) -> str:
    return (
        '<p><span class="card-chip card-sold">Продано</span></p>'
        if card.status == "sold"
        else ""
    )


def _price(card: PreviewCard) -> str:
    price = card.price or "Итоговая цена не указана"
    change = (
        f'<p class="card-meta">Изменение: {escape(card.price_change)}</p>'
        if card.price_change and not card.price
        else ""
    )
    return f'<p class="card-price">{escape(price)}</p>{change}'


def _size_chips(card: PreviewCard) -> str:
    return "".join(
        f'<span class="card-chip">{escape(size)}</span>' for size in card.size
    )


def _sale_chips(card: PreviewCard) -> str:
    return "".join(
        f'<span class="card-chip card-sale">Акция {escape(sale)}</span>'
        for sale in card.sales
    )


def _photo_controls(count: int) -> str:
    arrows = (
        '<button class="photo-control photo-prev" type="button" aria-label="Предыдущее фото">‹</button>'
        '<button class="photo-control photo-next" type="button" aria-label="Следующее фото">›</button>'
        f'<span class="photo-count" role="status">1 / {count}</span>'
        if count > 1
        else ""
    )
    return (
        f'{arrows}<button class="photo-control photo-retry" type="button" '
        "data-photo-retry hidden>Повторить загрузку</button>"
    )


def _detail_gallery(photos: list[tuple[str, str]]) -> str:
    if not photos:
        return '<div class="detail-cover card-meta">Нет фото</div>'
    entries = "".join(
        f'<span data-original="{escape(url, quote=True)}" '
        f'data-preview="{escape(_preview_url(url), quote=True)}"></span>'
        for url, _ in photos
    )
    first = _photo(photos[0][0], primary=True)
    controls = _photo_controls(len(photos))
    return (
        '<figure class="detail-gallery" aria-label="Фотографии товара">'
        '<div class="photo-carousel"><button class="detail-cover" type="button" data-photo-swipe '
        'aria-haspopup="dialog" aria-controls="photo-viewer" aria-label="Открыть фото на весь экран">'
        f'<span class="photo-frame">{first}</span>{_PHOTO_ERROR}{_PHOTO_LOADING}'
        f'<span class="photo-expand" aria-hidden="true">⛶</span></button>{controls}</div>'
        '<dialog class="photo-viewer" id="photo-viewer" aria-label="Полноэкранный просмотр фото">'
        '<div class="photo-viewer-stage" data-photo-swipe><span class="photo-frame"></span>'
        f'{_PHOTO_ERROR}{_PHOTO_LOADING}</div>{controls}<button class="photo-control photo-close" '
        'type="button" aria-label="Закрыть фото" autofocus>×</button></dialog>'
        f"<template>{entries}</template></figure>"
    )


def render_card_detail(
    detail: PreviewDetail, *, channel_id: int | None = None
) -> tuple[str, set[str]]:
    card = detail.card
    photos = _photos(card)
    back = _catalog_href(card.status, channel_id)
    sizes = _size_chips(card)
    sales = _sale_chips(card)
    specs = []
    if sizes:
        specs.append(f"<h2>Размеры</h2><p>{sizes}</p>")
    if card.measures:
        specs.append(f"<h2>Замеры</h2><p>{escape(card.measures)}</p>")
    measurements = (
        f'<section class="lot-specs">{"".join(specs)}</section>' if specs else ""
    )
    links = []
    if detail.can_contact and card.status == "active":
        seller = CARD_ACTION_ROUTE.format(post_id=card.id, action="seller")
        links.append(
            f'<a class="lot-action lot-action-primary" href="{seller}" rel="noreferrer">Написать продавцу</a>'
        )
    if detail.can_open_source:
        channel = CARD_ACTION_ROUTE.format(post_id=card.id, action="channel")
        links.append(
            f'<a class="lot-action lot-action-secondary" href="{channel}" rel="noreferrer">Посмотреть в канале</a>'
        )
    actions = (
        f'<nav class="lot-actions" aria-label="Открыть в Telegram">{"".join(links)}</nav>'
        if links
        else ""
    )
    sale_badges = f"<p>{sales}</p>" if sales else ""
    content = (
        f'<article class="lot-detail"><a class="lot-back" href="{back}">← К карточкам</a>'
        f'<div class="lot-layout">{_detail_gallery(photos)}<section class="lot-info">'
        f"<h1>{_lot_heading(card)}</h1>{_badge(card)}{_price(card)}{sale_badges}{actions}{measurements}"
        "</section></div></article>"
    )
    return content, {origin for _, origin in photos}


def render_gallery(
    page: PreviewPage | None,
    *,
    configured: bool,
    full: bool = False,
    offset: int = 0,
    status: PreviewStatus = "active",
    channel_id: int | None = None,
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
        active_link = _catalog_href(channel_id=channel_id)
        sold_link = _catalog_href("sold", channel_id)
        scope = (
            '<p class="gallery-note">Выбран один канал. '
            f'<a href="{_catalog_href(status)}">Карточки всех каналов</a></p>'
            if channel_id is not None
            else ""
        )
        heading = (
            '<h2 id="cards-title">Каталог</h2>'
            '<nav class="gallery-tabs" aria-label="Статус карточек">'
            f'<a href="{active_link}"{current if not sold else ""}>Активные</a>'
            f'<a href="{sold_link}"{current if sold else ""}>Проданные</a></nav>{scope}'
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
            note = "Нет доступных карточек."
        content = f'<p class="gallery-note">{note}</p>'
    else:
        rows = "".join(
            _card(item, origins, primary=index == 0, channel_id=channel_id)
            for index, item in enumerate(page.items)
        )
        label = "Только доступные в каталоге карточки; исходные сообщения и контакты скрыты."
        if sold:
            label = (
                "Сохранённые проданные карточки. Цена карточки не означает цену сделки."
            )
        elif not full:
            label = "Последние карточки из каталога."
        content = f'<p class="gallery-note">{label}</p><div class="cards">{rows}</div>'

    links = []
    if full and offset:
        prev_url = _catalog_href(
            status, channel_id, offset=max(0, offset - PREVIEW_LIMIT)
        )
        links.append(f'<a href="{prev_url}">← Назад</a>')
    if full and page is not None and page.has_more and offset + PREVIEW_LIMIT <= 10_000:
        next_url = _catalog_href(status, channel_id, offset=offset + PREVIEW_LIMIT)
        links.append(f'<a href="{next_url}">Дальше →</a>')
    pagination = (
        f'<nav class="gallery-pages" aria-label="Страницы каталога">{"".join(links)}</nav>'
        if links
        else ""
    )
    return (
        f'<section class="gallery" aria-labelledby="cards-title">{heading}{content}{pagination}</section>',
        origins,
    )
