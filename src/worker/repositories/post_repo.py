from sqlalchemy.ext.asyncio import AsyncSession

from worker.database.models.posts import Post


class PostRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(self, post: Post):
        self.session.add(post)
        await self.session.flush()
