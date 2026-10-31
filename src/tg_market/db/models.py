from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Channel(Base):
    __tablename__ = "telegram_channels"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    username: Mapped[str | None] = mapped_column(String(64))
    high_watermark: Mapped[int | None] = mapped_column(Integer)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Message(Base):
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


class Event(Base):
    __tablename__ = "telegram_events"
    __table_args__ = (Index("ix_telegram_events_message", "channel_id", "message_id"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("telegram_channels.id"))
    message_id: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(32))
    origin: Mapped[str] = mapped_column(String(32))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    pts: Mapped[int | None] = mapped_column(Integer)
    applied: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str | None] = mapped_column(String(64))
    payload: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    raw: Mapped[dict] = mapped_column(JSON)
