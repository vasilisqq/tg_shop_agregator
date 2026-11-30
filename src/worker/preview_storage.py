"""Read a JPEG from the configured bucket after the catalog authorizes its key."""

from contextlib import closing
from functools import cache

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from worker.observability import EventLogger
from worker.schemas.catalog import JPEG_START, PREVIEW_PHOTO_MAX_BYTES, photo_origin
from worker.settings import PreviewStorageSettings

log = EventLogger(__name__)


@cache
def _reader():
    settings = PreviewStorageSettings.from_env()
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
            connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1}
        ),
    )
    return client, settings.S3_BUCKET


def read_preview_photo(key: str) -> bytes | None:
    try:
        client, bucket = _reader()
        result = client.get_object(Bucket=bucket, Key=key)
        with closing(result["Body"]) as body:
            size = result["ContentLength"]
            if 0 < size <= PREVIEW_PHOTO_MAX_BYTES:
                data = body.read(size + 1)
                if len(data) == size and data.startswith(JPEG_START):
                    return data
    except (BotoCoreError, ClientError, OSError, ValueError) as error:
        log.warning(
            "catalog.preview_photo",
            outcome="unavailable",
            error_type=type(error).__name__,
        )
    else:
        log.warning(
            "catalog.preview_photo", outcome="unavailable", reason="invalid_jpeg"
        )
    return None
