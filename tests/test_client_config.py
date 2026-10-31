from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from tg_market.cli import parser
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


def test_cli_accepts_marked_ids_and_rejects_negative_limits():
    args = parser().parse_args(["watch", "-1001234567890", "--history", "0"])
    assert args.channels == ["-1001234567890"]
    assert args.history == 0
    with pytest.raises(SystemExit):
        parser().parse_args(["history", "@market_test", "--limit", "-1"])


async def test_user_session_is_exclusive_and_lock_is_released(tmp_path, monkeypatch):
    instances = []

    class Client:
        def __init__(self, path, *_args, **_kwargs):
            Path(path).touch()
            self.closed = False
            instances.append(self)

        async def connect(self):
            pass

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return SimpleNamespace(id=1, bot=False)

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
