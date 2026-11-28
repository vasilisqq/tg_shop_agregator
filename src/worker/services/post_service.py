from uuid import UUID, uuid4

from worker.database.models import Post
from worker.repositories.post_repo import PostRepository
from worker.schemas.analysis import ClothDescription


class PostService:
    def __init__(self, db):
        self.post_repo = PostRepository(db)

    async def create_post(
        self, channel_id: int, clothes_type: int, analyzed_text: ClothDescription
    ) -> UUID:
        post_id = uuid4()
        await self.post_repo.create(
            Post(
                id=post_id,
                channel_id=channel_id,
                name=analyzed_text.name,
                description=analyzed_text.description,
                price=analyzed_text.price,
                size=analyzed_text.size,
                kind=clothes_type,
                seller=analyzed_text.sailer,
                brand=analyzed_text.brand,
            )
        )
        return post_id
