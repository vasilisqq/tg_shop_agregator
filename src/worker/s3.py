from time import perf_counter

import boto3

from worker.config import settings
from worker.observability import EventLogger, elapsed_ms, log_context

log = EventLogger(__name__)

s3 = boto3.client(
    "s3",
    aws_access_key_id=settings.S3_ACCESS_KEY_ID,
    aws_secret_access_key=settings.S3_SECRET_ACCESS_KEY,
    endpoint_url=settings.S3_ENDPOINT_URL,
)


def s3_put_image(photo: bytes, channel_id: int, message_id: int, photo_id: int) -> str:
    # A retry uses the same object ID. The SQL transaction decides whether it is referenced.
    key = f"{channel_id}/{message_id}/{photo_id}.jpg"
    started = perf_counter()
    with log_context(channel_id=channel_id, message_id=message_id, photo_id=photo_id):
        try:
            s3.put_object(
                Bucket=settings.S3_BUCKET,
                Key=key,
                Body=photo,
                ContentType="image/jpeg",
            )
        except Exception as error:
            log.warning(
                "s3.upload",
                outcome="failed",
                error_type=type(error).__name__,
                elapsed_ms=elapsed_ms(started),
            )
            raise
        log.debug(
            "s3.upload",
            outcome="uploaded",
            bytes=len(photo),
            elapsed_ms=elapsed_ms(started),
        )
    return key
