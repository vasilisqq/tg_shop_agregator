from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from worker.database.models import Category
from worker.observability import EventLogger, run_cli

log = EventLogger(__name__)


async def create_category_tree(
    session: AsyncSession, categories: dict, parent_id: int | None = None
) -> None:
    for name, children in categories.items():
        # Проверяем, существует ли категория у этого родителя
        stmt = select(Category).where(
            Category.name == name,
            Category.parent_id == parent_id,
        )

        category = await session.scalar(stmt)

        # Создаём категорию, если её ещё нет
        if category is None:
            category = Category(
                name=name,
                parent_id=parent_id,
            )

            session.add(category)
            await session.flush()

        # Рекурсивно создаём дочерние категории
        if children:
            await create_category_tree(
                session,
                children,
                parent_id=category.id,
            )


async def main() -> None:
    from worker.db import get_db
    from worker.utils.categories import CATEGORIES

    async with get_db() as session:
        await create_category_tree(session, CATEGORIES)
    log.info("categories.seed", outcome="committed")


if __name__ == "__main__":
    run_cli("category_seed", main)
