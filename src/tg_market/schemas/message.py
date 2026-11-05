from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt

from tg_market.schemas.types import TelegramID, UTCDateTime
from tg_market.telegram.references import message_url


class PhotoSize(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    width: PositiveInt
    height: PositiveInt


class MessagePhoto(BaseModel):
    """Метаданные Telegram-фото; сами байты получаются отдельным запросом."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: TelegramID
    sizes: tuple[PhotoSize, ...] = ()
    url: str | None = None


class Message(BaseModel):
    """Нормализованный снимок сообщения или маркер удаления, без исходного JSON."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: TelegramID
    message_id: PositiveInt
    grouped_id: TelegramID | None = None
    # У удаления, полученного до самого сообщения, дата Telegram неизвестна.
    source_at: UTCDateTime | None = None
    observed_at: UTCDateTime = Field(default_factory=lambda: datetime.now(UTC))
    photo: MessagePhoto | None = None
    text: str = ""
    deleted: bool = False

    # Контекст получения нужен для порядка версий и ссылок, но не для публичного JSON.
    origin: str = Field(default="history", min_length=1, max_length=32, exclude=True)
    pts: NonNegativeInt | None = Field(default=None, exclude=True)
    read_started_at: UTCDateTime | None = Field(default=None, exclude=True)
    channel_username: str | None = Field(default=None, exclude=True)

    @property
    def photo_id(self) -> int | None:
        return self.photo.id if self.photo is not None else None

    @property
    def photo_url(self) -> str | None:
        return self.photo.url if self.photo is not None else None

    @property
    def source_url(self) -> str:
        return message_url(self.channel_id, self.message_id, self.channel_username)
