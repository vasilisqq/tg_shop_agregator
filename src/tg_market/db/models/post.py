from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    and_,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from tg_market.db.models.base import Base
from tg_market.db.models.message import Message
from tg_market.db.models.post_message import PostMessage


class Post(Base):
    """Сохранённые поля публикации; её UUID не зависит от текущего состава альбома."""

    __tablename__ = "telegram_posts"
    __table_args__ = (
        UniqueConstraint("channel_id", "id", name="uq_telegram_posts_channel_id"),
        UniqueConstraint(
            "channel_id", "last_message_id", name="uq_telegram_posts_channel_last_message",
        ),
        Index("ix_telegram_posts_updated", "last_update"),
        Index("ix_telegram_posts_grouped", "channel_id", "grouped_id", unique=True),
        Index("ix_telegram_posts_last_message_id", "last_message_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    channel_id: Mapped[int] = mapped_column(ForeignKey("telegram_channels.id"))
    last_message_id: Mapped[int] = mapped_column(Integer)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    message_len: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    photos: Mapped[list[dict]] = mapped_column(JSON)
    source_url: Mapped[str] = mapped_column(Text)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    last_update: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # Активный состав для чтения; все связи, включая удалённые сообщения, есть в PostMessage.
    messages: Mapped[list[Message]] = relationship(
        secondary=PostMessage.__table__,
        secondaryjoin=and_(
            PostMessage.channel_id == Message.channel_id,
            PostMessage.message_id == Message.message_id,
            Message.deleted.is_(False),
        ),
        order_by=Message.message_id, viewonly=True, lazy="raise",
    )

    @property
    def message_ids(self) -> tuple[int, ...]:
        return tuple(message.message_id for message in self.messages)
