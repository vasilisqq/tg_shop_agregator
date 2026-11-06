import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from telethon import types, utils

from tg_market.config import Settings
from tg_market.db.database import Database
from tg_market.services import ChannelService, MessageService, PostService
from tg_market.storage import S3Storage


def pytest_addoption(parser):
    parser.addoption(
        "--postgres-url",
        help="Run database tests on PostgreSQL; this account must be able to create test databases",
    )
    parser.addoption(
        "--rabbitmq-url",
        help="Run delivery tests on RabbitMQ 4.3+ using temporary queues",
    )


@pytest.fixture(autouse=True)
def isolate_environment(monkeypatch):
    for name in os.environ:
        if name.startswith("TG_"):
            monkeypatch.delenv(name)


@pytest.fixture
def channel():
    return types.Channel(
        id=1234567890,
        title="Тестовый канал",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 10, 1, tzinfo=UTC),
        broadcast=True,
        username="market_test",
        access_hash=42,
    )


@pytest.fixture
def make_message(channel):
    def factory(message_id=1, text="Куртка 2 500 ₽ @seller", **overrides):
        fields = {
            "id": message_id,
            "message": text,
            "peer_id": types.PeerChannel(channel.id),
            "date": datetime(2026, 10, 1, tzinfo=UTC),
            "post": True,
        }
        fields.update(overrides)
        return types.Message(**fields)

    return factory


@pytest.fixture
def make_photo_message(channel, make_message):
    def factory(message_id=1, *, photo_id=None, **overrides):
        return make_message(message_id, media=types.MessageMediaPhoto(photo=types.Photo(
            id=photo_id if photo_id is not None else 100 + message_id,
            access_hash=42, file_reference=b"reference", date=channel.date,
            sizes=[types.PhotoSize(type="x", w=1280, h=960, size=1000)], dc_id=2,
        )), **overrides)

    return factory


@pytest.fixture
def make_rich_message(make_message, make_photo_message):
    def factory(message_id=1, text="Куртка 🔥", *, photo_ids=(101, 102), blocks=None, **overrides):
        photos = [make_photo_message(message_id, photo_id=photo_id).photo for photo_id in photo_ids]
        if blocks is None:
            caption = types.PageCaption(types.TextEmpty(), types.TextEmpty())
            blocks = [types.PageBlockPhoto(photo_id, caption) for photo_id in photo_ids]
            blocks.append(types.PageBlockParagraph(types.TextPlain(text)))
        return make_message(message_id, text="", rich_message=types.RichMessage(
            blocks=blocks, photos=list(reversed(photos)), documents=[],
        ), **overrides)

    return factory


@pytest.fixture
def photo_storage():
    storage = Mock(spec=S3Storage)
    storage.objects = {}

    def upload(key, content):
        storage.objects[key] = content

    storage.exists.side_effect = lambda key: key in storage.objects
    storage.upload_photo.side_effect = upload
    storage.public_url.side_effect = lambda key: f"https://photos.example.com/{key}"
    return storage


@pytest.fixture
async def database_settings(tmp_path, request):
    postgres_url = request.config.getoption("--postgres-url")
    admin = None
    name = "tg_market_test_" + uuid4().hex
    if postgres_url:
        url = make_url(postgres_url).set(drivername="postgresql+asyncpg")
        admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
        database_url = url.set(database=name).render_as_string(hide_password=False)
    else:
        database_url = f"sqlite+aiosqlite:///{tmp_path / 'observer.db'}"
    try:
        yield Settings(_env_file=None, database_url=database_url)
    finally:
        if admin is not None:
            try:
                async with admin.connect() as connection:
                    await connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
            finally:
                await admin.dispose()


@pytest.fixture
def alembic_config(database_settings):
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    config.attributes["settings"] = database_settings
    return config


@pytest.fixture
async def database(database_settings, alembic_config, monkeypatch):
    await asyncio.to_thread(command.upgrade, alembic_config, "head")
    monkeypatch.setattr("tg_market.db.database.settings", database_settings)
    result = Database()
    try:
        yield result
    finally:
        await result.close()


@pytest.fixture
async def channel_service(database, channel):
    service = ChannelService(database)
    await service.register(utils.get_peer_id(channel), channel.title, channel.username)
    return service


@pytest.fixture
def message_service(database, channel_service):
    return MessageService(database)


@pytest.fixture
def post_service(database, channel_service):
    return PostService(database)
