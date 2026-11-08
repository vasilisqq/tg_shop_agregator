from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    UniqueConstraint,
    Uuid,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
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
        ForeignKeyConstraint(
            ["channel_id", "parent_id"], ["telegram_posts.channel_id", "telegram_posts.id"],
            name="fk_telegram_posts_parent",
        ),
        Index("ix_telegram_posts_updated", "last_update"),
        Index(
            "ix_telegram_posts_grouped", "channel_id", "grouped_id", unique=True,
            sqlite_where=text("parent_id IS NULL"), postgresql_where=text("parent_id IS NULL"),
        ),
        Index("ix_telegram_posts_parent", "parent_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    channel_id: Mapped[int] = mapped_column(ForeignKey("telegram_channels.id"))
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    parent_id: Mapped[UUID | None] = mapped_column(Uuid)
    item_number: Mapped[int | None] = mapped_column(Integer)
    # Дословный пункт и закреплённые пары message_id/photo_id; URL читаются из источников.
    item: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"),
    )
    is_container: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    split_issues: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), default=list, server_default="[]",
    )
    data: Mapped[dict] = mapped_column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"),
        default=dict,
    )
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    last_update: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    channel: Mapped[Channel] = relationship(lazy="raise")
    parent: Mapped["Post | None"] = relationship(
        remote_side=[channel_id, id], foreign_keys=[channel_id, parent_id],
        viewonly=True, lazy="raise",
    )
    # Удалённые участники тоже нужны: по ним вычисляется ссылка и граница удалённого поста.
    messages: Mapped[list[Message]] = relationship(
        secondary=PostMessage.__table__,
        order_by=Message.message_id, viewonly=True, lazy="raise",
    )

    @property
    def source_messages(self) -> list[Message]:
        return self.parent.messages if self.parent_id is not None else self.messages

    @property
    def text(self) -> str:
        if self.parent_id is not None:
            return "" if self.deleted else self.item["text"]
        return "\n\n".join(
            message.text for message in self.messages if not message.deleted and message.text
        )

    @property
    def message_ids(self) -> tuple[int, ...]:
        if self.deleted:
            return ()
        return tuple(message.message_id for message in self.source_messages if not message.deleted)

    @property
    def message_len(self) -> int:
        return len(self.message_ids)

    @property
    def last_message_id(self) -> int:
        ids = self.message_ids
        return ids[-1] if ids else self.source_messages[-1].message_id

    @property
    def photos(self) -> list[dict]:
        if self.deleted:
            return []
        selected = {(photo["message_id"], photo["photo_id"]) for photo in self.item["photos"]} \
            if self.parent_id is not None else None
        return [
            {
                "photo_id": photo.id, "message_id": message.message_id, "url": photo.url,
            }
            for message in self.source_messages if not message.deleted
            for photo in message.photos
            if selected is None or (message.message_id, photo.id) in selected
        ]

    @property
    def source_url(self) -> str:
        # У удалённого пункта та же ссылка, что у продолжающего жить общего поста.
        ids = tuple(message.message_id for message in self.source_messages if not message.deleted)
        first_id = ids[0] if ids else self.source_messages[0].message_id
        return message_url(self.channel_id, first_id, self.channel.username)
