from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from tg_market.db.models.base import Base


class Message:
    """Последняя принятая версия сообщения или маркер его удаления."""

    channel_id: int
    message_id: int
    grouped_id: int | None
    source_at: datetime
    observed_at: datetime
    photo: dict | None 
    text: str | None
