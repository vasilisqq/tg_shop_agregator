"""Read private JPEGs after the catalog authorizes a photo's current object key."""

from collections import OrderedDict
from contextlib import closing
from functools import cache
from io import BytesIO
from threading import Lock
from time import monotonic, perf_counter

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    ReadTimeoutError,
)
from PIL import Image, ImageOps

from worker.observability import EventLogger, elapsed_ms
from worker.schemas.catalog import JPEG_START, PREVIEW_PHOTO_MAX_BYTES, photo_origin
from worker.settings import PreviewStorageSettings, StorefrontStorageSettings

log = EventLogger(__name__)
_PREVIEW_EDGE = 768
_MAX_PIXELS = 20_000_000


class _PhotoCache:
    """Bounded in-process LRU, never a cache of per-card authorization decisions."""

    def __init__(self, max_bytes: int = 32 * 1024 * 1024, ttl: int = 120):
        self._entries: OrderedDict[tuple[str, bool | None], tuple[float, bytes]] = (
            OrderedDict()
        )
        self._bytes = 0
        self._max_bytes = max_bytes
        self._ttl = ttl
        self._lock = Lock()

    def get(self, key: tuple[str, bool | None]) -> bytes | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires, data = entry
            if expires <= monotonic():
                del self._entries[key]
                self._bytes -= len(data)
                return None
            self._entries.move_to_end(key)
            return data

    def put(self, key: tuple[str, bool | None], data: bytes) -> None:
        if len(data) > self._max_bytes:
            return
        with self._lock:
            if previous := self._entries.pop(key, None):
                self._bytes -= len(previous[1])
            self._entries[key] = (monotonic() + self._ttl, data)
            self._bytes += len(data)
            while self._bytes > self._max_bytes or len(self._entries) > 256:
                _, (_, evicted) = self._entries.popitem(last=False)
                self._bytes -= len(evicted)


_PHOTOS = _PhotoCache()
_STOREFRONT_PHOTOS = _PhotoCache()


class _InvalidJPEG(ValueError):
    pass


@cache
def _reader():
    return _make_reader(PreviewStorageSettings.from_env())


@cache
def _storefront_reader():
    return _make_reader(StorefrontStorageSettings.from_env())


def _make_reader(settings: PreviewStorageSettings):
    origin = photo_origin(settings.S3_ENDPOINT_URL)
    if origin is None or not origin.startswith("https://"):
        raise ValueError("Private preview requires an HTTPS S3 endpoint")
    client = boto3.Session().client(
        "s3",
        endpoint_url=settings.S3_ENDPOINT_URL,
        region_name=settings.S3_REGION,
        aws_access_key_id=settings.S3_ACCESS_KEY_ID.get_secret_value(),
        aws_secret_access_key=settings.S3_SECRET_ACCESS_KEY.get_secret_value(),
        config=Config(
            connect_timeout=2,
            read_timeout=3,
            retries={"mode": "standard", "total_max_attempts": 2},
            max_pool_connections=16,
            s3={"addressing_style": "path"},
        ),
    )
    return client, settings.S3_BUCKET


def _fetch_jpeg(key: str, *, storefront: bool) -> bytes:
    client, bucket = _storefront_reader() if storefront else _reader()
    started = perf_counter()
    result = client.get_object(Bucket=bucket, Key=key)
    with closing(result["Body"]) as body:
        size = result["ContentLength"]
        if not 0 < size <= PREVIEW_PHOTO_MAX_BYTES:
            raise _InvalidJPEG
        data = body.read(size + 1)
        if len(data) != size or not data.startswith(JPEG_START):
            raise _InvalidJPEG
    log.debug(
        "catalog.preview_photo",
        outcome="fetched",
        bytes=size,
        elapsed_ms=elapsed_ms(started),
    )
    return data


def _encode_jpeg(data: bytes, *, preview: bool) -> bytes:
    bounds = (_PREVIEW_EDGE, _PREVIEW_EDGE)
    try:
        with Image.open(BytesIO(data), formats=("JPEG",)) as image:
            if image.width * image.height > _MAX_PIXELS:
                raise _InvalidJPEG
            if preview:
                image.draft("RGB", bounds)
            ImageOps.exif_transpose(image, in_place=True)
            if preview:
                image.thumbnail(bounds, Image.Resampling.LANCZOS)
            with image.convert("RGB") as rgb, BytesIO() as output:
                # Public full-size JPEGs must not copy EXIF, comments or other metadata.
                rgb.info.clear()
                rgb.save(output, "JPEG", quality=78 if preview else 90, optimize=True)
                if output.tell() > PREVIEW_PHOTO_MAX_BYTES:
                    raise _InvalidJPEG
                return output.getvalue()
    except (Image.DecompressionBombError, OSError) as error:
        raise _InvalidJPEG from error


def _reason(error: Exception) -> str:
    if isinstance(error, _InvalidJPEG):
        return "invalid_jpeg"
    if isinstance(error, ClientError):
        provider = error.response
        code = provider.get("Error", {}).get("Code")
        status = provider.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status in (401, 403) or code in (
            "AccessDenied",
            "SignatureDoesNotMatch",
            "InvalidAccessKeyId",
        ):
            return "access_denied"
        if status == 404 or code in ("NoSuchKey", "NoSuchBucket"):
            return "not_found"
        return "provider_error"
    if isinstance(error, (ConnectTimeoutError, ReadTimeoutError, TimeoutError)):
        return "timeout"
    return "invalid_settings" if isinstance(error, ValueError) else "read_failed"


def read_preview_photo(key: str, *, preview: bool = False) -> bytes | None:
    return _read_photo(key, preview=preview, storefront=False)


def read_storefront_photo(key: str, *, preview: bool = True) -> bytes | None:
    return _read_photo(key, preview=preview, storefront=True)


def _read_photo(key: str, *, preview: bool, storefront: bool) -> bytes | None:
    photos = _STOREFRONT_PHOTOS if storefront else _PHOTOS
    if (cached := photos.get((key, preview))) is not None:
        return cached
    started = perf_counter()
    try:
        original_ref = (key, None if storefront else False)
        original = photos.get(original_ref)
        fetched = original is None
        if original is None:
            original = _fetch_jpeg(key, storefront=storefront)
        image = (
            _encode_jpeg(original, preview=preview)
            if preview or storefront
            else original
        )
        if fetched:
            photos.put(original_ref, original)
        if preview or storefront:
            photos.put((key, preview), image)
        return image
    except (BotoCoreError, ClientError, OSError, ValueError) as error:
        log.warning(
            "catalog.preview_photo",
            outcome="unavailable",
            reason=_reason(error),
            error_type=type(error).__name__,
            elapsed_ms=elapsed_ms(started),
        )
        return None
