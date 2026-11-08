from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.db.models import Message, Post
from tg_market.parsing.numbered import NumberedSection, item_identity, numbered_sections
from tg_market.repositories.extraction import ExtractionRepository
from tg_market.repositories.post import PostRepository
from tg_market.repositories.pricing import PricingRepository
from tg_market.schemas.post import PostData
from tg_market.services.pricing import PricingService

PhotoKey = tuple[int, int]


@dataclass(frozen=True)
class ItemPlan:
    section: NumberedSection
    previous: Post | None
    photos: tuple[PhotoKey, ...]


def _photos(row: Post) -> set[PhotoKey]:
    return {(photo["message_id"], photo["photo_id"]) for photo in row.item["photos"]}


def _plan(
    sections: Sequence[NumberedSection], previous: Sequence[Post], photos: Sequence[PhotoKey],
) -> tuple[list[ItemPlan], tuple[str, ...]]:
    """Сначала установить идентичность, затем проверить принадлежность групп фотографий."""
    old_by_identity = defaultdict(list)
    new_by_identity = defaultdict(list)
    owners = defaultdict(set)
    by_id = {row.id: row for row in previous}
    for row in previous:
        identity = item_identity(row.item["body"])
        if identity:
            old_by_identity[identity].append(row)
        for key in _photos(row):
            owners[key].add(row.id)
    for index, section in enumerate(sections):
        identity = item_identity(section.body)
        if identity:
            new_by_identity[identity].append(index)

    matches = {}
    used = set()
    for identity, indexes in new_by_identity.items():
        old = old_by_identity[identity]
        if len(indexes) == len(old) == 1:
            matches[indexes[0]] = old[0]
            used.add(old[0].id)

    blocks = None
    if photos and len(photos) % len(sections) == 0:
        width = len(photos) // len(sections)
        blocks = [tuple(photos[index:index + width]) for index in range(0, len(photos), width)]

    def block_owners(block):
        return set().union(*(owners[key] for key in block))

    if blocks is not None:
        for index, block in enumerate(blocks):
            candidates = block_owners(block)
            if index not in matches and len(candidates) == 1:
                [candidate] = candidates
                if candidate not in used:
                    matches[index] = by_id[candidate]
                    used.add(candidate)

    # При частичном удалении фото прежняя нумерация позволяет обновить описание.
    # Если нумерация менялась, соответствие уже должно подтверждаться текстом/фото.
    same_layout = [section.number for section in sections] == [
        row.item_number for row in previous if not row.deleted
    ]
    if same_layout:
        for index, section in enumerate(sections):
            candidates = [row for row in previous if row.item_number == section.number
                          and row.id not in used and _photos(row).intersection(photos)]
            if index not in matches and len(candidates) == 1:
                matches[index] = candidates[0]
                used.add(candidates[0].id)

    # Альбом может приходить частями, причём промежуточное число фото уже кратно N.
    # При чистом дополнении прежних равных групп завершаем раскладку по полному составу.
    # После удаления/перестановки пунктов или фото остаются прежние привязки.
    old_photos = [
        (photo["message_id"], photo["photo_id"])
        for row in previous for photo in row.item["photos"]
    ]
    growing_album = bool(
        blocks and same_layout and not any(row.deleted for row in previous)
        and len({len(row.item["photos"]) for row in previous}) == 1
        and 0 < len(old_photos) < len(photos)
        and old_photos == list(photos[:len(old_photos)])
        and all(matches.get(index) is row for index, row in enumerate(previous))
    )

    result = []
    assigned = set()
    for index, section in enumerate(sections):
        row = matches.get(index)
        block = blocks[index] if blocks is not None else ()
        if row is None:
            if not block or block_owners(block):
                return [], ("photo_count_mismatch" if blocks is None
                            else "ambiguous_item_identity",)
            selected = block
        else:
            selected = tuple(key for key in photos if key in _photos(row))
            # Новое/заменённое фото принимается лишь вместе с совместимыми якорями.
            # Удаление пункта не перераспределяет оставшиеся фото между соседями.
            if growing_album or (
                block and block_owners(block) <= {row.id} and set(selected).issubset(block)
            ):
                selected = block
        if assigned.intersection(selected):
            return [], ("ambiguous_item_photos",)
        assigned.update(selected)
        result.append(ItemPlan(section, row, selected))
    return result, ()


async def refresh_split(
    session: AsyncSession, parent: Post, sources: Sequence[Message], post: PostData | None,
) -> bool:
    """Пересобрать дочерние карточки в той же транзакции, что и общий исходник."""
    parsed = numbered_sections(post.text, known=parent.is_container) if post else None
    if not parent.is_container and parsed is None:
        return False
    parent.is_container = True
    previous = await PostRepository(session).children(parent.id)
    extraction = ExtractionRepository(session)
    now = datetime.now(UTC)

    if post is None:
        for row in previous:
            if not row.deleted:
                row.deleted, row.last_update = True, parent.last_update
            await extraction.refresh(row, row.item["text"], now)
            await PricingService.sync_original(session, row, sources, bind=False)
    else:
        keys = [(photo.message_id, photo.photo_id) for photo in post.photos]
        plans, issues = _plan(parsed.sections, previous, keys) if parsed and not parsed.issues \
            else ([], parsed.issues if parsed else ("unresolved_numbering",))
        if issues:
            parent.split_issues = ["unresolved_split", *issues]
            for row in previous:
                if not row.deleted:
                    if row.split_issues != ["unresolved_split"]:
                        row.last_update = parent.last_update
                    row.split_issues = ["unresolved_split"]
                    await extraction.refresh(row, row.item["text"], now)
        else:
            retained = set()
            assigned = set()
            for plan in plans:
                row = plan.previous
                if row is None:
                    row = Post(
                        channel_id=parent.channel_id, grouped_id=parent.grouped_id,
                        parent_id=parent.id, is_container=False, data={},
                    )
                    session.add(row)
                item = {
                    "body": plan.section.body, "text": plan.section.text,
                    "photos": [{"message_id": message_id, "photo_id": photo_id}
                               for message_id, photo_id in plan.photos],
                }
                item_issues = [] if plan.photos else ["missing_item_photos"]
                if row.item != item or row.item_number != plan.section.number or row.deleted or (
                    row.split_issues != item_issues
                ):
                    row.last_update = parent.last_update
                row.item, row.item_number = item, plan.section.number
                row.deleted, row.split_issues = False, item_issues
                await extraction.refresh(row, plan.section.text, now)
                await PricingService.sync_original(session, row, sources, bind=False)
                retained.add(row.id)
                assigned.update(plan.photos)
            for row in previous:
                if row.id not in retained:
                    if not row.deleted:
                        row.deleted, row.last_update = True, parent.last_update
                    await extraction.refresh(row, row.item["text"], now)
                    await PricingService.sync_original(session, row, sources, bind=False)
            parent.split_issues = ["unassigned_photos"] if set(keys) - assigned else []

    await PricingService.sync_original(session, parent, sources, bind=False)
    await extraction.refresh(parent, post.text if post else "", now)
    await session.flush()
    await PricingRepository(session).bind_pending(parent.channel_id)
    return True
