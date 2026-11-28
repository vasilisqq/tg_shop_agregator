from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field
from telethon.types import MessageMediaPhoto


class MessageSnap(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: int
    text: str | None
    channel_id: int
    grouped_id: int | None
    images: list[MessageMediaPhoto] = Field(default_factory=list)
    published_at: datetime | None = None
    reply_to_message_id: int | None = None
    external_reply: bool = False
    edit_date: datetime | None = None
