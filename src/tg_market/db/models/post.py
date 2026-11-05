from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from tg_market.db.models.base import Base
from tg_market.db.models.channel import Channel
from tg_market.db.models.message import Message
from tg_market.db.models.post_message import PostMessage
from tg_market.telegram.references import message_url


class Post(Base):
    """Сохранённые поля публикации; её UUID не зависит от текущего состава альбома."""

    __tablename__ = "telegram_posts"
    __table_args__ = (
        UniqueConstraint("channel_id", "id", name="uq_telegram_posts_channel_id"),
        Index("ix_telegram_posts_updated", "last_update"),
        Index("ix_telegram_posts_grouped", "channel_id", "grouped_id", unique=True),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    channel_id: Mapped[int] = mapped_column(ForeignKey("telegram_channels.id"))
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    last_update: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    channel: Mapped[Channel] = relationship(lazy="raise")
    # Удалённые участники тоже нужны: по ним вычисляется ссылка и граница удалённого поста.
    messages: Mapped[list[Message]] = relationship(
        secondary=PostMessage.__table__,
        order_by=Message.message_id, viewonly=True, lazy="raise",
    )

    @property
    def message_ids(self) -> tuple[int, ...]:
        return tuple(message.message_id for message in self.messages if not message.deleted)

    @property
    def message_len(self) -> int:
        return len(self.message_ids)

    @property
    def last_message_id(self) -> int:
        ids = self.message_ids
        return ids[-1] if ids else self.messages[-1].message_id

    @property
    def photos(self) -> list[dict]:
        return [
            {
                "photo_id": message.photo_id, "message_id": message.message_id,
                "url": message.photo_url,
            }
            for message in self.messages if not message.deleted and message.photo_id is not None
        ]

    @property
    def source_url(self) -> str:
        ids = self.message_ids
        first_id = ids[0] if ids else self.messages[0].message_id
        return message_url(self.channel_id, first_id, self.channel.username)
