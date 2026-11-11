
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
    __tablename__ = "telegram_posts"
    __table_args__ = (
        UniqueConstraint(
            "channel_id", "id",
            name="uq_telegram_posts_channel_id",
        ),
        ForeignKeyConstraint(
            ["channel_id", "parent_id"],
            ["telegram_posts.channel_id", "telegram_posts.id"],
            name="fk_telegram_posts_parent",
        ),
        Index("ix_telegram_posts_updated", "last_update"),
        Index(
            "ix_telegram_posts_grouped",
            "channel_id",
            "grouped_id",
            unique=True,
            sqlite_where=text("parent_id IS NULL"),
            postgresql_where=text("parent_id IS NULL"),
        ),
        Index("ix_telegram_posts_parent", "parent_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid,
        primary_key=True,
        default=uuid4,
    )
    channel_id: Mapped[int] = mapped_column(
        ForeignKey("telegram_channels.id")
    )
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)

    # ID родительской публикации.
    # None — это самостоятельная (родительская) публикация.
    # UUID — это отдельный пункт, принадлежащий другой публикации.
    parent_id: Mapped[UUID | None] = mapped_column(Uuid)
    # Порядковый номер пункта внутри родительской публикации.
    # Например: 1, 2, 3...
    # None — если публикация не является отдельным пунктом.
    item_number: Mapped[int | None] = mapped_column(Integer)

    # Данные отдельного пункта публикации в формате JSON.
    #
    # Здесь хранится дословный текст пункта и список закреплённых
    # пар message_id/photo_id.
    #
    # URL фотографий здесь не хранятся:
    # они берутся из исходных сообщений и таблицы MessagePhoto.
    #
    # JSON используется для совместимости с разными СУБД.
    # Для PostgreSQL применяется JSONB.
    item: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True).with_variant(
            JSONB(none_as_null=True),
            "postgresql",
        ),
    )

    # Признак того, что запись является контейнером.
    #
    # True — запись служит общей публикацией-контейнером,
    # внутри которой могут находиться отдельные пункты.
    # False — обычная публикация или пункт.
    #
    # По умолчанию False.
    is_container: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
    )

    # Список проблем, обнаруженных при разделении публикации
    # на отдельные пункты.
    #
    # Например:
    # ["ambiguous_boundary", "missing_item_number"]
    #
    # По умолчанию пустой список.
    split_issues: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        default=list,
        server_default="[]",
    )

    # Основные структурированные данные публикации.
    #
    # Например, сюда могут записываться результаты извлечения:
    # название товара, описание, размер, цена и другие поля.
    #
    # Это обычный JSON-словарь.
    # default=dict создаёт новый пустой словарь для каждой записи.
    data: Mapped[dict] = mapped_column(
        JSON(none_as_null=True).with_variant(
            JSONB(none_as_null=True),
            "postgresql",
        ),
        default=dict,
    )

    # Флаг удаления публикации.
    deleted: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
    )
    # Когда публикация последний раз обновлялась.
    last_update: Mapped[datetime] = mapped_column(
        DateTime(timezone=True)
    )
    channel: Mapped[Channel] = relationship(
        lazy="raise"
    )
    # Связь с родительской публикацией.
    #
    # Если parent_id заполнен, можно получить родителя через post.parent.
    #
    # remote_side указывает, что id относится к родительской записи.
    # foreign_keys указывает, какое поле содержит ссылку на родителя.
    #
    # viewonly=True означает, что связь предназначена для чтения:
    # изменения post.parent не будут автоматически записывать
    # parent_id в базу.
    parent: Mapped["Post | None"] = relationship(
        remote_side=[channel_id, id],
        foreign_keys=[channel_id, parent_id],
        viewonly=True,
        lazy="raise",
    )

    # Исходные сообщения Telegram, связанные с публикацией.
    #
    # Связь проходит через промежуточную таблицу PostMessage.
    #
    # viewonly=True — связь используется для чтения,
    # а изменения списка messages не сохраняются автоматически.
    #
    # Даже удалённые исходные сообщения оставляются в этой связи:
    # они нужны для вычисления ссылок и границ публикации.
    messages: Mapped[list[Message]] = relationship(
        secondary=PostMessage.__table__,
        order_by=Message.message_id,
        viewonly=True,
        lazy="raise",
    )

    @property
    def source_messages(self) -> list[Message]:
        """
        Возвращает исходные сообщения Telegram.

        Если это отдельный пункт большой публикации,
        берём сообщения родительской публикации.

        Если это самостоятельная публикация,
        берём непосредственно связанные с ней сообщения.
        """
        return (
            self.parent.messages
            if self.parent_id is not None
            else self.messages
        )

    @property
    def text(self) -> str:
        """
        Возвращает текст публикации.

        Для отдельного пункта текст берётся из JSON-поля item.

        Для обычной публикации текст собирается из текстов
        всех неудалённых исходных сообщений.
        """
        if self.parent_id is not None:
            # Если пункт удалён, возвращаем пустую строку.
            return "" if self.deleted else self.item["text"]

        # Объединяем тексты сообщений через две пустые строки.
        # Удалённые сообщения и сообщения без текста пропускаем.
        return "\n\n".join(
            message.text
            for message in self.messages
            if not message.deleted and message.text
        )

    @property
    def message_ids(self) -> tuple[int, ...]:
        """
        Возвращает ID активных исходных сообщений публикации.

        Если сама публикация удалена, возвращает пустой кортеж.
        """
        if self.deleted:
            return ()

        return tuple(
            message.message_id
            for message in self.source_messages
            if not message.deleted
        )

    @property
    def message_len(self) -> int:
        """
        Количество активных исходных сообщений публикации.
        """
        return len(self.message_ids)

    @property
    def last_message_id(self) -> int:
        """
        ID последнего исходного сообщения публикации.

        Если активные сообщения есть — берём последнее из них.
        Если все сообщения удалены — берём последнее исходное
        сообщение, чтобы сохранить границу публикации.
        """
        ids = self.message_ids
        return ids[-1] if ids else self.source_messages[-1].message_id

    @property
    def photos(self) -> list[dict]:
        """
        Возвращает фотографии публикации.

        Для удалённой публикации фотографии не показываем.

        Для отдельного пункта выбираем только те фотографии,
        которые закреплены в item по парам message_id/photo_id.

        Для обычной публикации возвращаем все фотографии
        всех неудалённых исходных сообщений.
        """
        if self.deleted:
            return []

        # Если это отдельный пункт, создаём множество разрешённых
        # пар (message_id, photo_id).
        #
        # Если это обычная публикация, selected = None,
        # то есть дополнительного отбора нет.
        selected = (
            {
                (photo["message_id"], photo["photo_id"])
                for photo in self.item["photos"]
            }
            if self.parent_id is not None
            else None
        )

        # Собираем фотографии из исходных сообщений.
        return [
            {
                # ID фотографии в исходном сообщении.
                "photo_id": photo.id,

                # ID сообщения, которому принадлежит фотография.
                "message_id": message.message_id,

                # URL фотографии из исходной таблицы.
                "url": photo.url,
            }
            for message in self.source_messages
            if not message.deleted
            for photo in message.photos
            if (
                selected is None
                or (message.message_id, photo.id) in selected
            )
        ]

    @property
    def source_url(self) -> str:
        """
        Возвращает ссылку на исходное сообщение Telegram.

        Для удалённого пункта используется ссылка на общее
        сообщение-источник, которое продолжает существовать.
        """
        # Получаем ID всех неудалённых исходных сообщений.
        ids = tuple(
            message.message_id
            for message in self.source_messages
            if not message.deleted
        )

        # Если активные сообщения есть, берём первое.
        # Если все удалены, используем первое исходное сообщение
        # для сохранения ссылки на источник.
        first_id = (
            ids[0]
            if ids
            else self.source_messages[0].message_id
        )

        # Формируем ссылку на сообщение Telegram.
        return message_url(
            self.channel_id,
            first_id,
            self.channel.username,
        )
