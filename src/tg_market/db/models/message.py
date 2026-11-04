from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from tg_market.db.models.base import Base


class Message(Base):
    __tablename__ = "telegram_posts"
    __table_args__ = (Index("ix_telegram_messages_updated", "last_update"),)
    __table_args__ = (Index("ix_telegram_grouped_id", "grouped_id"),)
    __table_args__ = (Index("ix_telegram_last_message_id", "last_message_id"),)

    channel_id: Mapped[int] = mapped_column(ForeignKey("telegram_channels.id"), primary_key=True)
    last_message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    grouped_id: Mapped[int] = mapped_column(Integer,nullable=True)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    last_update: Mapped[datetime] = mapped_column(DateTime(timezone=True))

