from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Numeric,
    Text,
    UniqueConstraint,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base

if TYPE_CHECKING:
    from .publications import Publication


class Post(Base):
    __tablename__ = "posts"
    __table_args__ = (
        UniqueConstraint(
            "publication_id",
            "position",
            name="uq_posts_publication_position",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint("position > 0", name="ck_posts_position"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    publication_id: Mapped[UUID] = mapped_column(
        ForeignKey("publications.id", name="fk_posts_publication")
    )
    position: Mapped[int]
    active: Mapped[bool] = mapped_column(default=True, server_default=true())
    name: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    # Extracted wording for edit reconciliation and the fallback for unknown currencies.
    price: Mapped[str] = mapped_column(Text)
    price_amount: Mapped[Decimal | None] = mapped_column(
        Numeric(17, 2),
        Computed("(public.catalog_price_parts(price)).amount", persisted=True),
    )
    price_currency: Mapped[str | None] = mapped_column(
        Text, Computed("(public.catalog_price_parts(price)).currency", persisted=True)
    )
    # Only a change to this lot's price in the listing advances this timestamp.
    price_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    size: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    measures: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[int | None] = mapped_column(ForeignKey("categories.id"))
    seller: Mapped[str] = mapped_column(Text)
    brand: Mapped[str | None] = mapped_column(Text)

    publication: Mapped["Publication"] = relationship(back_populates="posts")
