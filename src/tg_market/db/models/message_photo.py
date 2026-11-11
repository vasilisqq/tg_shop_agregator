from sqlalchemy import BigInteger, CheckConstraint, ForeignKeyConstraint, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from tg_market.db.models.base import Base


class MessagePhoto(Base):
    """Фотография текущей версии сообщения и её место в порядке показа."""

    __tablename__ = "telegram_message_photos"
    __table_args__ = (
        ForeignKeyConstraint(
            ["channel_id", "message_id"],
            ["telegram_messages.channel_id", "telegram_messages.message_id"],
            name="fk_telegram_message_photos_source", ondelete="CASCADE",
        ),
        CheckConstraint("position >= 0", name="ck_telegram_message_photos_position"),
    )

    channel_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    id: Mapped[int] = mapped_column("photo_id", BigInteger, primary_key=True)
    # по всей видимости позиция фотографии в альбоме
    position: Mapped[int] = mapped_column(Integer)
    # URL заполняется только после успешного PUT/HEAD именно этой фотографии в S3.
    # ссылка на s3 фото
    url: Mapped[str | None] = mapped_column(Text)
