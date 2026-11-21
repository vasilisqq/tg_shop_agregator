from sqlalchemy.ext.asyncio import AsyncSession

from worker.database.models.messages import Message


class MessageRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, message: Message):
        self.db.add(message)
