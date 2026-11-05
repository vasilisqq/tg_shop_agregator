import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from telethon import TelegramClient, errors, functions

from tg_market.config import Settings
from tg_market.telegram.client import open_client


def test_postgres_is_default_and_driver_is_async():
    url = Settings(_env_file=None).database_url.get_secret_value()
    assert url.startswith("postgresql+asyncpg:")
    settings = Settings(_env_file=None, database_url="postgresql://user:password@localhost/database")
    assert settings.database_url.get_secret_value() == (
        "postgresql+asyncpg://user:password@localhost/database"
    )


@pytest.mark.parametrize("url", ["not-a-url", "mysql://user:secret@host/db", "sqlite:///:memory:"])
def test_bad_database_configuration_is_redacted(url):
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, database_url=url)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("url", [
    "amqp://user:broker-password@localhost:5672/",
    "amqps://user:broker-password@localhost/vhost",
])
def test_rabbitmq_url_supports_tls_and_default_port(url):
    config = Settings(_env_file=None, rabbitmq_url=url)
    assert config.rabbitmq_url.get_secret_value() == url
    assert "broker-password" not in repr(config)


@pytest.mark.parametrize("url", [
    "http://user:secret@localhost/", "amqp:///", "amqp://user:secret@host:bad/",
])
def test_invalid_rabbitmq_url_is_redacted(url):
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, rabbitmq_url=url)
    assert "secret" not in str(caught.value)


async def test_user_session_is_exclusive_and_lock_is_released(tmp_path, monkeypatch):
    instances = []

    class Client:
        def __init__(self, path, *_args, **_kwargs):
            Path(path).touch()
            self.closed = False
            instances.append(self)

        async def start(self):
            return self

        async def get_me(self):
            return SimpleNamespace(id=1, username="observer", bot=False)

        async def disconnect(self):
            self.closed = True

    monkeypatch.setattr("tg_market.telegram.client.TelegramClient", Client)
    settings = Settings(
        _env_file=None, api_id=123, api_hash="a" * 32, session_path=tmp_path / "account"
    )
    async with open_client(settings):
        with pytest.raises(ValueError, match="другим процессом"):
            async with open_client(settings):
                pytest.fail("The same session was opened twice")
    assert instances[0].closed
    async with open_client(settings):
        pass
    assert len(instances) == 2
    assert instances[1].closed
    assert (tmp_path / "account.session").stat().st_mode & 0o777 == 0o600


async def test_client_surfaces_flood_wait_without_sleeping(tmp_path, monkeypatch):
    monkeypatch.setattr(TelegramClient, "start", AsyncMock())
    monkeypatch.setattr(
        TelegramClient, "get_me",
        AsyncMock(return_value=SimpleNamespace(id=1, username="observer", bot=False)),
    )
    settings = Settings(
        _env_file=None, api_id=123, api_hash="a" * 32, session_path=tmp_path / "account",
    )
    request = functions.messages.CheckChatInviteRequest("test_invite")
    async with open_client(settings) as client:
        send = AsyncMock(side_effect=errors.FloodWaitError(request=request, capture=30))
        monkeypatch.setattr(client._sender, "send", send)
        async with asyncio.timeout(0.2):
            with pytest.raises(errors.FloodWaitError) as caught:
                await client(request)
        assert caught.value.seconds == 30
        send.assert_awaited_once()
