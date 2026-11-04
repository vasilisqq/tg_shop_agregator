from pydantic import BaseModel, ConfigDict, Field

from tg_market.schemas.types import TelegramID


class HistorySyncResult(BaseModel):
    """Итог полностью прочитанной и сохранённой истории канала."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: TelegramID
    # Счётчики включают все активные публикации канала после завершения сверки.
    posts_count: int = Field(ge=0)
    messages_count: int = Field(ge=0)
    last_message_id: int = Field(ge=0)
