import re
from collections import Counter

from worker.database.models import Post
from worker.observability import EventLogger
from worker.schemas.analysis import ClothDescription

log = EventLogger(__name__)

_FIELD_NAMES = {
    "brand": "brand",
    "name": "name",
    "description": "description",
    "price": "price",
    "size": "size",
    "measures": "measures",
    "seller": "sailer",
}
_SOLD = r"(?:продан[ао]?|sold(?: out)?)"
type _Title = tuple[str, str]
type _Identity = tuple[str, str, tuple[str, ...]]


def _fold(text: str | None) -> str:
    return " ".join((text or "").casefold().split())


def _mentions(text: str, name: str) -> bool:
    return bool(name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text))


def _title(card: Post | ClothDescription) -> _Title:
    return _fold(card.name), _fold(card.brand)


def _identity(card: Post | ClothDescription, variants: set[_Title]) -> _Identity:
    name, brand = _title(card)
    sizes = (
        tuple(sorted(_fold(size) for size in card.size or []))
        if (name, brand) in variants
        else ()
    )
    return name, brand, sizes


def _headings(lines: list[str], identities: set[_Identity]) -> dict[_Identity, int]:
    # A heading can anchor an edit only if both the match and the line are unique.
    found = {}
    for key in identities:
        name, brand, sizes = key
        hits = [i for i, line in enumerate(lines) if _mentions(line, name)]
        branded = [i for i in hits if _mentions(lines[i], brand)]
        hits = branded or hits
        if sizes:
            hits = [i for i in hits if _has_value(lines[i], list(sizes))]
        if len(hits) == 1:
            found[key] = hits[0]
    counts = Counter(found.values())
    return {key: i for key, i in found.items() if counts[i] == 1}


def _sections(
    lines: list[str], headings: dict[_Identity, int]
) -> dict[_Identity, list[str]]:
    ordered = sorted(headings, key=headings.__getitem__)
    if not ordered:
        return {}
    ends = [headings[key] for key in ordered[1:]] + [len(lines)]
    return {
        key: lines[headings[key] : end] for key, end in zip(ordered, ends, strict=True)
    }


def _marked_sold(section: list[str]) -> bool:
    if not section:
        return False
    heading = section[0]
    if not re.search(rf"\b(?:не|not)\s+{_SOLD}\b", heading) and re.search(
        rf"\b{_SOLD}[^\w?]*$|^[^\w]*{_SOLD}\s*[\]):-]", heading
    ):
        return True
    # Don't assign a standalone status in the common footer to the last lot.
    for line in section[1:]:
        if not line:
            break
        if re.fullmatch(rf"[^\w?]*{_SOLD}[^\w?]*", line):
            return True
    return False


def _has_value(text: str, value: str | list[str] | None) -> bool:
    if isinstance(value, list):
        # Sizes are normalized by the extractor, unlike prices and measurements.
        return bool(value) and all(
            re.search(
                r"(?<!\w)"
                + re.escape(_fold(size)).replace(r"\-", r"\s*[-–—*/]\s*")
                + r"(?!\w)",
                text,
            )
            for size in value
        )
    return _mentions(text, _fold(value))


def _changed_in_source(
    before: str,
    after: str,
    previous: str | list[str] | None,
    value: str | list[str] | None,
) -> bool:
    added = _has_value(after, value) and not _has_value(before, value)
    removed = _has_value(before, previous) and not _has_value(after, previous)
    return added or (removed and (value is None or _has_value(after, value)))


def _log_fields(post: Post, fields: list[str]) -> None:
    if fields:
        log.debug(
            "lot.write",
            outcome="staged",
            action="edit",
            post_id=post.id,
            fields=",".join(fields),
        )
    else:
        log.debug(
            "lot.edit",
            outcome="skipped",
            reason="no_confirmed_field_changes",
            post_id=post.id,
        )


def apply_lot_edit(
    posts: list[Post],
    cards: list[ClothDescription],
    before: str,
    after: str,
    *,
    multiple: bool,
    sold: bool,
) -> list[tuple[int, ClothDescription]]:
    """Update named lots in place; an ambiguous or omitted extraction isn't a removal."""
    return _reconcile_lots(posts, cards, before, after, multiple=multiple, sold=sold)


def preview_lot_additions(
    posts: list[Post],
    cards: list[ClothDescription],
    before: str,
    after: str,
    *,
    multiple: bool,
) -> list[tuple[int, ClothDescription]]:
    """Find the new lots and their final positions without mutating the DB snapshot."""
    return _reconcile_lots(posts, cards, before, after, multiple=multiple, preview=True)


def _reconcile_lots(
    posts: list[Post],
    cards: list[ClothDescription],
    before: str,
    after: str,
    *,
    multiple: bool,
    sold: bool = False,
    preview: bool = False,
) -> list[tuple[int, ClothDescription]]:
    if not posts:
        return list(enumerate(cards, start=1))
    old_lines = [_fold(line) for line in before.splitlines()]
    new_lines = [_fold(line) for line in after.splitlines()]
    if len(posts) == 1 and not multiple:
        if preview:
            return []
        post = posts[0]
        if sold or _marked_sold(new_lines):
            if post.active:
                log.debug(
                    "lot.write",
                    outcome="staged",
                    action="deactivate",
                    post_id=post.id,
                    reason="sold_marker",
                )
            post.active = False
        elif len(cards) == 1:
            old_text, new_text = _fold(before), _fold(after)
            fields = []
            for field, source in _FIELD_NAMES.items():
                value = getattr(cards[0], source)
                # A fresh extraction on an unrelated edit must not reset price history.
                if field != "price" or _changed_in_source(
                    old_text, new_text, post.price, value
                ):
                    if getattr(post, field) != value:
                        fields.append(field)
                    setattr(post, field, value)
            _log_fields(post, fields)
        else:
            log.debug(
                "lot.edit",
                outcome="skipped",
                reason="no_single_card_extracted",
                post_id=post.id,
            )
        return []

    # Size distinguishes otherwise identical variants, but usually it is an editable field.
    variants = {
        title
        for entries in (posts, cards)
        for title, count in Counter(map(_title, entries)).items()
        if count > 1
    }
    saved = {_identity(post, variants): post for post in posts}
    current = {_identity(card, variants): card for card in cards}
    if len(saved) != len(posts) or len(current) != len(cards):
        if not preview:
            log.debug(
                "lot.edit",
                outcome="skipped",
                reason="duplicate_lot_identity",
                lots=len(posts),
                candidates=len(cards),
            )
        return []
    old_heads = _headings(old_lines, saved.keys() | current.keys())
    new_heads = _headings(new_lines, saved.keys() | current.keys())
    if not (saved.keys() <= old_heads.keys() and saved.keys() <= new_heads.keys()):
        if not preview:
            log.debug(
                "lot.edit",
                outcome="skipped",
                reason="ambiguous_lot_headings",
                lots=len(posts),
                candidates=len(cards),
            )
        return []

    old_sections = _sections(old_lines, old_heads)
    new_sections = _sections(new_lines, new_heads)
    if not preview:
        _update_matched_lots(saved, current, old_sections, new_sections)

    # Add genuinely new, anchored lots; never replace an old UUID by list position.
    added_lots = {}
    for key, card in current.items():
        if key in saved or key not in new_sections or _marked_sold(new_sections[key]):
            continue
        old = " ".join(old_sections.get(key, []))
        new = " ".join(new_sections[key])
        if not any(_mentions(line, key[0]) for line in old_lines) or any(
            _has_value(new, value) and not _has_value(old, value)
            for value in (card.price, card.sailer)
            if old
        ):
            added_lots[key] = card
    additions = []
    order = sorted(saved.keys() | added_lots.keys(), key=new_heads.__getitem__)
    for position, key in enumerate(order, start=1):
        if key in saved:
            if not preview and saved[key].position != position:
                log.debug(
                    "lot.write",
                    outcome="staged",
                    action="reorder",
                    post_id=saved[key].id,
                    position=position,
                )
                saved[key].position = position
        else:
            additions.append((position, added_lots[key]))
    return additions


def _update_matched_lots(
    saved: dict[_Identity, Post],
    current: dict[_Identity, ClothDescription],
    old_sections: dict[_Identity, list[str]],
    new_sections: dict[_Identity, list[str]],
) -> None:
    for key, post in saved.items():
        old, new = old_sections[key], new_sections[key]
        if old == new:
            log.debug(
                "lot.edit",
                outcome="skipped",
                reason="source_section_unchanged",
                post_id=post.id,
            )
            continue
        if _marked_sold(new):
            if post.active:
                log.debug(
                    "lot.write",
                    outcome="staged",
                    action="deactivate",
                    post_id=post.id,
                    reason="sold_marker",
                )
            post.active = False
        elif (card := current.get(key)) is not None:
            old_text, new_text = _fold(" ".join(old)), _fold(" ".join(new))
            fields = []
            for field, source in _FIELD_NAMES.items():
                previous, value = getattr(post, field), getattr(card, source)
                if previous == value:
                    continue
                if _changed_in_source(old_text, new_text, previous, value):
                    setattr(post, field, value)
                    fields.append(field)
            _log_fields(post, fields)
        else:
            log.debug(
                "lot.edit",
                outcome="skipped",
                reason="extraction_omission",
                post_id=post.id,
            )
