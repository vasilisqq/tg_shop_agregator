from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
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
    from .messages import Message
    from .posts import Post


class Publication(Base):
    __tablename__ = "publications"
    __table_args__ = (
        UniqueConstraint("id", "channel_id", name="uq_publications_id_channel"),
        UniqueConstraint(
            "channel_id", "first_message_id", name="uq_publications_first_message"
        ),
        UniqueConstraint("channel_id", "grouped_id", name="uq_publications_grouped_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id"))
    # A legacy card can exist without its Telegram message or timestamp.
    first_message_id: Mapped[int | None] = mapped_column(BigInteger)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    text_type: Mapped[str | None] = mapped_column(Text)
    pricing_checked: Mapped[bool] = mapped_column(default=False, server_default=false())

    messages: Mapped[list["Message"]] = relationship(
        back_populates="publication", order_by="Message.id"
    )
    posts: Mapped[list["Post"]] = relationship(
        back_populates="publication", order_by="Post.position"
    )
    photos: Mapped[list["PublicationPhoto"]] = relationship(
        back_populates="publication", order_by="PublicationPhoto.position"
    )


class PublicationPhoto(Base):
    __tablename__ = "publication_photos"
    __table_args__ = (
        ForeignKeyConstraint(
            ("publication_id", "message_id"),
            ("messages.publication_id", "messages.id"),
            name="fk_publication_photos_message",
        ),
        CheckConstraint("position > 0", name="ck_publication_photos_position"),
    )

    publication_id: Mapped[UUID] = mapped_column(
        ForeignKey("publications.id", name="fk_publication_photos_publication"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger)
    telegram_photo_id: Mapped[int | None] = mapped_column(BigInteger)
    s3_key: Mapped[str] = mapped_column(Text)
    # For multi-lot publications, null means the photo belongs only to the source album.
    post_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("posts.id", name="fk_publication_photos_post", ondelete="SET NULL")
    )

    publication: Mapped[Publication] = relationship(back_populates="photos")
