from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from tg_market.db.models.base import Base
from tg_market.db.models.channel import Channel
from tg_market.db.models.message_photo import MessagePhoto



class Message(Base):
    """Последняя принятая версия сообщения или маркер его удаления."""

    __tablename__ = "telegram_messages"
    __table_args__ = (
        Index("ix_telegram_messages_observed", "observed_at"),
        Index("ix_telegram_messages_grouped", "channel_id", "grouped_id"),
    )
    channel_id: Mapped[int] = mapped_column(
        ForeignKey("telegram_channels.id"),
        primary_key=True,
    )
    message_id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )
    # Флаг удаления сообщения.
    # False — сообщение существует.
    # True — сообщение удалено.
    # Запись при этом остаётся в базе как маркер удаления.
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    # Когда приложение в последний раз получило или обработало
    # информацию об этом сообщении.
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Время создания или публикации исходного сообщения в Telegram.
    source_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    # Время публикации сообщения в твоей системе.
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    # ID канала, на сообщение которого отвечает это сообщение.
    # None — сообщение не является ответом на сообщение из другого канала.
    reply_to_channel_id: Mapped[int | None] = mapped_column(BigInteger)
    # ID сообщения, на которое данное сообщение является ответом.
    # None — сообщение не является ответом.
    reply_to_message_id: Mapped[int | None] = mapped_column(Integer)
    # Разрешено ли использовать это сообщение для обработки цен.
    # True — цены можно обрабатывать.
    # False — обработка цен запрещена.
    pricing_allowed: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
    )
    # ID группы сообщений Telegram.
    # None — сообщение не входит в группу.
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    # Текст последней принятой версии сообщения.
    # Если текста нет, используется пустая строка.
    text: Mapped[str] = mapped_column(Text, default="")
    # Последнее известное значение Telegram PTS (Persistent Timestamp).
    # Используется для отслеживания порядка и актуальности событий
    # обновления сообщений в Telegram.
    # None — значение пока неизвестно или не получено.
    last_pts: Mapped[int | None] = mapped_column(Integer)
    # Источник последнего принятого обновления сообщения.
    # Например, название события или способ получения сообщения.
    # Конкретные допустимые значения определяются твоим приложением.
    last_origin: Mapped[str] = mapped_column(String(32))
    # Связь с объектом канала в SQLAlchemy.
    # Позволяет получить Channel через message.channel.
    # lazy="raise" запрещает незаметную автоматическую загрузку из БД.
    channel: Mapped[Channel] = relationship(lazy="raise")
    # Связь со списком фотографий этого сообщения.
    # Позволяет получить фотографии через message.photos.
    photos: Mapped[list[MessagePhoto]] = relationship(
        # Фотографии будут возвращаться в порядке position.
        order_by=MessagePhoto.position,
        # Если удалить сообщение, его фотографии тоже удалятся.
        # delete-orphan также удаляет фотографии, отвязанные от сообщения.
        cascade="all, delete-orphan",
        # Запрещает автоматическую загрузку фотографий из БД.
        # Их нужно явно загрузить при запросе.
        lazy="raise",
    )

