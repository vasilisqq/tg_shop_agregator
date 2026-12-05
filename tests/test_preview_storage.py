from io import BytesIO
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from PIL import Image, ImageDraw

from worker import preview_storage
from worker.schemas.catalog import JPEG_START, PREVIEW_PHOTO_MAX_BYTES


@pytest.fixture
def s3(monkeypatch):
    client = Mock()
    monkeypatch.setattr(preview_storage, "_reader", lambda: (client, "demo-bucket"))
    monkeypatch.setattr(preview_storage, "_PHOTOS", preview_storage._PhotoCache())
    return client


@pytest.fixture
def storefront_s3(monkeypatch):
    client = Mock()
    monkeypatch.setattr(
        preview_storage, "_storefront_reader", lambda: (client, "public-fixture")
    )
    for cache in ("_STOREFRONT_PHOTOS", "_STOREFRONT_COVERS"):
        monkeypatch.setattr(preview_storage, cache, preview_storage._PhotoCache())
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
    cache.put(("one", None), b"1234")
    cache.put(("two", None), b"5678")
    assert cache.get(("one", None)) == b"1234"
    cache.put(("three", "preview"), b"abcd")
    assert cache.get(("two", None)) is None
    assert cache.get(("three", "preview")) == b"abcd"
    now = 103.0
    assert cache.get(("one", None)) is None and cache.get(("three", "preview")) is None


def test_storefront_cover_gallery_and_full_size_reuse_one_source(storefront_s3):
    marker = b"private_photo_metadata"
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = marker.decode()
    with Image.new("RGB", (1300, 900), "#484038") as image, BytesIO() as output:
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, 299, 900), fill="red")
        draw.rectangle((1000, 0, 1300, 900), fill="blue")
        image.save(output, "JPEG", exif=exif, comment=marker)
        original = output.getvalue()
    assert marker in original
    storefront_s3.get_object.return_value = {
        "Body": BytesIO(original),
        "ContentLength": len(original),
    }
    key = "fixture/album.jpg"
    cover = preview_storage.read_storefront_photo(key, size="cover")
    preview = preview_storage.read_storefront_photo(key)
    full = preview_storage.read_storefront_photo(key, size="original")
    assert cover is not None and preview is not None and full is not None
    assert all(marker not in jpeg for jpeg in (cover, preview, full))
    assert len(cover) < len(preview)
    with Image.open(BytesIO(cover)) as card:
        assert card.size == (416, 520) and not card.getexif()
        # Rotation makes the vertical bands horizontal, before the centered crop.
        red = card.getpixel((208, 40))
        blue = card.getpixel((208, 480))
        assert red[0] > 240 and blue[2] > 240
    with Image.open(BytesIO(preview)) as thumb, Image.open(BytesIO(full)) as jpeg:
        assert max(thumb.size) == 768 and jpeg.size == (900, 1300)
        assert not jpeg.getexif()
    storefront_s3.get_object.assert_called_once_with(Bucket="public-fixture", Key=key)


def test_cached_cover_survives_source_expiry_and_is_not_upscaled(
    storefront_s3, monkeypatch
):
    now = 100.0
    monkeypatch.setattr(preview_storage, "monotonic", lambda: now)
    monkeypatch.setattr(
        preview_storage, "_STOREFRONT_PHOTOS", preview_storage._PhotoCache(ttl=2)
    )
    with Image.new("RGB", (96, 60)) as image, BytesIO() as output:
        image.save(output, "JPEG")
        source = output.getvalue()
    storefront_s3.get_object.return_value = {
        "Body": BytesIO(source),
        "ContentLength": len(source),
    }
    key = "fixture/small.jpg"
    cover = preview_storage.read_storefront_photo(key, size="cover")
    assert cover is not None
    with Image.open(BytesIO(cover)) as card:
        assert card.size == (48, 60)
    now += 3
    assert preview_storage.cached_storefront_photo(key, "cover") == cover
    assert preview_storage.read_storefront_photo(key, size="cover") == cover
    storefront_s3.get_object.assert_called_once()
