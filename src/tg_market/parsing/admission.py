import re

from tg_market.parsing.product import has_sale_price
from tg_market.schemas.post import PostData

# Признаки рекламы канала/услуг, а не обычные условия продажи («торг», «доставка»).
_ADVERTISEMENT = re.compile(
    r"\b(?:реклам\w*|розыгрыш\w*|промокод\w*|giveaway|sponsored)\b"
    r"|\b(?:подпиш\w*|подписыва\w*)\b"
    r"|\b(?:вступай\w*|заходи\w*|переходи\w*)\s+(?:в|на)\s+(?:наш\w*\s+)?"
    r"(?:канал|чат|групп\w*|сайт)\b"
    r"|\b(?:рекоменду\w*|совету\w*)\s+(?:вам\s+)?(?:канал|магазин)\b"
    r"|\b(?:subscribe|join)\s+(?:(?:to|our|the)\s+)*(?:channel|group)\b",
    re.I,
)
_OTHER_PRODUCT = re.compile(
    r"\b(?:айфон\w*|iphone|ipad|macbook|смартфон\w*|ноутбук\w*|телевизор\w*"
    r"|наушник\w*|видеокарт\w*|playstation|xbox|самокат\w*|велосипед\w*"
    r"|криптовалют\w*|биткоин\w*|ставки\s+на\s+спорт|онлайн[ -]курс\w*)\b",
    re.I,
)


def post_rejection_reason(post: PostData) -> str | None:
    """Предварительный отбор лотов по фото и подписям целой публикации."""
    if not post.photos:
        return "no_photo"
    if _ADVERTISEMENT.search(post.text):
        return "advertisement"
    if _OTHER_PRODUCT.search(post.text):
        return "non_clothing"
    if not has_sale_price(post.text):
        return "no_sale_price"
    return None
