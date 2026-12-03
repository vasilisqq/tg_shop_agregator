from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from worker.database.models import Category


class CategoryRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_leaf_categories(self) -> Sequence[Category]:
        subquery = select(Category.parent_id).where(Category.parent_id.is_not(None))

        stmt = (
            select(Category)
            .where(Category.id > 0, Category.id.not_in(subquery))
            .order_by(Category.id)
        )

        result = await self.db.scalars(stmt)
        return result.all()
