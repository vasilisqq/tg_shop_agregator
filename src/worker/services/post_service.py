from collections.abc import Mapping
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from worker.database.models import Post
from worker.observability import EventLogger
from worker.repositories.post_repo import PostRepository
from worker.schemas.analysis import ClothDescription

log = EventLogger(__name__)


class PostService:
    def __init__(self, db: AsyncSession):
        self.post_repo = PostRepository(db)

    def add_posts(
        self,
        publication_id: UUID,
        cards: list[ClothDescription],
        *,
        category_ids: Mapping[int, int] | None = None,
    ) -> list[Post]:
        return self.add_positioned(
            publication_id, list(enumerate(cards, start=1)), category_ids=category_ids
        )

    def add_positioned(
        self,
        publication_id: UUID,
        cards: list[tuple[int, ClothDescription]],
        *,
        category_ids: Mapping[int, int] | None = None,
    ) -> list[Post]:
        # Incoming listings supply a category plan, even when no lot qualified.
        # Keep the original positions so an omitted lot can't donate its photos.
        kinds = category_ids or {}
        posts = [
            Post(
                id=uuid4(),
                publication_id=publication_id,
                position=position,
                name=card.name,
                description=card.description,
                price=card.price,
                size=card.size,
                measures=card.measures,
                kind=kinds.get(position) or None,
                seller=card.sailer,
                brand=card.brand,
            )
            for position, card in cards
            if category_ids is None or kinds.get(position, 0) > 0
        ]
        if posts:
            self.post_repo.add_many(posts)
        for post in posts:
            log.debug(
                "lot.write",
                outcome="staged",
                action="create",
                publication_id=publication_id,
                post_id=post.id,
                position=post.position,
                category_id=post.kind,
            )
        return posts
