from worker.repositories.category_repo import CategoryRepository


class Category_service():
    def __init__(self, db):
        self.category_repo = CategoryRepository(db)


    async def get_leaf_categories(self):
        return await self.category_repo.get_leaf_categories()