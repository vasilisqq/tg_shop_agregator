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
from worker.schemas.storefront import StorefrontPhotoSize
from worker.settings import PreviewStorageSettings, StorefrontStorageSettings

log = EventLogger(__name__)
_COVER_SIZE = (416, 520)
_PREVIEW_EDGE = 768
_MAX_PIXELS = 20_000_000
type _PhotoRef = tuple[str, StorefrontPhotoSize | None]


class _PhotoCache:
    """Bounded in-process LRU, never a cache of per-card authorization decisions."""

    def __init__(
        self, max_bytes: int = 32 * 1024 * 1024, ttl: int = 120, max_entries: int = 256
    ):
        self._entries: OrderedDict[_PhotoRef, tuple[float, bytes]] = OrderedDict()
        self._bytes = 0
        self._max_bytes = max_bytes
        self._ttl = ttl
        self._max_entries = max_entries
        self._lock = Lock()

    def get(self, key: _PhotoRef) -> bytes | None:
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

    def put(self, key: _PhotoRef, data: bytes) -> None:
        if len(data) > self._max_bytes:
            return
        with self._lock:
            if previous := self._entries.pop(key, None):
                self._bytes -= len(previous[1])
            self._entries[key] = (monotonic() + self._ttl, data)
            self._bytes += len(data)
            while (
                self._bytes > self._max_bytes or len(self._entries) > self._max_entries
            ):
                _, (_, evicted) = self._entries.popitem(last=False)
                self._bytes -= len(evicted)


_PHOTOS = _PhotoCache()
_STOREFRONT_PHOTOS = _PhotoCache(max_bytes=24 * 1024 * 1024)
# Album and original reads must not evict the small, frequently reused covers.
_STOREFRONT_COVERS = _PhotoCache(max_bytes=12 * 1024 * 1024, ttl=1800, max_entries=512)
_STOREFRONT_READER_LOCK = Lock()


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
    started = perf_counter()
    if storefront:
        # functools.cache alone allows concurrent calls to build multiple clients on the first burst.
        with _STOREFRONT_READER_LOCK:
            client, bucket = _storefront_reader()
    else:
        client, bucket = _reader()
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


def _jpeg_bytes(image: Image.Image, quality: int) -> bytes:
    with image.convert("RGB") as rgb, BytesIO() as output:
        # Public JPEGs must not copy EXIF, comments or other metadata.
        rgb.info.clear()
        rgb.save(output, "JPEG", quality=quality, optimize=True)
        if output.tell() > PREVIEW_PHOTO_MAX_BYTES:
            raise _InvalidJPEG
        return output.getvalue()


def _encode_jpeg(data: bytes, *, size: StorefrontPhotoSize) -> bytes:
    edge = _COVER_SIZE[1] if size == "cover" else _PREVIEW_EDGE
    bounds = (edge, edge)
    try:
        with Image.open(BytesIO(data), formats=("JPEG",)) as image:
            if image.width * image.height > _MAX_PIXELS:
                raise _InvalidJPEG
            if size != "original":
                image.draft("RGB", bounds)
            ImageOps.exif_transpose(image, in_place=True)
            if size == "cover":
                width, height = _COVER_SIZE
                scale = min(1.0, image.width / width, image.height / height)
                target = (max(1, round(width * scale)), max(1, round(height * scale)))
                # Same center crop as the 4:5 catalog cards, without sending the discarded pixels.
                with ImageOps.fit(image, target, Image.Resampling.LANCZOS) as cover:
                    return _jpeg_bytes(cover, 74)
            if size == "preview":
                image.thumbnail(bounds, Image.Resampling.LANCZOS)
            return _jpeg_bytes(image, 78 if size == "preview" else 90)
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
    return _read_photo(key, size="preview" if preview else None, storefront=False)


def _storefront_cache(size: StorefrontPhotoSize | None) -> _PhotoCache:
    return _STOREFRONT_COVERS if size == "cover" else _STOREFRONT_PHOTOS


def cached_storefront_photo(key: str, size: StorefrontPhotoSize) -> bytes | None:
    return _storefront_cache(size).get((key, size))


def read_storefront_photo(
    key: str, *, size: StorefrontPhotoSize = "preview"
) -> bytes | None:
    return _read_photo(key, size=size, storefront=True)


def _read_photo(
    key: str, *, size: StorefrontPhotoSize | None, storefront: bool
) -> bytes | None:
    sources = _STOREFRONT_PHOTOS if storefront else _PHOTOS
    finished = _storefront_cache(size) if storefront else _PHOTOS
    if (cached := finished.get((key, size))) is not None:
        return cached
    started = perf_counter()
    try:
        original_ref = (key, None)
        original = sources.get(original_ref)
        fetched = original is None
        if original is None:
            original = _fetch_jpeg(key, storefront=storefront)
        encode_started = perf_counter()
        image = _encode_jpeg(original, size=size) if size is not None else original
        if fetched:
            sources.put(original_ref, original)
        if size is not None:
            finished.put((key, size), image)
        if storefront:
            log.debug(
                "storefront.photo",
                outcome="encoded",
                size=size,
                source="storage" if fetched else "memory",
                bytes=len(image),
                elapsed_ms=elapsed_ms(encode_started),
            )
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
