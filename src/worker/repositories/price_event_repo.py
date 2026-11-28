from collections.abc import Collection
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from worker.database.models import Message, Post, PriceEvent, Publication
from worker.observability import EventLogger
from worker.services.pricing import select_target

log = EventLogger(__name__)


class PriceEventRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def replace(
        self, publication_id: UUID, channel_id: int, event: PriceEvent | None, text: str
    ) -> None:
        if event is None:
            await self.db.execute(
                delete(PriceEvent).where(
                    PriceEvent.source_publication_id == publication_id
                )
            )
            log.debug(
                "pricing.event",
                outcome="staged",
                action="clear",
                channel_id=channel_id,
                publication_id=publication_id,
            )
            return

        event.source_publication_id = publication_id
        event.post_id = None
        binding = "channel_wide" if event.channel_wide else "no_eligible_reference"
        if event.target_message_id is not None:
            target = await self.db.scalar(
                select(Publication)
                .join(Message, Message.publication_id == Publication.id)
                .where(
                    Message.channel_id == channel_id,
                    Message.id == event.target_message_id,
                )
                .options(selectinload(Publication.posts))
            )
            if target is not None:
                match = select_target(target.posts, target.text_type, text)
                event.post_id = match.id if match is not None else None
                binding = (
                    "lot" if match is not None else "target_not_unique_or_has_no_lots"
                )
            else:
                binding = "target_not_imported"
        await self.db.merge(event)
        log.info(
            "pricing.event",
            outcome="staged",
            action="replace",
            binding=binding,
            channel_id=channel_id,
            publication_id=publication_id,
            kind=event.kind,
            target_message_id=event.target_message_id,
            post_id=event.post_id,
        )

    async def bind_waiting(
        self,
        publication_id: UUID,
        channel_id: int,
        ids: Collection[int],
        text_type: str,
    ) -> None:
        # Live retries may have stored a reply before its listing finished importing.
        pending = await self.db.execute(
            select(PriceEvent, Publication)
            .join(Publication, Publication.id == PriceEvent.source_publication_id)
            .where(
                Publication.channel_id == channel_id,
                PriceEvent.target_message_id.in_(ids),
                PriceEvent.post_id.is_(None),
                Publication.messages.any(Message.deleted.is_(False)),
            )
            .options(selectinload(Publication.messages))
        )
        events = list(pending)
        if not events:
            return
        posts = list(
            await self.db.scalars(
                select(Post).where(Post.publication_id == publication_id)
            )
        )
        for event, source in events:
            text = "\n".join(
                m.text for m in source.messages if m.text and not m.deleted
            )
            match = select_target(posts, text_type, text)
            if match is not None:
                event.post_id = match.id
            log.debug(
                "pricing.bind_waiting",
                channel_id=channel_id,
                message_id=source.first_message_id,
                publication_id=source.id,
                target_message_id=event.target_message_id,
                outcome="staged" if match is not None else "skipped",
                reason=None
                if match is not None
                else "target_not_unique_or_has_no_lots",
                post_id=match.id if match is not None else None,
            )
