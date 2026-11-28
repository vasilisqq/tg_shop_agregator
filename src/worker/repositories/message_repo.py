from sqlalchemy.ext.asyncio import AsyncSession

from worker.database.models.messages import Message


class MessageRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def add_many(self, messages: list[Message]) -> None:
        self.db.add_all(messages)
