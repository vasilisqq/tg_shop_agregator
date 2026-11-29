import sys
from datetime import UTC, datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.filters import CommandObject
from aiogram.types import Message, Update
from pydantic import SecretStr, ValidationError

from worker.schemas.queue_schemas import QueueRequest


@pytest.fixture
def bot_module(monkeypatch):
    send = AsyncMock(return_value="Синхронизация запущена.")
    monkeypatch.setitem(sys.modules, "broker", SimpleNamespace(send_command=send))
    monkeypatch.setattr(
        "worker.settings.bot_settings",
        lambda: SimpleNamespace(
            TG_BOT_TOKEN=SecretStr("123:offline-test"), BOT_ALLOWED_USER_IDS=[42]
        ),
    )
    path = Path(__file__).resolve().parents[1] / "bot/src/bot/bot.py"
    spec = spec_from_file_location("bot_sync_test", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, send


@pytest.fixture
def handler(bot_module):
    module, send = bot_module
    return module.sync_channel, send


@pytest.mark.asyncio
async def test_bot_retry_logs_delay_not_raw_telegram_error(
    bot_module, monkeypatch, caplog
):
    module, _ = bot_module
    sleep = AsyncMock()
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=sleep))
    operation = AsyncMock(
        side_effect=[TimeoutError("private_bot_token_url_marker"), True]
    )

    assert await module.telegram_retry(operation)

    sleep.assert_awaited_once_with(2)
    assert "error_type=TimeoutError attempt=1 retry_in_s=2" in caplog.text
    assert "private_bot_token_url_marker" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "start_id"),
    [
        ("@shop", None),
        ("@shop 1500", 1500),
        ("@shop https://t.me/SHOP/1500?single", 1500),
        ("@shop t.me/s/shop/1500", 1500),
    ],
)
async def test_sync_command_sends_numeric_id_or_resume(handler, args, start_id):
    sync_channel, send = handler
    message = SimpleNamespace(answer=AsyncMock())

    await sync_channel(message, CommandObject(command="sync", args=args))

    send.assert_awaited_once_with(
        QueueRequest(command="sync", entity="@shop", from_message_id=start_id)
    )
    message.answer.assert_awaited_once_with("Синхронизация запущена.")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "hint"),
    [
        (None, "Укажи канал"),
        ("@shop 1500 1600", "Укажи канал"),
        ("@shop https://t.me/other/1500", "в указанном канале"),
        ("@shop https://t.me.example/shop/1500", "Укажи ID поста"),
        ("@shop 0", "Некорректный ID"),
        ("@shop 2147483648", "Некорректный ID"),
    ],
)
async def test_invalid_sync_command_does_not_contact_worker(handler, args, hint):
    sync_channel, send = handler
    message = SimpleNamespace(answer=AsyncMock())

    await sync_channel(message, CommandObject(command="sync", args=args))

    send.assert_not_awaited()
    assert hint in message.answer.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command", ["/ping", "/join @shop", "/sync @shop", "/leave @shop"]
)
@pytest.mark.parametrize(
    ("user_id", "chat_type", "operator_ids", "allowed"),
    [
        (42, "private", [42], True),
        (43, "private", [42], False),
        (42, "supergroup", [42], False),
        (None, "private", [42], False),
        (42, "private", [], False),
    ],
)
async def test_bot_gates_all_operator_commands_in_dispatcher(
    bot_module, monkeypatch, command, user_id, chat_type, operator_ids, allowed
):
    module, send = bot_module
    monkeypatch.setattr(module.settings, "BOT_ALLOWED_USER_IDS", operator_ids)
    answer = AsyncMock()
    monkeypatch.setattr(Message, "answer", answer)
    update = Update.model_validate(
        {
            "update_id": 1,
            "message": {
                "message_id": 10,
                "date": datetime.now(UTC),
                "chat": {"id": 100, "type": chat_type},
                "from": {"id": user_id, "is_bot": False, "first_name": "Test"}
                if user_id
                else None,
                "text": command,
            },
        }
    )
    await module.dp.feed_update(module.bot, update)
    if allowed:
        send.assert_awaited_once()
        assert answer.await_count > 0
    else:
        send.assert_not_awaited()
        answer.assert_not_awaited()


@pytest.mark.parametrize("value", [True, "1500", 0, -1, 2**31])
def test_queue_does_not_accept_invalid_start_ids(value):
    with pytest.raises(ValidationError):
        QueueRequest.model_validate(
            {"command": "sync", "entity": "@shop", "from_message_id": value}
        )
