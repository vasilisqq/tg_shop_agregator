import asyncio
from worker.utils.categories import CATEGORIES
from worker.db import get_db
from worker.database.models import Category
from sqlalchemy import select


async def create_category_tree(session, categories: dict, parent_id: int | None = None):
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

            print(f"Создана категория: {name}")

        # Рекурсивно создаём дочерние категории
        if children:
            await create_category_tree(
                session,
                children,
                parent_id=category.id,
            )


async def main():
    async with get_db() as session:
        try:
            await create_category_tree(session, CATEGORIES)
            print("Все категории успешно добавлены в БД.")
        except Exception:
            raise


if __name__ == "__main__":
    asyncio.run(main())
