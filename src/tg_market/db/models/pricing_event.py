from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from tg_market.db.models.base import Base


class PricingEvent(Base):
    """Один актуальный ценовой факт публикации, отдельно от заменяемого JSON LLM."""

    __tablename__ = "telegram_pricing_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["channel_id", "message_id"],
            ["telegram_messages.channel_id", "telegram_messages.message_id"],
            name="fk_telegram_pricing_events_source",
        ),
        ForeignKeyConstraint(
            ["channel_id", "post_id"], ["telegram_posts.channel_id", "telegram_posts.id"],
            name="fk_telegram_pricing_events_post",
        ),
        Index(
            "ix_telegram_pricing_events_source", "channel_id", "message_id", unique=True,
            sqlite_where=text("kind != 'original'"), postgresql_where=text("kind != 'original'"),
        ),
        Index(
            "ix_telegram_pricing_events_grouped", "channel_id", "grouped_id", unique=True,
            sqlite_where=text("kind != 'original'"), postgresql_where=text("kind != 'original'"),
        ),
        Index(
            "ix_telegram_pricing_events_original", "post_id", unique=True,
            sqlite_where=text("kind = 'original'"), postgresql_where=text("kind = 'original'"),
        ),
        Index("ix_telegram_pricing_events_post", "post_id"),
        Index("ix_telegram_pricing_events_channel", "channel_id", "kind"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    channel_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(Integer)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(16))
    post_id: Mapped[UUID | None] = mapped_column(Uuid)
    target_message_id: Mapped[int | None] = mapped_column(Integer)
    target_item_number: Mapped[int | None] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    data: Mapped[dict] = mapped_column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"),
    )
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    effective_pts: Mapped[int | None] = mapped_column(Integer)
    # edit_date первого снимка не доказывает время изменения именно цены.
    first_seen_edited: Mapped[bool] = mapped_column(Boolean, default=False)
