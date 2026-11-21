from pydantic import BaseModel, ConfigDict
from telethon.types import MessageMediaPhoto


class MessageSnap(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: int
    image: MessageMediaPhoto | None
    text: str | None
    channel_id: int
    grouped_id: int | None
