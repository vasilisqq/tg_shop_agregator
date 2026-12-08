from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Numeric,
    Text,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class PriceEvent(Base):
    __tablename__ = "price_events"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('absolute', 'delta', 'sale')", name="ck_price_events_kind"
        ),
        CheckConstraint("btrim(value) <> ''", name="ck_price_events_value"),
        CheckConstraint(
            "NOT channel_wide OR (kind = 'sale' AND is_all IS TRUE"
            " AND post_id IS NULL AND target_message_id IS NULL)",
            name="ck_price_events_channel_wide",
        ),
    )

    source_publication_id: Mapped[UUID] = mapped_column(
        ForeignKey("publications.id", ondelete="CASCADE"), primary_key=True
    )
    post_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("posts.id", ondelete="SET NULL"), index=True
    )
    # Can outlive the target message or refer to a publication not imported yet.
    target_message_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    kind: Mapped[str] = mapped_column(Text)
    value: Mapped[str] = mapped_column(Text)
    value_amount: Mapped[Decimal | None] = mapped_column(
        Numeric(17, 2),
        Computed(
            "CASE WHEN kind = 'absolute' THEN (public.catalog_price_parts(value)).amount END",
            persisted=True,
        ),
    )
    value_currency: Mapped[str | None] = mapped_column(
        Text,
        Computed(
            "CASE WHEN kind = 'absolute' THEN (public.catalog_price_parts(value)).currency END",
            persisted=True,
        ),
    )
    channel_wide: Mapped[bool] = mapped_column(default=False, server_default=false())
    is_all: Mapped[bool | None]
    date_start: Mapped[str | None] = mapped_column(Text)
    date_end: Mapped[str | None] = mapped_column(Text)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
