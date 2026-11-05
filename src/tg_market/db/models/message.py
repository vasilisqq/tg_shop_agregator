from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from tg_market.db.models.base import Base
from tg_market.db.models.channel import Channel


class Message(Base):
    """Последняя принятая версия сообщения или маркер его удаления."""

    __tablename__ = "telegram_messages"
    __table_args__ = (
        Index("ix_telegram_messages_observed", "observed_at"),
        Index("ix_telegram_messages_grouped", "channel_id", "grouped_id"),
    )

    channel_id: Mapped[int] = mapped_column(ForeignKey("telegram_channels.id"), primary_key=True)
    message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text, default="")
    # ID позволяет заметить замену фото; наличие фото вычисляется как photo_id is not None.
    photo_id: Mapped[int | None] = mapped_column(BigInteger)
    # Заполняется после успешного PUT/HEAD в S3, относится только к текущему photo_id.
    photo_url: Mapped[str | None] = mapped_column(Text)
    last_pts: Mapped[int | None] = mapped_column(Integer)
    last_origin: Mapped[str] = mapped_column(String(32))

    channel: Mapped[Channel] = relationship(lazy="raise")
