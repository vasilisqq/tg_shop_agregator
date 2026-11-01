from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import DeleteWebhook, GetMe, SetChatMenuButton, SetMyCommands
from aiogram.types import MenuButtonCommands, MenuButtonWebApp

from tg_market_bot import app


@pytest.mark.parametrize("url", [None, "https://mini.example/"])
async def test_polling_configures_menu_preserves_updates_and_closes(make_harness, monkeypatch, url):
    harness = make_harness(mini_app_url=url)
    polling = AsyncMock()
    monkeypatch.setattr(app, "Bot", lambda token: harness.bot)
    monkeypatch.setattr(app, "create_dispatcher", lambda settings: harness.dispatcher)
    monkeypatch.setattr(harness.dispatcher, "start_polling", polling)
    await app.run(harness.settings)
    commands = next(call for call in harness.session.calls if isinstance(call, SetMyCommands))
    assert {command.command for command in commands.commands} >= {
        "start", "ping", "help", "feedback",
    }
    menu = next(call for call in harness.session.calls if isinstance(call, SetChatMenuButton))
    assert isinstance(menu.menu_button, MenuButtonWebApp if url else MenuButtonCommands)
    webhook = next(call for call in harness.session.calls if isinstance(call, DeleteWebhook))
    assert webhook.drop_pending_updates is False
    polling.assert_awaited_once()
    assert polling.call_args.kwargs["allowed_updates"] == ["message"]
    assert polling.call_args.kwargs["close_bot_session"] is False
    assert harness.session.closed


async def test_startup_failure_closes_session_without_starting_polling(make_harness, monkeypatch):
    harness = make_harness()
    harness.session.fail_next = GetMe
    polling = AsyncMock()
    monkeypatch.setattr(app, "Bot", lambda token: harness.bot)
    monkeypatch.setattr(app, "create_dispatcher", lambda settings: harness.dispatcher)
    monkeypatch.setattr(harness.dispatcher, "start_polling", polling)
    with pytest.raises(TelegramForbiddenError):
        await app.run(harness.settings)
    polling.assert_not_awaited()
    assert harness.session.closed


async def test_polling_failure_still_closes_session(make_harness, monkeypatch):
    harness = make_harness()
    monkeypatch.setattr(app, "Bot", lambda token: harness.bot)
    monkeypatch.setattr(app, "create_dispatcher", lambda settings: harness.dispatcher)
    monkeypatch.setattr(
        harness.dispatcher, "start_polling", AsyncMock(side_effect=RuntimeError("stopped")),
    )
    with pytest.raises(RuntimeError, match="stopped"):
        await app.run(harness.settings)
    assert harness.session.closed
