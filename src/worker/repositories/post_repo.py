from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from worker.database.models import Message, Post, Publication
from worker.observability import EventLogger

log = EventLogger(__name__)


class PostRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    def add_many(self, posts: list[Post]) -> None:
        self.session.add_all(posts)

    async def deactivate_single_listing_reply(
        self, channel_id: int, message_id: int
    ) -> None:
        # A reply to a multi-lot publication identifies the publication, not a particular lot.
        target = (
            select(Message.publication_id)
            .join(Publication, Publication.id == Message.publication_id)
            .where(
                Message.channel_id == channel_id,
                Message.id == message_id,
                Publication.text_type == "cloth_description",
            )
            .scalar_subquery()
        )
        result = await self.session.execute(
            update(Post)
            .where(Post.publication_id == target, Post.active.is_(True))
            .values(active=False)
            .returning(Post.id)
        )
        updated = list(result)
        for (post_id,) in updated:
            log.debug(
                "lot.sold_reply",
                outcome="staged",
                action="deactivate",
                channel_id=channel_id,
                target_message_id=message_id,
                post_id=post_id,
            )
        if not updated:
            log.debug(
                "lot.sold_reply",
                outcome="skipped",
                reason="target_not_active_single_listing",
                channel_id=channel_id,
                target_message_id=message_id,
            )
