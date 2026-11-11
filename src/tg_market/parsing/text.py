import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from telethon import types

_MENTION = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_]{2,31})(?![\w])")
_LINK = re.compile(r"https?://[^\s<>]+|(?<![\w.])t\.me/[^\s<>]+", re.IGNORECASE)
_NUMBER = r"\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d+)*(?:[ \t]*[кkКK])?"
# Буквы О/o внутри числового токена встречаются в стилизованных ценниках.
# Такой токен должен начинаться с цифры и стоять рядом с явной валютой.
_MONEY_NUMBER = (
    r"\d[\dOoОо]*(?:[ \u00a0\u202f][\dOoОо]{3})*"
    r"(?:[.,][\dOoОо]+)*(?:[ \t]*[кkКK])?"
)
_CURRENCY = r"(?:₽|руб(?:\.|лей|ля)?|RUB|[рp]\.?|€|EUR|евро|USD|US\$|\$|£|GBP|BYN|KZT|₸|UAH|₴)"
_PRICE = re.compile(
    rf"(?<![\w.,])(?:(?P<before>{_CURRENCY})\s*(?P<prefix>{_MONEY_NUMBER})"
    rf"|(?P<suffix>{_MONEY_NUMBER})\s*(?P<after>{_CURRENCY}))(?!\w)", re.IGNORECASE
)
_CURRENCIES = {
    "₽": "RUB", "руб": "RUB", "руб.": "RUB", "рублей": "RUB", "рубля": "RUB",
    "р": "RUB", "р.": "RUB", "p": "RUB", "p.": "RUB", "rub": "RUB",
    "€": "EUR", "eur": "EUR", "евро": "EUR", "usd": "USD", "us$": "USD",
    "£": "GBP", "gbp": "GBP", "byn": "BYN", "kzt": "KZT", "₸": "KZT",
    "uah": "UAH", "₴": "UAH",
}


def _amount_minor(number: str) -> str | None:
    number = re.sub(r"[\s\u00a0\u202f]", "", number).lower()
    factor = Decimal(1000) if number.endswith(("к", "k")) else Decimal(1)
    number = number.rstrip("кk")
    if re.fullmatch(r"\d+(?:[.,]\d{1,2})?", number):
        number = number.replace(",", ".")
    elif factor == 1 and re.fullmatch(r"[1-9]\d{0,2}(?:\.\d{3})+(?:,\d{1,2})?", number):
        number = number.replace(".", "").replace(",", ".")
    elif factor == 1 and re.fullmatch(r"[1-9]\d{0,2}(?:,\d{3})+(?:\.\d{1,2})?", number):
        number = number.replace(",", "")
    else:
        return None
    try:
        minor = Decimal(number) * factor * 100
    except InvalidOperation:
        return None
    return str(int(minor)) if minor == minor.to_integral_value() else None


def group_prices(text: str, candidates: list[dict]) -> list[dict]:
    """Соседние цены через / образуют одну котировку в нескольких явных валютах."""
    groups = []
    for candidate in sorted(candidates, key=lambda item: item["offset"]):
        if groups:
            previous = groups[-1][-1]
            end = previous["offset"] + len(previous["raw"])
            if re.fullmatch(r"[ \t]*/[ \t]*", text[end:candidate["offset"]]):
                groups[-1].append(candidate)
                continue
        groups.append([candidate])
    result = []
    for group in groups:
        first, last = group[0], group[-1]
        end = last["offset"] + len(last["raw"])
        # Неразобранная половина «500 ₽/200JPY» или «500 ₽/700» не должна исчезнуть.
        partial = re.search(
            r"\d[\w., \t]*/[ \t]*$", text[max(0, first["offset"] - 100):first["offset"]],
        ) or re.match(r"[ \t]*/[ \t]*(?:[A-Za-zА-Яа-я$€£₽]{1,8}[ \t]*)?\d", text[end:])
        if len(group) == 1 and not partial:
            result.append(first)
            continue
        currencies = [item["currency"] for item in group]
        issue = None
        if partial or None in currencies:
            issue = "unknown_currency"
        elif len(currencies) != len(set(currencies)):
            issue = "multiple_prices"
        elif any(item["amount_minor"] is None or int(item["amount_minor"]) > 2**63 - 1
                 for item in group):
            issue = "ambiguous_money_format"
        result.append({
            **first, "raw": text[first["offset"]:end], "end": end,
            "amount_minor": None if issue else first["amount_minor"],
            "issues": (issue,) if issue else (),
            "alternatives": [] if issue else [
                {"amount_minor": item["amount_minor"], "currency": item["currency"]}
                for item in group[1:]
            ],
        })
    return result


def _entity_text(text: str, entity) -> str:
    if entity.offset < 0 or entity.length < 0:
        return ""
    encoded = text.encode("utf-16-le")
    try:
        return encoded[entity.offset * 2 : (entity.offset + entity.length) * 2].decode("utf-16-le")
    except UnicodeDecodeError:
        return ""


def availability_signal(text: str) -> str:
    normalized = text.casefold().replace("ё", "е")
    sold = bool(re.search(r"\b(?:продан[аоы]?|sold(?:\s+out)?)\b", normalized))
    available = bool(re.search(r"\b(?:в наличии|снова в продаже|бронь снята)\b", normalized))
    negative_sold = r"\b(?:не\s+продан[аоы]?|(?:не|not)\s+sold(?:\s+out)?)\b"
    not_sold = bool(re.search(negative_sold, normalized))
    reserved = bool(re.search(r"\b(?:бронь|в резерве|reserved)\b", normalized))
    if (sold or available or reserved) and re.search(
        r"\?|\b(?:если|возможно|частично|остал\w*|продано\s+\d|не\s+в\s+наличии"
        r"|не\s+в\s+резерве|не\s+бронь|not\s+reserved)\b", normalized
    ):
        return "ambiguous"
    if not_sold:
        normalized = re.sub(negative_sold, "", normalized)
        sold = bool(re.search(r"\b(?:продан[аоы]?|sold)\b", normalized))
        available = True
    if "бронь снята" in normalized:
        reserved = bool(re.search(r"\b(?:бронь|в резерве|reserved)\b", normalized.replace(
            "бронь снята", ""
        )))
    signals = [name for name, yes in (("sold", sold), ("available", available),
                                     ("reserved", reserved)) if yes]
    return signals[0] if len(signals) == 1 else "ambiguous" if signals else "unspecified"


def parse_text(text: str, entities=()) -> dict:
    """Extract candidates without choosing among competing prices or contacts."""
    mentions = {match.group(1).lower() for match in _MENTION.finditer(text)}
    links = {match.group().rstrip(".,!);]") for match in _LINK.finditer(text)}
    mentioned_user_ids = set()
    for entity in entities or ():
        if isinstance(entity, types.MessageEntityTextUrl):
            links.add(entity.url)
        elif isinstance(entity, types.MessageEntityMention):
            mention = _entity_text(text, entity).removeprefix("@")
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", mention):
                mentions.add(mention.lower())
        elif isinstance(entity, types.MessageEntityMentionName):
            mentioned_user_ids.add(str(entity.user_id))

    telegram_links = []
    for link in sorted(links):
        try:
            url = urlsplit(link if "://" in link else "https://" + link)
        except ValueError:
            continue
        if url.netloc.lower() not in {"t.me", "telegram.me"}:
            continue
        parts = [part for part in url.path.split("/") if part]
        if not parts:
            continue
        is_username = bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", parts[0]))
        kind = "username" if is_username and len(parts) == 1 else "post_or_invite"
        telegram_links.append({"url": link, "kind": kind})
        if kind == "username" and parts[0].lower() not in {"share", "proxy", "socks", "joinchat"}:
            mentions.add(parts[0].lower())

    candidates = []
    for match in _PRICE.finditer(text):
        symbol = match.group("before") or match.group("after")
        number = match.group("prefix") or match.group("suffix")
        currency = _CURRENCIES.get(symbol.lower())
        candidates.append({
            "raw": match.group(),
            "amount_minor": _amount_minor(number.translate(str.maketrans("OoОо", "0000")))
            if currency else None,
            "currency": currency,
            "offset": match.start(),
        })

    reasons = []
    if len(candidates) > 1:
        reasons.append("multiple_price_candidates")
    if any(item["amount_minor"] is None or item["currency"] is None for item in candidates):
        reasons.append("ambiguous_money_format_or_currency")
    if len(mentions) + len(mentioned_user_ids) > 1:
        reasons.append("multiple_contact_candidates")
    signal = availability_signal(text)
    if signal == "ambiguous":
        reasons.append("ambiguous_availability")
    return {
        "price_candidates": candidates,
        "price_on_request": bool(re.search(r"цен[ауы]\s+(?:в\s+лс|по\s+запросу)", text, re.I)),
        "contact_candidates": ["@" + name for name in sorted(mentions)],
        "mentioned_user_ids": sorted(mentioned_user_ids),
        "telegram_links": telegram_links,
        "availability_signal": signal,
        "review_reasons": reasons,
    }
