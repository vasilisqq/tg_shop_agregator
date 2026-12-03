from collections.abc import Sequence

from worker.database.models import Category
from worker.observability import log_context
from worker.repositories.category_repo import CategoryRepository


async def load_leaf_categories() -> Sequence[Category]:
    from worker.db import get_db

    with log_context(db_operation="listing.categories"):
        async with get_db() as session:
            return await CategoryRepository(session).get_leaf_categories()
