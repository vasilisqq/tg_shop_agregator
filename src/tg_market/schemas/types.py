from datetime import UTC, datetime
from typing import Annotated

from pydantic import AfterValidator, PlainSerializer


def as_utc(value: datetime) -> datetime:
    """Привести время к UTC; значения без часового пояса из SQLite уже считаются UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


UTCDateTime = Annotated[datetime, AfterValidator(as_utc)]

# Telegram использует 64-битные ID; строки в JSON сохраняют точность в JavaScript.
TelegramID = Annotated[int, PlainSerializer(str, return_type=str, when_used="json")]
