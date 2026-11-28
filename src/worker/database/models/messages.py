from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base

if TYPE_CHECKING:
    from .publications import Publication


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        ForeignKeyConstraint(
            ("publication_id", "channel_id"),
            ("publications.id", "publications.channel_id"),
            name="fk_messages_publication_channel",
        ),
        UniqueConstraint("publication_id", "id", name="uq_messages_publication_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id"), primary_key=True)
    publication_id: Mapped[UUID]
    text: Mapped[str | None] = mapped_column(Text)
    # A reply can point outside the imported history. Only same-channel replies are stored.
    reply_to_message_id: Mapped[int | None] = mapped_column(BigInteger)
    external_reply: Mapped[bool] = mapped_column(default=False, server_default=false())
    edit_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted: Mapped[bool] = mapped_column(default=False, server_default=false())

    publication: Mapped["Publication"] = relationship(back_populates="messages")
