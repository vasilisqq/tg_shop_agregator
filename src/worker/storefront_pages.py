"""The public lot page works as a link, including before gallery JS loads."""

from collections.abc import Mapping
from functools import cache
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import urlencode

from worker.schemas.storefront import TELEGRAM_ROUTE, StorefrontDetail

ASSETS = Path(__file__).resolve().parents[2] / "storefront" / "public"
_FILTERS = ("q", "category", "brand", "size", "min", "max", "sort")
_SHORT_MEASURE_LIMIT = 48


@cache
def _template() -> Template:
    return Template((ASSETS / "product.html").read_text(encoding="utf-8"))


def _gallery(photos: list[str]) -> str:
    if not photos:
        return '<div class="product-media photo-placeholder">Нет фото</div>'
    first = escape(photos[0])
    entries = "".join(f'<span data-preview="{escape(url)}"></span>' for url in photos)
    single = " data-single" if len(photos) == 1 else ""
    return (
        '<figure class="product-gallery" id="product-gallery" aria-label="Фотографии товара">'
        '<div class="photo-carousel">'
        f'<div class="product-media photo-strip"{single}><div class="photo-strip-track">'
        f'<a class="photo-strip-item" href="{first}?size=original" '
        f'aria-label="Открыть фото 1 из {len(photos)} на весь экран">'
        '<img decoding="async" fetchpriority="high" draggable="false" '
        f'src="{first}" alt="Фото 1 из {len(photos)}"></a>'
        f"</div></div></div><template>{entries}</template></figure>"
    )


def _product_content(detail: StorefrontDetail) -> tuple[str, str]:
    card = detail.card
    title = detail.name or card.category or card.brand or "Объявление"
    category = (
        f'<p class="product-category">{escape(card.category)}</p>'
        if card.category and card.category.casefold() != title.casefold()
        else ""
    )
    brand = (
        f'<p class="product-brand"><span>Бренд</span> <strong>{escape(card.brand)}</strong></p>'
        if card.brand and card.brand.casefold() != title.casefold()
        else ""
    )
    price = escape(card.price or "Итоговая цена не указана")
    change = (
        f'<p class="price-change">Изменение: {escape(card.price_change)}</p>'
        if card.price_change and not card.price
        else ""
    )
    badges = "".join(f"<li>Акция {escape(sale)}</li>" for sale in card.sales)
    sales = (
        f'<ul class="product-sizes sale-chips" role="list">{badges}</ul>'
        if badges
        else ""
    )
    actions = []
    if detail.can_contact:
        href = TELEGRAM_ROUTE.format(post_id=card.id, action="seller")
        actions.append(
            f'<a class="button button-primary" href="{href}">'
            '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">'
            '<path d="M5 4h14a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H9l-4 4v-4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM8 9h8m-8 4h5"/>'
            "</svg><span>Написать продавцу</span></a>"
        )
    if detail.can_open_source:
        href = TELEGRAM_ROUTE.format(post_id=card.id, action="channel")
        actions.append(
            f'<a class="button" href="{href}">'
            '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">'
            '<path d="M13 4h7v7M20 4l-9 9m9 2v4a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h4"/>'
            "</svg><span>Посмотреть в канале</span></a>"
        )
    links = (
        f'<nav class="product-actions" aria-label="Открыть в Telegram">{"".join(actions)}</nav>'
        if actions
        else ""
    )
    sizes = "".join(f"<li>{escape(size)}</li>" for size in card.size)
    size_row = (
        f'<div class="product-size-group"><h2>Размеры</h2>'
        f'<ul class="product-sizes" role="list">{sizes}</ul></div>'
        if sizes
        else ""
    )
    short_measures = long_measures = ""
    if measure_text := detail.measures:
        row = f'<div class="product-measures"><h2>Замеры</h2><p>{escape(measure_text)}</p></div>'
        if len(measure_text) <= _SHORT_MEASURE_LIMIT and measure_text.splitlines() == [measure_text]:
            short_measures = row
        else:
            long_measures = row
    description = (
        f'<div class="product-description"><h2>Описание</h2><p>{escape(detail.description)}</p></div>'
        if detail.description
        else ""
    )
    details = (
        f'<div class="product-details">{long_measures}{description}</div>'
        if long_measures or description
        else ""
    )
    return title, (
        f'<article class="product-layout"><div class="product-overview">{_gallery(detail.photos)}'
        f'<div class="product-info">{category}<h1>{escape(title)}</h1>{brand}'
        f'<p class="product-price">{price}</p>{change}{sales}{links}{size_row}{short_measures}</div></div>'
        f"{details}</article>"
    )


def render_product(
    params: Mapping[str, str], detail: StorefrontDetail | None, *, status: int = 200
) -> str:
    query = urlencode([(key, params[key]) for key in _FILTERS if key in params])
    if detail is not None:
        title, main = _product_content(detail)
    else:
        if status == 404:
            title = "Объявление уже неактуально"
            description = "Возможно, товар уже продан или ссылка больше не действует."
            retry = ""
        else:
            title = "Не удалось загрузить товар"
            description = "Попробуйте ещё раз чуть позже."
            retry = '<a class="button" href="">Повторить</a>'
        main = f'<section class="empty-state"><h1 class="section-title">{title}</h1><p>{description}</p>{retry}</section>'
    return _template().substitute(
        title=escape(title),
        back=escape(f"/?{query}" if query else "/"),
        startup_hidden="" if detail and detail.photos else " hidden",
        content=main,
    )
