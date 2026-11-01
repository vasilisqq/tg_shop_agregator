from dataclasses import dataclass


@dataclass(frozen=True)
class PostPhoto:
    """Фотография поста; URL появится после загрузки изображения в хранилище."""

    photo_id: int
    message_id: int
    url: str | None = None
