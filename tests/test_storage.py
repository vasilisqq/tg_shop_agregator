import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from pydantic import ValidationError

from tg_market.config import Settings
from tg_market.storage import S3Storage, open_storage

S3_CONFIG = {
    "s3_endpoint_url": "https://account.r2.cloudflarestorage.com/",
    "s3_bucket": "tg-market-photos",
    "s3_access_key_id": "test-access-key-id",
    "s3_secret_access_key": "test-secret-access-key",
    "s3_public_base_url": "https://pub-example.r2.dev/",
}
KEY = "-1001234567890/42/9007199254740993.jpg"


@pytest.fixture
async def storage(request):
    values = S3_CONFIG | getattr(request, "param", {})
    async with open_storage(Settings(_env_file=None, **values)) as result:
        yield result


async def test_empty_s3_environment_disables_sdk_creation(monkeypatch):
    for name in S3_CONFIG:
        monkeypatch.setenv("TG_" + name.upper(), "")
    factory = Mock(side_effect=AssertionError("S3 не настроен"))
    monkeypatch.setattr("tg_market.storage.boto3.session.Session", factory)
    settings = Settings(_env_file=None)
    assert not settings.s3_enabled
    async with open_storage(settings) as result:
        assert result is None
    factory.assert_not_called()


@pytest.mark.parametrize("missing", S3_CONFIG)
def test_partial_s3_configuration_reports_missing_value_without_credentials(missing):
    values = {name: value for name, value in S3_CONFIG.items() if name != missing}
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, **values)
    assert "TG_" + missing.upper() in str(caught.value)
    assert "test-access-key-id" not in str(caught.value)
    assert "test-secret-access-key" not in str(caught.value)


@pytest.mark.parametrize("field", ["s3_endpoint_url", "s3_public_base_url"])
@pytest.mark.parametrize("url", [
    "s3://bucket", "https:///", "https://user:private-value@host/",
    "https://host/?token=private-value", "https://host/#fragment", "https://host:bad/",
])
def test_s3_urls_require_unsigned_http_addresses(field, url):
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, **(S3_CONFIG | {field: url}))
    assert field in str(caught.value)
    assert "private-value" not in str(caught.value)


def test_s3_credentials_are_redacted():
    settings = Settings(_env_file=None, **S3_CONFIG)
    assert settings.s3_enabled
    assert "test-access-key-id" not in repr(settings)
    assert "test-secret-access-key" not in repr(settings)


@pytest.mark.parametrize(("storage", "public_url"), [
    ({}, f"https://pub-example.r2.dev/{KEY}"),
    ({
        "s3_endpoint_url": "https://s3.dbbyte.com",
        "s3_public_base_url": "https://cdn.dbbyte.com/public-token/tg-market-photos",
    }, "https://cdn.dbbyte.com/public-token/tg-market-photos/"
       "-1001234567890%2F42%2F9007199254740993.jpg"),
], indirect=["storage"])
async def test_sdk_signs_requests_and_uploads_jpeg_without_aws_trailers(
    storage, public_url, monkeypatch,
):
    requests = []

    def send(request):
        body = request.body.read() if hasattr(request.body, "read") else request.body
        headers = {
            key.lower(): value.decode() if isinstance(value, bytes) else value
            for key, value in request.headers.items()
        }
        requests.append((request.method, request.url, headers, body))
        return AWSResponse(
            request.url, 200, {"content-length": "0"},
            SimpleNamespace(stream=lambda: iter(())),
        )

    # Реальные сериализация и подпись boto3; заменён только HTTP-транспорт.
    monkeypatch.setattr(storage.client._endpoint.http_session, "send", send)
    content = b"\xff\xd8jpeg\xff\xd9"
    await storage.upload_photo(KEY, content)
    assert await storage.exists(KEY)
    assert [request[0] for request in requests] == ["PUT", "HEAD"]
    for _method, url, headers, _body in requests:
        assert url == f"{storage.client.meta.endpoint_url}/tg-market-photos/{KEY}"
        assert headers["authorization"].startswith("AWS4-HMAC-SHA256 ")
        assert "Credential=test-access-key-id/" in headers["authorization"]
        assert "/auto/s3/aws4_request" in headers["authorization"]
        assert "x-amz-trailer" not in headers
        assert "aws-chunked" not in headers.get("content-encoding", "")
    assert requests[0][2]["content-type"] == "image/jpeg"
    assert requests[0][2]["cache-control"] == "public, max-age=31536000, immutable"
    assert requests[0][3] == content
    assert storage.public_url(KEY) == public_url


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound"])
async def test_only_missing_objects_return_false_from_head(storage, code):
    with Stubber(storage.client) as stubber:
        stubber.add_client_error(
            "head_object", service_error_code=code, http_status_code=404,
            expected_params={"Bucket": "tg-market-photos", "Key": KEY},
        )
        assert not await storage.exists(KEY)
        stubber.assert_no_pending_responses()


@pytest.mark.parametrize(("code", "status"), [
    ("AccessDenied", 403), ("InternalError", 500), ("NoSuchBucket", 404),
])
async def test_head_access_and_server_errors_propagate(storage, code, status):
    with Stubber(storage.client) as stubber:
        stubber.add_client_error("head_object", service_error_code=code, http_status_code=status)
        with pytest.raises(ClientError) as caught:
            await storage.exists(KEY)
        assert caught.value.response["Error"]["Code"] == code
        stubber.assert_no_pending_responses()


async def test_failed_put_propagates_and_empty_photo_is_not_sent(storage):
    with Stubber(storage.client) as stubber:
        stubber.add_client_error(
            "put_object", service_error_code="AccessDenied", http_status_code=403,
        )
        with pytest.raises(ValueError, match="пустую фотографию"):
            await storage.upload_photo(KEY, b"")
        with pytest.raises(ClientError, match="AccessDenied"):
            await storage.upload_photo(KEY, b"jpeg")
        stubber.assert_no_pending_responses()


async def test_open_storage_closes_sdk_when_body_fails(monkeypatch):
    closed = None
    with pytest.raises(RuntimeError, match="Обработка прервана"):
        async with open_storage(Settings(_env_file=None, **S3_CONFIG)) as storage:
            closed = Mock(wraps=storage.client.close)
            monkeypatch.setattr(storage.client, "close", closed)
            raise RuntimeError("Обработка прервана")
    closed.assert_called_once_with()


@pytest.mark.parametrize("fails", [False, True])
async def test_cancelled_upload_is_drained_before_closing_sdk(fails):
    loop = asyncio.get_running_loop()
    started, closing = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    steps = []

    def put_object(**_kwargs):
        loop.call_soon_threadsafe(started.set)
        if not release.wait(timeout=5):
            raise TimeoutError("Тест не разрешил завершение PUT")
        steps.append("put_finished")
        if fails:
            raise ConnectionError("Ответ PUT потерян после отмены")

    client = Mock(put_object=Mock(side_effect=put_object), close=Mock(
        side_effect=lambda: steps.append("closed"),
    ))
    storage = S3Storage(client, bucket="photos", public_base_url="https://photos.example.com")

    async def close():
        closing.set()
        await storage.close()

    task = asyncio.create_task(storage.upload_photo(KEY, b"jpeg"))
    tasks = [task]
    try:
        async with asyncio.timeout(3):
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            closer = asyncio.create_task(close())
            tasks.append(closer)
            await closing.wait()
            client.close.assert_not_called()
            release.set()
            await closer
        assert steps == ["put_finished", "closed"]
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
