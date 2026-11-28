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
        clothes_type: int | None,
        cards: list[ClothDescription],
    ) -> list[Post]:
        return self.add_positioned(
            publication_id, clothes_type, list(enumerate(cards, start=1))
        )

    def add_positioned(
        self,
        publication_id: UUID,
        clothes_type: int | None,
        cards: list[tuple[int, ClothDescription]],
    ) -> list[Post]:
        if not cards:
            return []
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
                kind=clothes_type or None,
                seller=card.sailer,
                brand=card.brand,
            )
            for position, card in cards
        ]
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
