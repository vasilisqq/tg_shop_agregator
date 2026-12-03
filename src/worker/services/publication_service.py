from collections.abc import Collection, Mapping
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from worker.database.models import Post, Publication, PublicationPhoto
from worker.observability import EventLogger
from worker.repositories.post_repo import PostRepository
from worker.repositories.price_event_repo import PriceEventRepository
from worker.repositories.publication_repo import PublicationRepository
from worker.schemas.analysis import ClothDescription
from worker.schemas.image import StoredPhoto
from worker.schemas.messages import MessageSnap
from worker.services.lot_edits import apply_lot_edit
from worker.services.message_service import MessageService
from worker.services.post_service import PostService
from worker.services.pricing import PricingAnalysis

log = EventLogger(__name__)


def should_anchor_cover(
    saved: Publication | None, message_id: int, deleted_ids: Collection[int]
) -> bool:
    # Only seed a cover for a new set of lot/photo links, never re-pin a surviving
    # photo to the first lot just because an earlier message was deleted.
    return saved is None or (
        (saved.text_type != "multiple_clothes" or not saved.posts or not saved.photos)
        and not any(id_ <= message_id for id_ in deleted_ids)
    )


class PublicationService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.publications = PublicationRepository(db)
        self.messages = MessageService(db)
        self.posts = PostService(db)
        self.prices = PriceEventRepository(db)

    async def save(
        self,
        messages: list[MessageSnap],
        text_type: str,
        *,
        cards: list[ClothDescription],
        photos: list[StoredPhoto],
        category_ids: Mapping[int, int] | None = None,
        pricing: PricingAnalysis | None = None,
    ) -> UUID | None:
        first = messages[0]
        publication_id = await self.publications.create(
            first.channel_id,
            first.id,
            first.grouped_id,
            first.published_at,
            text_type,
            pricing_checked=pricing is not None,
        )
        if publication_id is None:
            # An existing root owns its messages and lots. Never write another set of children.
            return None

        self.messages.add_messages(publication_id, messages)
        posts = self.posts.add_posts(publication_id, cards, category_ids=category_ids)
        if photos:
            # A photo references both the publication and a message within it.
            await self.db.flush()
            lot_ids = {post.position: post.id for post in posts}
            self.publications.add_photos(
                [
                    PublicationPhoto(
                        publication_id=publication_id,
                        position=position,
                        message_id=photo.message_id,
                        telegram_photo_id=photo.telegram_photo_id,
                        s3_key=photo.s3_key,
                        post_id=lot_ids.get(
                            1 if position == 1 else photo.lot_position or 0
                        )
                        if text_type == "multiple_clothes"
                        else None,
                    )
                    for position, photo in enumerate(photos, start=1)
                ]
            )

        if text_type == "sold":
            await self._apply_sold_reply(messages)
        if pricing is not None and pricing.event is not None:
            await self.prices.replace(
                publication_id, first.channel_id, pricing.event, _source_text(messages)
            )
        if posts:
            await self.prices.bind_waiting(
                publication_id, first.channel_id, {m.id for m in messages}, text_type
            )
        log.debug(
            "publication.write",
            outcome="staged",
            action="create",
            publication_id=publication_id,
            channel_id=first.channel_id,
            first_message_id=first.id,
            text_type=text_type,
            message_count=len(messages),
            new_lots=len(posts),
            photos=len(photos),
        )
        return publication_id

    async def revise(
        self,
        publication: Publication,
        messages: list[MessageSnap],
        deleted_ids: set[int],
        text_type: str,
        *,
        cards: list[ClothDescription] | None,
        photos: list[StoredPhoto] | None,
        category_ids: Mapping[int, int] | None = None,
        pricing: PricingAnalysis | None = None,
    ) -> None:
        self.db.add(publication)
        known = {m.id: m for m in publication.messages}
        before = saved_source_text(publication)
        removed = {id_ for id_ in deleted_ids & known.keys() if not known[id_].deleted}
        for id_ in removed:
            known[id_].deleted = True

        if not messages:
            # Keep the last snapshot and its S3 references for a fully deleted publication.
            for post in publication.posts:
                if post.active:
                    log.debug(
                        "lot.write",
                        outcome="staged",
                        action="deactivate",
                        post_id=post.id,
                        reason="publication_deleted",
                    )
                post.active = False
            log.debug(
                "publication.write",
                outcome="staged",
                action="full_delete",
                publication_id=publication.id,
                text_type=publication.text_type,
                newly_deleted=len(removed),
                lots=len(publication.posts),
            )
            if publication.text_type in ("price", "sale"):
                # The catalog ignores a price event with no surviving source; keep it for audit.
                log.debug(
                    "pricing.source",
                    outcome="staged",
                    action="exclude_if_bound",
                    reason="source_deleted",
                    publication_id=publication.id,
                )
            return

        first = messages[0]
        if (
            publication.first_message_id is None
            or first.id < publication.first_message_id
        ):
            publication.first_message_id = first.id
            publication.published_at = first.published_at
        if publication.published_at is None:
            publication.published_at = first.published_at
        if publication.grouped_id is None:
            publication.grouped_id = first.grouped_id
        changed_dates = [
            m.edit_date or m.published_at
            for m in messages
            if m.id not in known or known[m.id].text != (m.text or None)
        ]
        for message in messages:
            if (saved := known.get(message.id)) is not None:
                saved.text = message.text or None
                saved.reply_to_message_id = message.reply_to_message_id
                saved.external_reply = message.external_reply
                saved.edit_date = message.edit_date
        added = [message for message in messages if message.id not in known]
        if added:
            self.messages.add_messages(publication.id, added)

        anchor_cover = bool(
            photos
            and should_anchor_cover(
                publication,
                photos[0].message_id,
                deleted_ids | {i for i, m in known.items() if m.deleted},
            )
        )
        # Vision results refer to the pre-edit lot numbers. Keep those UUIDs even
        # if a text edit reorders the lots in this transaction.
        prior_lots = {post.position: post.id for post in publication.posts}
        new_posts: list[Post] = []
        if cards is not None:
            multiple = "multiple_clothes" in (publication.text_type, text_type)
            after = _source_text(messages)
            prior_prices = [(post, post.price) for post in publication.posts]
            additions = apply_lot_edit(
                publication.posts,
                cards,
                before,
                after,
                multiple=multiple,
                sold=text_type == "sold",
            )
            price_date = max((d for d in changed_dates if d is not None), default=None)
            if price_date is not None:
                for post, prior_price in prior_prices:
                    if post.price != prior_price:
                        post.price_changed_at = price_date
                        log.debug(
                            "pricing.base",
                            outcome="staged",
                            action="supersede_older_events",
                            post_id=post.id,
                        )
            # Positions refer to the reconciled additions, never to existing UUIDs.
            new_posts = self.posts.add_positioned(
                publication.id, additions, category_ids=category_ids
            )
            # A generic future reply must not disable all cards from a multi-lot source.
            revised_type = "multiple_clothes" if multiple else text_type
            publication.text_type = revised_type
            if text_type == "sold" and not publication.posts:
                await self._apply_sold_reply(messages)
            if cards and (publication.posts or new_posts):
                await self.prices.bind_waiting(
                    publication.id,
                    first.channel_id,
                    known.keys() | {m.id for m in messages},
                    revised_type,
                )

        if pricing is not None:
            publication.pricing_checked = True
            await self.prices.replace(
                publication.id, first.channel_id, pricing.event, _source_text(messages)
            )

        if photos is not None:
            if added:
                await self.db.flush()
            old_photos = {photo.position: photo for photo in publication.photos}
            # Slots can be reused after a deletion. Carry links by media identity, not slot.
            existing_links = {
                (photo.message_id, photo.telegram_photo_id): photo.post_id
                for photo in publication.photos
            }
            lot_ids = prior_lots or {post.position: post.id for post in new_posts}
            cover_owner = next(
                (p.id for p in [*publication.posts, *new_posts] if p.position == 1),
                None,
            )
            for position, photo in enumerate(photos, start=1):
                post_id = None
                if publication.text_type == "multiple_clothes":
                    if position == 1 and anchor_cover:
                        post_id = cover_owner
                    else:
                        post_id = existing_links.get(
                            (photo.message_id, photo.telegram_photo_id)
                        )
                        if post_id is None and photo.lot_position is not None:
                            post_id = lot_ids.get(photo.lot_position)
                if (saved_photo := old_photos.pop(position, None)) is None:
                    self.db.add(
                        PublicationPhoto(
                            publication_id=publication.id,
                            position=position,
                            message_id=photo.message_id,
                            telegram_photo_id=photo.telegram_photo_id,
                            s3_key=photo.s3_key,
                            post_id=post_id,
                        )
                    )
                else:
                    saved_photo.message_id = photo.message_id
                    saved_photo.telegram_photo_id = photo.telegram_photo_id
                    saved_photo.s3_key = photo.s3_key
                    saved_photo.post_id = post_id
            for old_photo in old_photos.values():
                await self.db.delete(old_photo)
        log.debug(
            "publication.write",
            outcome="staged",
            action="partial_delete" if removed else "revise",
            publication_id=publication.id,
            first_message_id=publication.first_message_id,
            text_type=publication.text_type,
            message_count=len(messages),
            added_messages=len(added),
            newly_deleted=len(removed),
            photos=None if photos is None else len(photos),
            deletion_changes_stock=False if removed else None,
        )

    async def _apply_sold_reply(self, messages: list[MessageSnap]) -> None:
        replies = {
            message.reply_to_message_id
            for message in messages
            if message.reply_to_message_id is not None
        }
        if len(replies) == 1:
            await PostRepository(self.db).deactivate_single_listing_reply(
                messages[0].channel_id, replies.pop()
            )
        else:
            log.debug(
                "lot.sold_reply",
                outcome="skipped",
                message_id=messages[0].id,
                channel_id=messages[0].channel_id,
                reason="missing_local_reply"
                if not replies
                else "multiple_reply_targets",
            )


def _source_text(messages: list[MessageSnap]) -> str:
    return "\n".join(m.text for m in messages if m.text and m.text.strip())


def saved_source_text(publication: Publication) -> str:
    return "\n".join(m.text for m in publication.messages if m.text and not m.deleted)
