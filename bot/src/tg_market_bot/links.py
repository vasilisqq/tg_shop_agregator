import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from tg_market_bot.config import BotSettings

PRODUCT_CONTEXT = re.compile(r"p_[A-Za-z0-9_-]{1,62}")


def product_context(value: str | None) -> str | None:
    if value and PRODUCT_CONTEXT.fullmatch(value):
        return value
    return None


def mini_app_url(settings: BotSettings, context: str | None = None) -> str | None:
    if settings.mini_app_url is None:
        return None
    url = urlsplit(str(settings.mini_app_url))
    query = [(key, value) for key, value in parse_qsl(url.query, keep_blank_values=True)
             if key != "tgWebAppStartParam"]
    if context is not None:
        # Navigation hint for the frontend, not an authorization claim in signed initData.
        query.append(("tgWebAppStartParam", context))
    return urlunsplit(url._replace(query=urlencode(query)))


def catalog_keyboard(
    settings: BotSettings, context: str | None = None,
) -> InlineKeyboardMarkup | None:
    url = mini_app_url(settings, context)
    if url is None:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Открыть товар" if context else "Открыть каталог",
            web_app=WebAppInfo(url=url),
        ),
    ]])
