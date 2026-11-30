from io import BytesIO
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from worker import preview_storage
from worker.schemas.catalog import JPEG_START, PREVIEW_PHOTO_MAX_BYTES


@pytest.fixture
def s3(monkeypatch):
    client = Mock()
    monkeypatch.setattr(preview_storage, "_reader", lambda: (client, "demo-bucket"))
    return client


@pytest.mark.parametrize(
    ("data", "length", "expected"),
    [
        (JPEG_START + b"preview", 10, JPEG_START + b"preview"),
        (JPEG_START + b"preview", PREVIEW_PHOTO_MAX_BYTES + 1, None),
        (JPEG_START + b"preview", 9, None),
        (b"<html>oops", 10, None),
    ],
)
def test_reads_only_one_bounded_jpeg_and_closes_s3_body(s3, data, length, expected):
    stream = BytesIO(data)
    body = Mock(wraps=stream)
    s3.get_object.return_value = {"Body": body, "ContentLength": length}

    assert preview_storage.read_preview_photo("example/1.jpg") == expected
    s3.get_object.assert_called_once_with(Bucket="demo-bucket", Key="example/1.jpg")
    assert stream.closed
    if length > PREVIEW_PHOTO_MAX_BYTES:
        body.read.assert_not_called()
    else:
        body.read.assert_called_once_with(length + 1)


def test_s3_error_result_and_logs_do_not_include_raw_provider_message(s3, caplog):
    s3.get_object.side_effect = ClientError(
        {"Error": {"Code": "NoSuchKey", "Message": "private_provider_error_marker"}},
        "GetObject",
    )
    with caplog.at_level("WARNING", logger="worker.preview_storage"):
        assert preview_storage.read_preview_photo("private_object_marker/1.jpg") is None
    assert "error_type=ClientError" in caplog.text
    assert "private_" not in caplog.text
