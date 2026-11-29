import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url
from yarl import URL

from worker.settings import BotSettings, DatabaseSettings


def test_pilot_passwords_are_url_encoded_and_settings_have_no_other_secrets(
    monkeypatch,
):
    password = "test%p@ss:/#?" # pragma: allowlist secret
    bot_env = {
        "TG_BOT_TOKEN": "123:offline",
        "RABBITMQ_DEFAULT_USER": "test#user",
        "RABBITMQ_DEFAULT_PASS": password,
        "RABBITMQ_HOST": "rabbitmq",
        "BOT_ALLOWED_USER_IDS": "[42]",
    }
    for name, value in bot_env.items():
        monkeypatch.setenv(name, value)
    bot = BotSettings(_env_file=None)
    url = URL(bot.rabbitmq_url)
    assert (url.user, url.password, url.host) == ("test#user", password, "rabbitmq")
    assert bot.BOT_ALLOWED_USER_IDS == [42]
    assert password not in repr(bot)
    database = DatabaseSettings(
        _env_file=None,
        POSTGRES_HOST="postgres",
        POSTGRES_PORT=5432,
        POSTGRES_USER="catalog",
        POSTRES_PASSWORD=password,
        POSTGRES_DATABASE="market",
    )
    assert make_url(database.database_url).password == password
    assert password not in repr(database)


@pytest.mark.parametrize("ids", ["[true]", '["42"]', "[0]", "[-1]"])
def test_bot_rejects_invalid_operator_ids(monkeypatch, ids):
    monkeypatch.setenv("TG_BOT_TOKEN", "123:offline")
    monkeypatch.setenv("RABBITMQ_DEFAULT_USER", "pilot")
    monkeypatch.setenv("RABBITMQ_DEFAULT_PASS", "offline")
    monkeypatch.setenv("BOT_ALLOWED_USER_IDS", ids)
    with pytest.raises(ValidationError):
        BotSettings(_env_file=None)


@pytest.mark.parametrize("ids", [None, "", "null", "[]"])
def test_missing_operator_configuration_is_closed(monkeypatch, ids):
    if ids is None:
        monkeypatch.delenv("BOT_ALLOWED_USER_IDS", raising=False)
    else:
        monkeypatch.setenv("BOT_ALLOWED_USER_IDS", ids)
    bot = BotSettings(
        _env_file=None,
        TG_BOT_TOKEN="123:offline",
        RABBITMQ_DEFAULT_USER="pilot",
        RABBITMQ_DEFAULT_PASS="offline",
    )
    assert bot.BOT_ALLOWED_USER_IDS == []
