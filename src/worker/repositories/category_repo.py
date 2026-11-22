from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from worker.database.models import Category

from worker.database.models.channels import Channel


class CategoryRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_leaf_categories(self):
        subquery = select(Category.parent_id).where(
            Category.parent_id.is_not(None)
        )

        stmt = select(Category).where(
            Category.id.not_in(subquery)
        )

        result = await self.db.scalars(stmt)
        return result.all()
