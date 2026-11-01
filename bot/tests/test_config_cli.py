import sys

import pytest
from pydantic import ValidationError

from tg_market_bot import cli
from tg_market_bot.config import BotSettings

TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"


def test_bot_configuration_is_independent_of_observer(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        f"TG_BOT_TOKEN={TOKEN}\n"
        "TG_API_ID=invalid\nTG_API_HASH=invalid\nTG_DATABASE_URL=invalid\n"
        "TG_SESSION_PATH=/missing/account.session\nTG_BOT_ADMIN_CHAT_ID=\n",
        encoding="utf-8",
    )
    settings = BotSettings(_env_file=dotenv)
    assert settings.token.get_secret_value() == TOKEN
    assert settings.admin_chat_id is None
    assert TOKEN not in repr(settings)
    assert not any(name == "telethon" or name.startswith("tg_market.") for name in sys.modules)


@pytest.mark.parametrize("values", [
    {"token": "private-invalid-token"},
    {"mini_app_url": "http://mini.example/"},
    {"mini_app_url": "https://owner:private-password@mini.example/"},
    {"admin_chat_id": 0},
])
def test_invalid_settings_are_rejected_without_exposing_secrets(values):
    with pytest.raises(ValidationError) as caught:
        BotSettings(_env_file=None, **({"token": TOKEN} | values))
    assert "private-invalid-token" not in str(caught.value)
    assert "private-password" not in str(caught.value)
    assert TOKEN not in str(caught.value)


def test_check_config_is_offline_and_redacted(tmp_path, monkeypatch, capsys):
    dotenv = tmp_path / ".env.bot"
    dotenv.write_text(f"TG_BOT_TOKEN={TOKEN}\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "tg-market-bot", "--env-file", str(dotenv), "--check-config",
    ])

    async def unexpected_run(_settings):
        pytest.fail("--check-config must not connect to Telegram")

    monkeypatch.setattr(cli, "run", unexpected_run)
    cli.main()
    output = capsys.readouterr()
    assert "корректны" in output.out
    assert TOKEN not in output.out + output.err


def test_missing_token_has_actionable_cli_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", [
        "tg-market-bot", "--env-file", str(tmp_path / ".env.missing"),
    ])
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert caught.value.code == 1
    assert "TG_BOT_" in capsys.readouterr().err
