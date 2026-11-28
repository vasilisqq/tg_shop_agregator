import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Literal
from zoneinfo import ZoneInfo

from worker.database.models import Channel, Post, PriceEvent
from worker.llm import analyze_text
from worker.observability import EventLogger
from worker.schemas.analysis import Price, Sale

log = EventLogger(__name__)

_LINK = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?"
    r"(?P<peer>c/[0-9]{1,19}|[a-z0-9_]+)/(?P<id>[0-9]{1,10})"
    r"(?P<query>\?[^#]*)?(?:#.*)?",
    re.IGNORECASE,
)
_URL = re.compile(
    r"(?<![\w./@])(?:https?://|tg://|(?:t\.me|telegram\.me)/)[^\s<>\[\]()]+",
    re.IGNORECASE,
)
_SIGN = "+-−"
_CURRENCY = (
    r"(?:[$€£¥₽₴₸]|\b(?:rub|eur|usd|byn|gbp|kzt|uah|руб(?:ль|ля|лей)?|р)\b|US\$)"
)
_SPELLED_PERCENT = re.compile(r"(?<=[0-9])[^\S\n]+процент(?:а|ов)?\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class PricingAnalysis:
    # None means the source was checked but contains no usable price or sale.
    event: PriceEvent | None


def _reference(
    text: str,
    channel: Channel,
    first_id: int,
    reply_ids: Collection[int],
    external_reply: bool,
) -> tuple[int | None, bool]:
    ids = set(reply_ids)
    blocked = external_reply
    for url in _URL.findall(text):
        if (match := _LINK.fullmatch(url.rstrip(".,;:!?"))) is None:
            continue
        if re.search(r"[?&]comment=", match["query"] or "", re.IGNORECASE):
            blocked = True
            continue
        peer = match["peer"].lower()
        if peer.startswith("c/"):
            own_channel = channel.id == -(10**12 + int(peer[2:]))
        else:
            own_channel = peer == channel.username.removeprefix("@").lower()
        if own_channel:
            ids.add(int(match["id"]))
        else:
            blocked = True
    if not blocked and len(ids) == 1:
        target = next(iter(ids))
        if 0 < target < first_id:
            return target, False
    no_reference = not ids and not blocked
    # An unusable reference is not the same as no reference: don't widen a sale's scope.
    reason = (
        "external_or_comment_reference"
        if blocked
        else "no_reference"
        if no_reference
        else "multiple_local_references"
        if len(ids) > 1
        else "target_not_older"
    )
    log.debug(
        "pricing.reference",
        outcome="unbound",
        reason=reason,
        channel_id=channel.id,
        message_id=first_id,
        local_targets=len(ids),
    )
    return None, no_reference


def _bound(
    value: date | datetime | None, zone: ZoneInfo, *, end: bool = False
) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        local = value if value.tzinfo is not None else value.replace(tzinfo=zone)
    else:
        # A plain ending date includes that whole day in the channel's timezone.
        local = datetime.combine(value, time.max if end else time.min, tzinfo=zone)
    return local.astimezone(UTC)


def _source_amount(text: str, value: str, *, signed: bool, sale: bool) -> str | None:
    text = re.sub(r"~~[^\n]*?~~", " ", _URL.sub(" ", text))
    amount = value.strip()
    if sale:
        # The model extracts the discount from the original post. Compare equivalent units
        # without changing the number or accepting a cap as a fixed discount.
        text = _SPELLED_PERCENT.sub("%", text)
        amount = _SPELLED_PERCENT.sub("%", amount)
    sign = amount[0] if amount and amount[0] in _SIGN else ""
    if sign:
        amount = amount[1:].lstrip()
    if not re.search(r"[0-9]", amount) or (sign and not signed):
        return None
    if not signed and "%" in amount:
        return None
    percent = amount.endswith("%")
    pattern = r"[^\S\n]+".join(map(re.escape, amount.removesuffix("%").split()))
    if percent:
        pattern += r"[^\S\n]*%"
    for match in re.finditer(
        rf"(?<!\w)(?<![0-9][.,:]){pattern}(?!\w|[.,:][0-9])", text, re.IGNORECASE
    ):
        prefix = text[: match.start()].rsplit("\n", 1)[-1]
        before = prefix.rstrip()
        after = text[match.end() :].split("\n", 1)[0].lstrip()
        explicit_sign = ""
        if before and before[-1] in _SIGN:
            if not signed or (before[-1] == "+") != (sign == "+"):
                continue
            explicit_sign = prefix[len(before) - 1 :]
            before = before[:-1].rstrip()
        # Refuse fragments of a larger amount, including prices in two currencies.
        if re.search(rf"(?:[0-9/]|{_CURRENCY})$", before, re.IGNORECASE) or re.match(
            rf"(?:[0-9/%]|{_CURRENCY})", after, re.IGNORECASE
        ):
            continue
        if sale and re.search(r"\b(?:до|от|up to|from)$", before, re.IGNORECASE):
            continue
        if (
            sign
            and not explicit_sign
            and not sale
            and not re.search(r"[^\W\d_]", text[: match.start()] + text[match.end() :])
        ):
            # A bare unsigned amount is a new price, not an implicit delta.
            continue
        return (explicit_sign or sign) + match.group()
    return None


def make_event(
    result: Price | Sale,
    text: str,
    channel: Channel,
    first_id: int,
    *,
    reply_ids: Collection[int] = (),
    external_reply: bool = False,
    zone: ZoneInfo | None = None,
) -> PriceEvent | None:
    sale = isinstance(result, Sale)
    signed = sale or (isinstance(result, Price) and result.kind == "delta")
    source_kind = "sale" if sale else "price"
    if result.value is None:
        log.info(
            "pricing.analysis",
            channel_id=channel.id,
            message_id=first_id,
            source_kind=source_kind,
            outcome="skipped",
            reason="no_amount",
        )
        return None
    value = _source_amount(text, result.value, signed=signed, sale=sale)
    if value is None:
        log.info(
            "pricing.analysis",
            channel_id=channel.id,
            message_id=first_id,
            source_kind=source_kind,
            outcome="skipped",
            reason="amount_not_confirmed_by_source",
        )
        return None
    target, no_reference = _reference(
        text, channel, first_id, reply_ids, external_reply
    )
    if isinstance(result, Price):
        log.debug(
            "pricing.analysis",
            channel_id=channel.id,
            message_id=first_id,
            source_kind=source_kind,
            outcome="candidate",
            kind=result.kind,
            target_message_id=target,
        )
        return PriceEvent(
            kind=result.kind,
            value=value,
            target_message_id=target,
            channel_wide=False,
            is_all=None,
            date_start=None,
            date_end=None,
            starts_at=None,
            ends_at=None,
        )

    zone = zone or ZoneInfo(channel.timezone)
    start, end = result.date_start, result.date_end
    channel_wide = result.is_all is True and no_reference
    log.debug(
        "pricing.analysis",
        channel_id=channel.id,
        message_id=first_id,
        source_kind=source_kind,
        outcome="candidate",
        kind="sale",
        target_message_id=target,
        channel_wide=channel_wide,
        has_start=start is not None,
        has_end=end is not None,
    )
    return PriceEvent(
        kind="sale",
        value=value,
        target_message_id=target,
        channel_wide=channel_wide,
        is_all=result.is_all,
        date_start=start.isoformat() if start is not None else None,
        date_end=end.isoformat() if end is not None else None,
        starts_at=_bound(start, zone),
        ends_at=_bound(end, zone, end=True),
    )


async def analyze_pricing(
    text: str,
    text_type: Literal["price", "sale"],
    channel: Channel,
    first_id: int,
    published_at: datetime | None,
    *,
    reply_ids: Collection[int] = (),
    external_reply: bool = False,
) -> PricingAnalysis:
    zone = None
    if text_type == "sale":
        zone = ZoneInfo(channel.timezone)
        day = published_at.astimezone(zone).date() if published_at else None
        result = await analyze_text(text, "sale", published_on=day)
    else:
        result = await analyze_text(text, "price")
    return PricingAnalysis(
        make_event(
            result,
            text,
            channel,
            first_id,
            reply_ids=reply_ids,
            external_reply=external_reply,
            zone=zone,
        )
    )


def select_target(
    posts: Sequence[Post], text_type: str | None, text: str
) -> Post | None:
    if len(posts) == 1 and text_type != "multiple_clothes":
        return posts[0]

    # A permalink/reply singles out a publication. For a multi-lot source, require text evidence too.
    def fold(value: str | None) -> str:
        return " ".join((value or "").casefold().split())

    def mentions(value: str) -> bool:
        return bool(value and re.search(rf"(?<!\w){re.escape(value)}(?!\w)", source))

    source = fold(_URL.sub(" ", text))
    matches = [
        p
        for p in posts
        if any(c.isalpha() for c in p.name or "") and mentions(fold(p.name))
    ]
    if len({fold(p.name) for p in matches}) != 1:
        return None
    branded = [p for p in matches if mentions(fold(p.brand))]
    matches = branded or matches
    size_label = r"\b(?:размер|р-р|size)\b\s*[:=]?\s*"
    labels = re.findall(size_label, source)
    if len(labels) > 1:
        return None
    if labels:
        matches = [
            p
            for p in matches
            if any(
                re.search(
                    rf"{size_label}{re.escape(fold(size))}(?![\w–—*/-]|\s*/|\s+(?:и|или|and|or)\s)",
                    source,
                )
                for size in p.size or []
            )
        ]
    return matches[0] if len(matches) == 1 else None
