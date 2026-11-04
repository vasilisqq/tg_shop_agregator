import asyncio
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from telethon import types, utils

from tg_market.config import Settings
from tg_market.db.database import Database
from tg_market.db.migrate import migrate
from tg_market.services import ChannelService, MessageService, PostService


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
async def database(database_settings, monkeypatch):
    await asyncio.to_thread(migrate, database_settings)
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
