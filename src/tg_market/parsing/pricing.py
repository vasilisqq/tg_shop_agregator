import calendar
import re
from datetime import UTC, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from tg_market.parsing.admission import _ADVERTISEMENT
from tg_market.parsing.product import (
    _CURRENT,
    _NOT_ITEM_PRICE,
    _ON_REQUEST,
    _price_context,
    _price_prefix,
)
from tg_market.parsing.text import _NUMBER, _amount_minor, parse_text
from tg_market.schemas.pricing import Discount, PriceQuote
from tg_market.schemas.types import as_utc

_RUBLES = re.compile(rf"(?<![\w.,])(?P<number>{_NUMBER})[ \t]*р\.?(?!\w)", re.I)
_REDUCED = r"(?:снижен[аоы]?|снизил[аи]?|снижаю|подешевел[ао]?)"
_BARE = re.compile(
    rf"\b(?:(?:цена|стоимость|теперь|сейчас|стало|отдам|отдаю|забирайте|price|now)"
    rf"[ \t]*(?:за|до)?[ \t]*[:=–—]?[ \t]*|{_REDUCED}\s+до\s*)(?P<label>{_NUMBER})(?!\w)"
    rf"|^[ \t]*(?P<line>{_NUMBER})[ \t]*[!🔥]*[ \t]*$",
    re.I | re.M,
)
_CHANGE = re.compile(
    r"\b(?:цен[ауы]|стоимость|теперь|сейчас|стало|сниж\w*|сниз\w*|подешев\w*|скидк\w*"
    r"|дешевле|минус"
    r"|отдам|отдаю|price|now)\b", re.I,
)
_REDUCED_TO = re.compile(rf"\b{_REDUCED}\s+до\s*$", re.I)
_RELATIVE_AMOUNT = re.compile(
    r"\b(?:скидк\w*(?:\s+(?:на|в\s+размере|составляет))?|"
    r"(?:сниж\w*|сниз\w*|подешев\w*|дешевле)\s+на|минус)\s*[:=–—-]?\s*$", re.I,
)
_NON_PRICE_SUFFIX = re.compile(
    r"\s*(?:%|процент\w*|см\b|cm\b|мм\b|mm\b|час\w*|дн\w*|дня\b|день\b)", re.I,
)
_CURRENCY_WORD = re.compile(
    r"\s*(?:евро|доллар\w*|фунт\w*|рубл\w*|юан\w*|лир\w*|тенге|грив\w*)\b", re.I,
)


def price_quote(text: str, *, reply: bool = False) -> PriceQuote | None:
    """Однозначная текущая сумма; вопросы, доставка и размеры не обновляют цену."""
    if reply and (_ADVERTISEMENT.search(text) or re.search(
        r"\?|\b(?:можно|если|хочу|хотел[аи]?|куплю|would|could)\b", text, re.I,
    )):
        return None
    candidates = []
    for item in parse_text(text)["price_candidates"]:
        candidates.append({**item, "end": item["offset"] + len(item["raw"]), "inherit": False})
    for pattern in (_RUBLES, _BARE):
        for match in pattern.finditer(text):
            group = "number" if pattern is _RUBLES else "label" if match["label"] else "line"
            start, end = match.span(group)
            if any(item["offset"] < end and start < item["end"] for item in candidates):
                continue
            if pattern is _BARE and group == "line" and not reply and match[group].isdigit():
                if int(match[group]) < 100:
                    continue
            candidates.append({
                "offset": start, "end": match.end() if pattern is _RUBLES else end,
                "raw": match.group() if pattern is _RUBLES else match[group],
                "amount_minor": _amount_minor(match[group]),
                "currency": "RUB" if pattern is _RUBLES else None,
                "inherit": pattern is _BARE,
            })
    eligible = []
    previous_end = 0
    for item in sorted(candidates, key=lambda item: item["offset"]):
        start, end = item["offset"], item["end"]
        prefix = _price_prefix(text, start, previous_end)
        reduced = bool(_REDUCED_TO.search(prefix))
        allowed = _price_context(text, start, end, previous_end, allow_to=reduced)
        previous_end = end
        if not allowed or _NOT_ITEM_PRICE.search(prefix) or _NON_PRICE_SUFFIX.match(text[end:]):
            continue
        if _RELATIVE_AMOUNT.search(prefix) or re.match(
            r"\s*(?:дешевле|скидк\w*)\b", text[end:], re.I,
        ):
            continue
        if re.search(r"(?:https?://|t\.me/|@)\S*$", text[:start], re.I):
            continue
        eligible.append({**item, "current": reduced or bool(_CURRENT.search(prefix))})
    if not eligible:
        requested = _ON_REQUEST.search(text)
        if requested:
            return PriceQuote(on_request=True, raw=requested.group())
        if re.search(r"\b(?:достав\w*|пересыл\w*|размер\w*|замер\w*)\b", text, re.I):
            return None
        # Сохраняем неоднозначное объявление изменения, чтобы оно не прошло незамеченным.
        if reply and _CHANGE.search(text) and re.search(r"\d", text):
            return PriceQuote(raw=text, issues=("ambiguous_price_update",))
        return None
    values = {(item["amount_minor"], item["currency"]) for item in eligible}
    selected = eligible[-1]
    if len(values) > 1 and not selected["current"]:
        return PriceQuote(raw=text, issues=("multiple_prices",))
    amount = selected["amount_minor"]
    if selected["inherit"] and _CURRENCY_WORD.match(text[selected["end"]:]):
        word = _CURRENCY_WORD.match(text[selected["end"]:]).group().strip().lower()
        if word == "евро":
            selected["currency"], selected["inherit"] = "EUR", False
        else:
            return PriceQuote(raw=text, issues=("unknown_currency",))
    if amount is None or int(amount) > 2**63 - 1:
        return PriceQuote(raw=selected["raw"], issues=(
            "unknown_currency" if selected["currency"] is None else "ambiguous_money_format",
        ))
    return PriceQuote(
        amount_minor=amount, currency=selected["currency"],
        currency_inheritable=selected["inherit"], raw=selected["raw"],
    )


_SCOPE = re.compile(
    r"\b(?:на\s+(?:абсолютно\s+)?всё|на\s+(?:абсолютно\s+)?все(?=\s*(?:$|[\d%:!,.-]|"
    r"(?:до|по|сегодня|завтра|скидк\w*)\b))|все\s+(?:товары|вещи|позиции|лоты)|"
    r"вс[её]м?\s+(?:товарам|вещам|позициям|лотам)|весь\s+ассортимент|всего\s+ассортимента|"
    r"всю\s+одежду|all\s+(?:items|products)|everything)\b", re.I,
)
_DISCOUNT_WORD = re.compile(r"\b(?:скидк\w*|распродаж\w*|дешевле|discount|off)\b", re.I)
_CANCEL = re.compile(
    r"\b(?:акци[яи]|скидк[аи]|распродажа)\s+(?:больше\s+не\s+действу\w*|"
    r"(?:уже\s+)?(?:отменен\w*|отменён\w*|закончил\w*|завершен\w*|завершён\w*|оконч\w*))"
    r"|\b(?:отменяем|отменены|отменены\s+все)\s+скидки\b", re.I,
)
_PERCENT = re.compile(r"(?<![\w.,])(?P<value>\d+(?:[.,]\d+)?)\s*(?:%|процент\w*)", re.I)
_CONDITIONAL = re.compile(
    r"\?|\b(?:кроме|исключ\w*|промокод\w*|выбранн\w*|некотор\w*|если|при\s+(?:покупке|заказе)"
    r"|от\s+\d|до\s+\d+(?:[.,]\d+)?\s*%|up\s+to|selected|except)\b"
    r"|\bдо\s+\d+(?:[.,]\d+)?\s*%|\d\s*[-–—]\s*\d+(?:[.,]\d+)?\s*%", re.I,
)
_ADVERT = re.compile(r"\b(?:реклам\w*|розыгрыш\w*|подписывай\w*|sponsored|giveaway)\b", re.I)
_MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
_WEEKDAYS = {
    "понедельника": 0, "понедельник": 0, "вторника": 1, "вторник": 1,
    "среды": 2, "среду": 2, "среда": 2, "четверга": 3, "четверг": 3,
    "пятницы": 4, "пятницу": 4, "пятница": 4, "субботы": 5, "субботу": 5, "суббота": 5,
    "воскресенья": 6, "воскресенье": 6,
}
_DAY = (
    rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}[./]\d{{1,2}}(?:[./]\d{{2,4}})?|"
    rf"\d{{1,2}}\s+(?:{'|'.join(_MONTHS)})(?:\s+\d{{4}})?|"
    rf"сегодня|завтра|послезавтра|полуночи|конца\s+(?:дня|недели|месяца)|{'|'.join(_WEEKDAYS)})\b"
)
_CLOCK = r"\d{1,2}:\d{2}"
_ENDPOINT = rf"(?:{_DAY}(?:,?\s+(?:(?:в|до)\s+)?{_CLOCK})?|{_CLOCK})(?![\d.:/])"
_INDEFINITE = re.compile(
    r"\b(?:бессрочно|без\s+(?:срока|ограничения\s+срока)|до\s+(?:отмены|особого\s+"
    r"(?:объявления|распоряжения)))\b", re.I,
)
_END_CUE = r"(?:до|по|заканчивается|закончится|завершится|окончание\s*(?:акции)?\s*:?)"


def _local_datetime(day, clock: time, zone) -> datetime:
    local = datetime.combine(day, clock, tzinfo=zone)
    if (
        local.utcoffset() != local.replace(fold=1).utcoffset()
        or local.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != local.replace(tzinfo=None)
    ):
        raise ValueError("Неоднозначное местное время")
    return local.astimezone(UTC)


def _endpoint(value: str, anchor: datetime, zone, *, end: bool) -> datetime:
    value = value.strip().lower()
    clock_match = re.search(rf"(?:,?\s+(?:(?:в|до)\s+)?)?({_CLOCK})$", value)
    midnight = clock_match is not None and clock_match[1] == "24:00"
    clock = time.min if midnight else (
        time.fromisoformat(clock_match[1].zfill(5)) if clock_match else None
    )
    date_text = value[:clock_match.start()].strip() if clock_match else value
    day = anchor.astimezone(zone).date()
    if date_text in {"сегодня", "завтра", "послезавтра"}:
        day += timedelta(days={"сегодня": 0, "завтра": 1, "послезавтра": 2}[date_text])
    elif date_text in _WEEKDAYS:
        day += timedelta(days=(_WEEKDAYS[date_text] - day.weekday()) % 7)
    elif date_text.startswith("конца"):
        if date_text.endswith("недели"):
            day += timedelta(days=6 - day.weekday())
        elif date_text.endswith("месяца"):
            day = day.replace(day=calendar.monthrange(day.year, day.month)[1])
    elif date_text and date_text != "полуночи":
        year = None
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text):
            parsed = datetime.strptime(date_text, "%Y-%m-%d").date()
            year = parsed.year
        else:
            parts = re.split(r"[./\s]+", date_text)
            month = _MONTHS[parts[1]] if parts[1] in _MONTHS else int(parts[1])
            if len(parts) == 3:
                year = int(parts[2])
                if year < 100:
                    year += 2000
            parsed = day.replace(year=year or day.year, month=month, day=int(parts[0]))
        # В декабрьском объявлении «до 02.01» относится к наступающему январю.
        if year is None and (day - parsed).days > 180:
            parsed = parsed.replace(year=parsed.year + 1)
        day = parsed
    if (clock is None and end) or midnight:
        day += timedelta(days=1)
    return _local_datetime(day, clock or time.min, zone)


def _window(text: str, published_at: datetime, zone: ZoneInfo) -> dict:
    anchor = as_utc(published_at)
    explicit = None
    if re.search(r"\b(?:мск|msk)\b", text, re.I):
        zone = ZoneInfo("Europe/Moscow")
    else:
        explicit = re.search(r"\b(?:UTC|GMT)(?:\s*([+-])(\d{1,2})(?::(\d{2}))?)?\b", text, re.I)
        if explicit:
            hours, minutes = int(explicit[2] or 0), int(explicit[3] or 0)
            if hours > 14 or minutes > 59:
                return dict(starts_at=anchor, end_kind="unresolved", issues=("unknown_timezone",))
            offset = timedelta(hours=hours, minutes=minutes)
            zone = timezone(-offset if explicit[1] == "-" else offset)
    start = re.search(rf"\b(?:с|со)\s+({_ENDPOINT})", text, re.I)
    finish = re.search(rf"\b{_END_CUE}\s+({_ENDPOINT})", text, re.I)
    indefinite = bool(_INDEFINITE.search(text))
    duration = re.search(
        r"\b(?:на|в\s+течение|действует)\s+(\d+)\s*(час\w*|день|дня|дней|сутки|суток|недел\w*)",
        text, re.I,
    )
    # Убираем уже разобранные условия, сохраняя позиции остальных фрагментов.
    # «До 20%» ограничивает размер скидки, а не её срок.
    remaining = text
    percentages = re.finditer(rf"(?:\b(?:от|до)\s+)?{_PERCENT.pattern}", text, re.I)
    for match in (start, finish, duration, explicit, *percentages):
        if match is not None:
            remaining = remaining[:match.start()] + " " * len(match.group()) + remaining[
                match.end():
            ]
    day_hint = re.search(
        rf"\bтолько\s+(?:(?:в|во)\s+)?(?P<day>{_DAY})"
        r"|\b(?P<relative>сегодня|завтра|послезавтра)\b", remaining, re.I,
    )
    period = re.search(r"\b(?:весь\s+день|всю\s+неделю|весь\s+месяц)\b", remaining, re.I)
    starts_at, ends_at, end_kind, issues = anchor, None, "unspecified", []
    try:
        day_anchor = _endpoint(
            day_hint["day"] or day_hint["relative"], anchor, zone, end=False,
        ) if day_hint else anchor
        if start:
            starts_at = _endpoint(
                start[1], day_anchor if re.fullmatch(_CLOCK, start[1]) else anchor, zone, end=False,
            )
        elif day_hint:
            starts_at = max(anchor, day_anchor)
        if finish and not indefinite:
            ends_at = _endpoint(
                finish[1], starts_at if re.fullmatch(_CLOCK, finish[1]) else anchor, zone, end=True,
            )
        elif duration and not indefinite:
            number = int(duration[1])
            unit = duration[2].lower()
            delta = timedelta(hours=number) if unit.startswith("час") else timedelta(
                days=number * (7 if unit.startswith("недел") else 1),
            )
            ends_at = starts_at + delta
        elif period and not indefinite:
            unit = {"день": "дня", "неделю": "недели", "месяц": "месяца"}[
                period.group().lower().split()[-1]
            ]
            ends_at = _endpoint(f"конца {unit}", starts_at, zone, end=True)
        elif day_hint and not indefinite:
            ends_at = _endpoint(day_hint["day"] or day_hint["relative"], anchor, zone, end=True)
        if ends_at is not None:
            end_kind = "resolved"
            if ends_at <= starts_at:
                issues.append("invalid_discount_window")
        if not indefinite:
            for match in (day_hint, period):
                if match is not None:
                    remaining = remaining[:match.start()] + " " * len(match.group()) + remaining[
                        match.end():
                    ]
            if re.search(
                rf"\b{_END_CUE}\b|{_DAY}|{_CLOCK}|\b(?:только\s+(?:на|в|во)|в\s+течение|на\s+выходных|"
                r"на\s+\d+|ограниченное\s+время|на\s+(?:\w+\s+)?(?:день|дня|дней|сутки|недел\w*))\b",
                remaining, re.I,
            ):
                end_kind = "unresolved"
                issues.append("unresolved_deadline")
        if not start and re.search(
            r"\b(?:с|со)\s+(?:\d|следующ\w*|выходн\w*|понедельник\w*)", remaining, re.I,
        ):
            issues.append("unresolved_start")
    except (ValueError, OverflowError):
        end_kind = "unresolved"
        issues.append("unresolved_deadline")
    return dict(
        starts_at=starts_at, ends_at=ends_at, end_kind=end_kind, issues=tuple(issues),
    )


def channel_discount(
    text: str, published_at: datetime, zone: ZoneInfo, *, allow_implicit_cancel: bool = True,
) -> Discount | None:
    """Отловить общее объявление, сохранив неоднозначные условия без применения скидки."""
    if _ADVERT.search(text):
        return None
    if (
        _CANCEL.search(text) and (allow_implicit_cancel or _SCOPE.search(text))
        and not re.search(r"\?|\bесли\b", text, re.I)
    ):
        return Discount(kind="cancelled", raw=text, **_window(text, published_at, zone))
    percentages = list(_PERCENT.finditer(text))
    marked = _DISCOUNT_WORD.search(text) or re.search(r"(?:[-−]|\bминус)\s*\d", text, re.I)
    if not _SCOPE.search(text) or not marked:
        return None
    window = _window(text, published_at, zone)
    issues = list(window.pop("issues"))
    if _CONDITIONAL.search(text):
        issues.append("conditional_discount")
    values = {Decimal(match["value"].replace(",", ".")) for match in percentages}
    kind, percent, amount, currency = "unknown", None, None, None
    if len(values) == 1:
        value = values.pop()
        if 0 < value <= 100:
            kind, percent = "percent", format(value.normalize(), "f")
        else:
            issues.append("invalid_discount")
    elif values:
        issues.append("multiple_discounts")
    else:
        money = parse_text(text)["price_candidates"]
        if len(money) == 1 and money[0]["currency"] and money[0]["amount_minor"]:
            candidate = money[0]
            if 0 < int(candidate["amount_minor"]) <= 2**63 - 1:
                kind, amount, currency = "amount", candidate["amount_minor"], candidate["currency"]
        if kind == "unknown":
            issues.append("unknown_discount")
    return Discount(
        kind=kind, percent=percent, amount_minor=amount, currency=currency,
        raw=text, issues=tuple(dict.fromkeys(issues)), **window,
    )
