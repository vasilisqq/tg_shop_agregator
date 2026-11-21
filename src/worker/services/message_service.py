from uuid import UUID

from worker.database.models import Message
from worker.repositories.message_repo import MessageRepository


class MessageService:
    def __init__(self, db):
        self.message_repo = MessageRepository(db)

    async def create_message(self, message_id: int, channel_id: int, post_id: UUID):

        await self.message_repo.create(
            Message(id=message_id, channel_id=channel_id, post_id=post_id)
        )
