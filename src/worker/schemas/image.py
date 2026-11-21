from dataclasses import dataclass


@dataclass
class ImageSnap:
    bytes: bytes
    base64: str
    image_id: int
