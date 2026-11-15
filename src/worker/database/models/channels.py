from sqlalchemy import BigInteger, Boolean, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class Channel(Base):
    __tablename__ = "channels"

    # Полный peer ID канала в формате -100…, общий для БД и входящих обновлений.
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # имя канала
    title: Mapped[str] = mapped_column(Text)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    # None — канал ещё не синхронизирован; 0 — успешно проверена пустая история.
    high_watermark: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
