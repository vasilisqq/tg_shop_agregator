from dataclasses import dataclass


@dataclass
class ImageSnap:
    bytes: bytes
    base64: str
    image_id: int


@dataclass(frozen=True, slots=True)
class StoredPhoto:
    message_id: int
    telegram_photo_id: int
    s3_key: str
    lot_position: int | None = None


@dataclass(frozen=True, slots=True)
class PhotoLotHint:
    position: int
    name: str | None
    brand: str | None
    description: str | None
