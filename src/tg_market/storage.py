import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from tg_market.config import Settings


def photo_key(channel_id: int, message_id: int, photo_id: int) -> str:
    """Замена фотографии получает новый ключ, в том числе для кеша браузера/CDN."""
    return f"{channel_id}/{message_id}/{photo_id}.jpg"


class S3Storage:
    """S3 API для фотографий; синхронный SDK выполняет сетевые запросы вне event loop."""

    def __init__(self, client, *, bucket: str, public_base_url: str):
        self.client = client
        self.bucket = bucket
        self.public_base_url = public_base_url.rstrip("/")
        self._pending: set[asyncio.Task] = set()

    def public_url(self, key: str) -> str:
        # CDN DBByte принимает полное имя объекта одним сегментом URL.
        safe = "" if urlsplit(self.public_base_url).hostname == "cdn.dbbyte.com" else "/"
        return f"{self.public_base_url}/{quote(key, safe=safe)}"

    def _finished(self, task: asyncio.Task) -> None:
        self._pending.discard(task)
        if not task.cancelled():
            # Вызывающий код мог отмениться, пока SDK ещё завершал запрос в потоке.
            task.exception()

    async def _call(self, operation: Callable, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(operation, **kwargs))
        self._pending.add(task)
        task.add_done_callback(self._finished)
        return await asyncio.shield(task)

    async def exists(self, key: str) -> bool:
        try:
            await self._call(self.client.head_object, Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}:
                return False
            # Отказ доступа и сбой сервиса не означают отсутствие фотографии.
            raise
        return True

    async def upload_photo(self, key: str, content: bytes) -> None:
        if not content:
            raise ValueError("Нельзя загрузить пустую фотографию")
        await self._call(
            self.client.put_object, Bucket=self.bucket, Key=key, Body=content,
            ContentType="image/jpeg", CacheControl="public, max-age=31536000, immutable",
        )

    async def close(self) -> None:
        # to_thread не останавливает HTTP-запрос при отмене: закрываем клиент после запросов.
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
        await asyncio.to_thread(self.client.close)


@asynccontextmanager
async def open_storage(settings: Settings) -> AsyncIterator[S3Storage | None]:
    """Один S3-клиент на срок жизни смотрителя; пустые настройки отключают загрузку фото."""
    if not settings.s3_enabled:
        yield None
        return
    client = boto3.session.Session().client(
        "s3", endpoint_url=settings.s3_endpoint_url, region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key_id.get_secret_value(),
        aws_secret_access_key=settings.s3_secret_access_key.get_secret_value(),
        config=Config(
            signature_version="s3v4", s3={"addressing_style": "path"},
            connect_timeout=5, read_timeout=60,
            retries={"mode": "standard", "total_max_attempts": 3},
            # R2 поддерживает S3 API без обязательных checksum/trailer расширений AWS.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )
    storage = S3Storage(
        client, bucket=settings.s3_bucket, public_base_url=settings.s3_public_base_url,
    )
    try:
        yield storage
    finally:
        await storage.close()
