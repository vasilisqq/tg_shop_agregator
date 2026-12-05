from io import BytesIO
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from PIL import Image

from worker import preview_storage
from worker.schemas.catalog import JPEG_START, PREVIEW_PHOTO_MAX_BYTES


@pytest.fixture
def s3(monkeypatch):
    client = Mock()
    monkeypatch.setattr(preview_storage, "_reader", lambda: (client, "demo-bucket"))
    monkeypatch.setattr(preview_storage, "_PHOTOS", preview_storage._PhotoCache())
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
    assert "reason=not_found" in caplog.text
    assert "private_" not in caplog.text


def test_private_preview_jpeg_is_smaller_oriented_and_reuses_the_original(s3):
    exif = Image.Exif()
    exif[274] = 6  # Rotate clockwise.
    with Image.effect_noise((2400, 1200), 50) as image, BytesIO() as output:
        image.save(output, "JPEG", exif=exif)
        original = output.getvalue()
    s3.get_object.return_value = {
        "Body": BytesIO(original),
        "ContentLength": len(original),
    }

    key = "example/2.jpg"
    preview = preview_storage.read_preview_photo(key, preview=True)
    assert preview is not None and len(preview) < len(original) / 4
    with Image.open(BytesIO(preview)) as thumb:
        assert thumb.format == "JPEG" and thumb.size == (384, 768)
        assert 274 not in thumb.getexif()
    assert preview_storage.read_preview_photo(key, preview=True) == preview
    assert preview_storage.read_preview_photo(key) == original
    s3.get_object.assert_called_once_with(Bucket="demo-bucket", Key=key)


def test_corrupt_preview_and_access_errors_are_not_cached(s3, caplog):
    corrupt = JPEG_START + b"not a decodable JPEG"
    s3.get_object.side_effect = [
        {"Body": BytesIO(corrupt), "ContentLength": len(corrupt)},
        ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "private_marker"}},
            "GetObject",
        ),
    ]
    with caplog.at_level("WARNING", logger="worker.preview_storage"):
        for _ in range(2):
            assert (
                preview_storage.read_preview_photo("example/3.jpg", preview=True)
                is None
            )
    assert s3.get_object.call_count == 2
    assert (
        "reason=invalid_jpeg" in caplog.text and "reason=access_denied" in caplog.text
    )
    assert "private_marker" not in caplog.text


def test_photo_cache_is_bounded_and_entries_expire(monkeypatch):
    now = 100.0
    monkeypatch.setattr(preview_storage, "monotonic", lambda: now)
    cache = preview_storage._PhotoCache(max_bytes=8, ttl=2)
    cache.put(("one", False), b"1234")
    cache.put(("two", False), b"5678")
    assert cache.get(("one", False)) == b"1234"
    cache.put(("three", True), b"abcd")
    assert cache.get(("two", False)) is None
    assert cache.get(("three", True)) == b"abcd"
    now = 103.0
    assert cache.get(("one", False)) is None and cache.get(("three", True)) is None


def test_storefront_reuses_source_bytes_without_returning_original_metadata(
    monkeypatch,
):
    client = Mock()
    monkeypatch.setattr(
        preview_storage, "_storefront_reader", lambda: (client, "public-fixture")
    )
    monkeypatch.setattr(
        preview_storage, "_STOREFRONT_PHOTOS", preview_storage._PhotoCache()
    )
    marker = b"private_photo_metadata"
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = marker.decode()
    with Image.new("RGB", (1300, 900), "#484038") as image, BytesIO() as output:
        image.save(output, "JPEG", exif=exif, comment=marker)
        original = output.getvalue()
    assert marker in original
    client.get_object.return_value = {
        "Body": BytesIO(original),
        "ContentLength": len(original),
    }
    key = "fixture/album.jpg"
    preview = preview_storage.read_storefront_photo(key)
    full = preview_storage.read_storefront_photo(key, preview=False)
    assert (
        preview is not None
        and full is not None
        and marker not in preview
        and marker not in full
    )
    with Image.open(BytesIO(preview)) as thumb, Image.open(BytesIO(full)) as jpeg:
        assert max(thumb.size) == 768 and jpeg.size == (900, 1300)
        assert not jpeg.getexif()
    client.get_object.assert_called_once_with(Bucket="public-fixture", Key=key)
