from uuid import UUID

from sqlalchemy import BigInteger, ForeignKeyConstraint, Index, Integer, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from tg_market.db.models.base import Base


class PostMessage(Base):
    """Постоянная связь сообщения с UUID публикации, сохраняемая после удаления в Telegram."""

    __tablename__ = "telegram_post_messages"
    # Канал в обоих внешних ключах запрещает связывать пост и сообщение из разных каналов.
    __table_args__ = (
        ForeignKeyConstraint(
            ["channel_id", "message_id"],
            ["telegram_messages.channel_id", "telegram_messages.message_id"],
            name="fk_telegram_post_messages_source",
        ),
        ForeignKeyConstraint(
            ["channel_id", "post_id"], ["telegram_posts.channel_id", "telegram_posts.id"],
            name="fk_telegram_post_messages_post", ondelete="CASCADE",
        ),
        Index("ix_telegram_post_messages_post", "post_id"),
    )

    # Составной первичный ключ гарантирует единственного владельца сообщения внутри канала.
    channel_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    post_id: Mapped[UUID] = mapped_column(Uuid)
