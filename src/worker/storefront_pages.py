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


@cache
def _template() -> Template:
    return Template((ASSETS / "product.html").read_text(encoding="utf-8"))


def _gallery(photos: list[str]) -> str:
    if not photos:
        return '<div class="product-media photo-placeholder">Нет фото</div>'
    first = escape(photos[0])
    entries = "".join(f'<span data-preview="{escape(url)}"></span>' for url in photos)
    return (
        '<figure class="product-gallery" id="product-gallery" aria-label="Фотографии товара">'
        '<div class="photo-carousel">'
        f'<a class="product-media" data-swipe href="{first}?size=original" '
        'aria-label="Открыть фото на весь экран">'
        '<span class="photo-frame"><img decoding="async" fetchpriority="high" '
        f'src="{first}" alt="Фото 1 из {len(photos)}"></span>'
        '<span class="photo-expand" aria-hidden="true"><svg class="icon" viewBox="0 0 24 24">'
        '<path d="M9 4H4v5m11-5h5v5m0 6v5h-5m-6 0H4v-5"/></svg></span></a>'
        f"</div><template>{entries}</template></figure>"
    )


def _product_content(detail: StorefrontDetail) -> tuple[str, str]:
    card = detail.card
    title = card.brand or card.category or "Объявление"
    category = (
        f'<p class="product-category">{escape(card.category)}</p>'
        if card.brand and card.category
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
            f'<a class="button button-primary" href="{href}">Написать продавцу</a>'
        )
    if detail.can_open_source:
        href = TELEGRAM_ROUTE.format(post_id=card.id, action="channel")
        actions.append(f'<a class="button" href="{href}">Посмотреть в канале</a>')
    links = (
        f'<nav class="product-actions" aria-label="Открыть в Telegram">{"".join(actions)}</nav>'
        if actions
        else ""
    )
    sizes = "".join(f"<li>{escape(size)}</li>" for size in card.size)
    size_row = (
        f'<div><h2>Размеры</h2><ul class="product-sizes" role="list">{sizes}</ul></div>'
        if sizes
        else ""
    )
    measures = (
        f"<div><h2>Замеры</h2><p>{escape(detail.measures)}</p></div>"
        if detail.measures
        else ""
    )
    specs = (
        f'<div class="product-specs">{size_row}{measures}</div>'
        if size_row or measures
        else ""
    )
    return title, (
        f'<article class="product-layout">{_gallery(detail.photos)}'
        f'<div class="product-info">{category}<h1>{escape(title)}</h1>'
        f'<p class="product-price">{price}</p>{change}{sales}{links}{specs}</div></article>'
    )


def render_product(
    params: Mapping[str, str], detail: StorefrontDetail | None, *, status: int = 200
) -> str:
    query = urlencode([(key, params[key]) for key in _FILTERS if key in params])
    if detail is not None:
        title, main = _product_content(detail)
    else:
        if status == 404:
            title = "Товар недоступен"
            description = "Объявление больше не показывается или ссылка неверна."
            retry = ""
        else:
            title = "Не удалось загрузить товар"
            description = "Попробуйте ещё раз чуть позже."
            retry = '<a class="button" href="">Повторить</a>'
        main = f'<section class="empty-state"><h1 class="section-title">{title}</h1><p>{description}</p>{retry}</section>'
    return _template().substitute(
        title=escape(title),
        back=escape(f"/?{query}" if query else "/"),
        content=main,
    )
