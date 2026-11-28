from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from worker.database.models import Message
from worker.repositories.message_repo import MessageRepository
from worker.schemas.messages import MessageSnap


class MessageService:
    def __init__(self, db: AsyncSession):
        self.message_repo = MessageRepository(db)

    def add_messages(self, publication_id: UUID, messages: list[MessageSnap]) -> None:
        self.message_repo.add_many(
            [
                Message(
                    id=message.id,
                    channel_id=message.channel_id,
                    publication_id=publication_id,
                    text=message.text or None,
                    reply_to_message_id=message.reply_to_message_id,
                    external_reply=message.external_reply,
                    edit_date=message.edit_date,
                )
                for message in messages
            ]
        )
