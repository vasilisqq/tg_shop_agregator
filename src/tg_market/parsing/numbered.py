import re
from dataclasses import dataclass

from tg_market.parsing.product import _ON_REQUEST, has_sale_price
from tg_market.parsing.text import _NUMBER, availability_signal, parse_text

_MARKER = re.compile(r"(?<!\S)(?P<number>[1-9]\d{0,2})(?:\)|\.(?=\s))[ \t]*")
_SELECTOR = re.compile(
    r"^\s*(?:(?:(?:по|на|для)\s+)?(?:товар[ау]?|позици[яию]|лот[ау]?)\s*(?:[№#]\s*)?"
    r"|[№#]\s*)(?P<label>[1-9]\d{0,2})\b[ \t:–—-]*"
    r"|^[ \t]*(?P<number>[1-9]\d{0,2})(?:\)|\.(?=\s))[ \t]*", re.I | re.M,
)


@dataclass(frozen=True)
class NumberedSection:
    number: int
    body: str
    text: str


@dataclass(frozen=True)
class NumberedSplit:
    sections: tuple[NumberedSection, ...]
    issues: tuple[str, ...] = ()


def numbered_sections(text: str, *, known: bool = False) -> NumberedSplit | None:
    """Выделить товарные пункты; обычный список замеров/условий не разбивает лот."""
    markers = list(_MARKER.finditer(text))
    if len(markers) < (1 if known else 2):
        return None
    common = text[:markers[0].start()].strip()
    sections = []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        body = text[marker.end():end].strip()
        sections.append(NumberedSection(
            int(marker["number"]), body, "\n\n".join(part for part in (common, body) if part),
        ))
    signals = [
        has_sale_price(section.body) or bool(_ON_REQUEST.search(section.body))
        or availability_signal(section.body) in {"sold", "reserved"}
        for section in sections
    ]
    if not known and sum(signals) < 2:
        return None
    issues = []
    if len({section.number for section in sections}) != len(sections):
        issues.append("duplicate_item_numbers")
    if any(not section.body for section in sections):
        issues.append("empty_item")
    if not known and not all(signals):
        issues.append("unconfirmed_items")
    return NumberedSplit(tuple(sections), tuple(issues))


def item_identity(body: str) -> str:
    """Точное текстовое основание без изменяемых цен и отметок о продаже."""
    text = body
    for candidate in reversed(parse_text(body)["price_candidates"]):
        start = candidate["offset"]
        text = text[:start] + " " + text[start + len(candidate["raw"]):]
    text = re.sub(
        rf"\b(?:цена|стоимость|теперь|сейчас|стало|price|now)\s*[:=–—-]?\s*{_NUMBER}",
        " ", text, flags=re.I,
    )
    text = re.sub(
        r"\b(?:продан[аоы]?|sold(?:\s+out)?|бронь|в\s+резерве|reserved|"
        r"(?:новая|старая)\s+цена|цена|стоимость|теперь|сейчас|стало)\b", " ", text, flags=re.I,
    )
    return " ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))


def reply_item(text: str) -> tuple[int | None, str, tuple[str, ...]]:
    """Явный номер в ответе относится к пункту общего поста, не к сумме цены."""
    selectors = list(_SELECTOR.finditer(text))
    if not selectors or selectors[0].start() != 0:
        return None, text, ()
    if len(selectors) != 1:
        return None, text, ("multiple_item_targets",)
    selector = selectors[0]
    return int(selector["label"] or selector["number"]), text[selector.end():], ()
