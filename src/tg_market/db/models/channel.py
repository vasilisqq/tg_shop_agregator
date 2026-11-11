from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from tg_market.db.models.base import Base


class Channel(Base):
    __tablename__ = "telegram_channels"

    # Полный peer ID канала в формате -100…, общий для БД и входящих обновлений.
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # имя канала
    title: Mapped[str] = mapped_column(Text)
    username: Mapped[str | None] = mapped_column(String(64), unique=True)
    # None — канал ещё не синхронизирован; 0 — успешно проверена пустая история.
    high_watermark: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # дата в которую канал был синхронизирован
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
