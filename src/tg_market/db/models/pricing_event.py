from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from tg_market.db.models.base import Base


class PricingEvent(Base):
    """Один актуальный ценовой факт публикации, отдельно от заменяемого JSON LLM."""

    __tablename__ = "telegram_pricing_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["channel_id", "message_id"],
            ["telegram_messages.channel_id", "telegram_messages.message_id"],
            name="fk_telegram_pricing_events_source",
        ),
        ForeignKeyConstraint(
            ["channel_id", "post_id"], ["telegram_posts.channel_id", "telegram_posts.id"],
            name="fk_telegram_pricing_events_post",
        ),
        Index(
            "ix_telegram_pricing_events_source", "channel_id", "message_id", unique=True,
            sqlite_where=text("kind != 'original'"), postgresql_where=text("kind != 'original'"),
        ),
        Index(
            "ix_telegram_pricing_events_grouped", "channel_id", "grouped_id", unique=True,
            sqlite_where=text("kind != 'original'"), postgresql_where=text("kind != 'original'"),
        ),
        Index(
            "ix_telegram_pricing_events_original", "post_id", unique=True,
            sqlite_where=text("kind = 'original'"), postgresql_where=text("kind = 'original'"),
        ),
        Index("ix_telegram_pricing_events_post", "post_id"),
        Index("ix_telegram_pricing_events_channel", "channel_id", "kind"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid,
        primary_key=True,
        default=uuid4,
    )

    # ID Telegram-канала, в котором находится сообщение.
    channel_id: Mapped[int] = mapped_column(BigInteger)
    # ID самого сообщения Telegram.
    message_id: Mapped[int] = mapped_column(Integer)
    # ID альбома Telegram, если сообщение входит в группу фотографий.
    # None означает, что сообщение не относится к альбому.
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    # Тип события или сообщения.
    # Например, может определять, является ли оно ответом,
    # уточнением, изменением цены и т. д.
    kind: Mapped[str] = mapped_column(String(16))
    # ID публикации в нашей системе, к которой относится это сообщение.
    # None означает, что сообщение пока не связано с публикацией.
    post_id: Mapped[UUID | None] = mapped_column(Uuid)
    # ID исходного сообщения Telegram, на которое отвечает
    # или с которым связано это сообщение.
    # None означает, что конкретное целевое сообщение не указано.
    target_message_id: Mapped[int | None] = mapped_column(Integer)

    # Номер конкретного товара внутри публикации.
    # Например, если публикация разделена на 3 товара,
    # это поле может указывать, к какому именно товару относится сообщение.
    # None означает, что конкретный товар не указан.
    target_item_number: Mapped[int | None] = mapped_column(Integer)

    # Активно ли это событие или сообщение.
    # True — участвует в текущей обработке.
    # False — отключено или больше не учитывается.
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    # Дополнительные структурированные данные в формате JSON.
    # Здесь могут храниться извлечённые сведения:
    # цена, валюта, текст уточнения и другие параметры.
    data: Mapped[dict] = mapped_column(
        JSON(none_as_null=True).with_variant(
            JSONB(none_as_null=True),
            "postgresql",
        ),
    )

    # Время, с которого событие считается действующим
    # в логике приложения.
    # Это не обязательно время получения сообщения.
    effective_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True)
    )

    # Значение Telegram PTS, связанное с этим событием.
    # Может использоваться для определения порядка событий
    # и защиты от обработки устаревших обновлений.
    effective_pts: Mapped[int | None] = mapped_column(Integer)

    # Признак того, что при первом получении сообщения
    # у него уже была дата редактирования (edit_date).
    #
    # Это важно, потому что дата редактирования сообщения
    # не доказывает, что именно цена была изменена в этот момент.
    first_seen_edited: Mapped[bool] = mapped_column(Boolean, default=False)

