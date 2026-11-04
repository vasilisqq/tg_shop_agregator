from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from tg_market.db.models.base import Base


class Message(Base):
    """Последняя принятая версия сообщения или маркер его удаления."""

    __tablename__ = "telegram_messages"
    __table_args__ = (Index("ix_telegram_messages_observed", "observed_at"),)

    channel_id: Mapped[int] = mapped_column(ForeignKey("telegram_channels.id"), primary_key=True)
    message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    source_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_pts: Mapped[int | None] = mapped_column(Integer)
    last_origin: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    raw: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
