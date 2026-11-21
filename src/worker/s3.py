import boto3

from worker.config import settings

s3 = boto3.client(
    "s3",
    aws_access_key_id=settings.S3_ACCESS_KEY_ID,
    aws_secret_access_key=settings.S3_SECRET_ACCESS_KEY,
    endpoint_url=settings.S3_ENDPOINT_URL,
)


def s3_put_image(photo, channel_id, message_id, photo_id):
    s3.put_object(
        Bucket=settings.S3_BUCKET,
        Key=f"{channel_id}/{message_id}/{photo_id}.jpg",
        Body=photo,
        ContentType="image/jpeg",
    )
