import os
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import (
    CopyMessage,
    DeleteWebhook,
    GetMe,
    SendMessage,
    SetChatMenuButton,
    SetMyCommands,
)
from aiogram.types import Chat, Message, MessageEntity, MessageId, PhotoSize, Update, User

from tg_market_bot.app import create_dispatcher
from tg_market_bot.config import BotSettings

TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
NOW = datetime(2026, 10, 31, tzinfo=UTC)


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.fail_next = None
        self.closed = False

    async def close(self):
        self.closed = True

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109 - aiogram session API
        self.calls.append(method)
        if self.fail_next is not None and isinstance(method, self.fail_next):
            self.fail_next = None
            raise TelegramForbiddenError(method=method, message="Forbidden")
        if isinstance(method, GetMe):
            return User(id=123456, is_bot=True, first_name="Market", username="market_test_bot")
        if isinstance(method, SendMessage):
            return Message(
                message_id=len(self.calls), date=NOW, text=method.text,
                chat=Chat(
                    id=method.chat_id, type="private" if method.chat_id > 0 else "supergroup",
                ),
            )
        if isinstance(method, CopyMessage):
            return MessageId(message_id=len(self.calls))
        if isinstance(method, DeleteWebhook | SetMyCommands | SetChatMenuButton):
            return True
        raise AssertionError(f"Unexpected Bot API method: {type(method).__name__}")

    async def stream_content(self, url, **kwargs):
        yield b""


@dataclass
class Harness:
    settings: BotSettings
    bot: Bot
    dispatcher: Dispatcher
    session: RecordingSession
    update_id: int = 0

    async def feed(self, text, *, user_id=42, chat_type="private"):
        self.update_id += 1
        entities = None
        if text and text.startswith("/"):
            entities = [MessageEntity(type="bot_command", offset=0, length=len(text.split()[0]))]
        message = Message(
            message_id=self.update_id,
            date=NOW,
            chat=Chat(id=user_id if chat_type == "private" else -100123, type=chat_type),
            from_user=User(id=user_id, is_bot=False, first_name="<Tester & friend>"),
            text=text,
            entities=entities,
            photo=[PhotoSize(file_id="photo", file_unique_id="unique", width=10, height=10)]
            if text is None else None,
        )
        await self.dispatcher.feed_update(
            self.bot, Update(update_id=self.update_id, message=message),
        )
        return message

    def messages(self, chat_id=42):
        return [call for call in self.session.calls
                if isinstance(call, SendMessage) and call.chat_id == chat_id]

    def copies(self):
        return [call for call in self.session.calls if isinstance(call, CopyMessage)]


@pytest.fixture(autouse=True)
def isolate_environment(monkeypatch):
    for name in os.environ:
        if name.startswith("TG_"):
            monkeypatch.delenv(name)


@pytest.fixture
async def make_harness():
    instances = []

    def factory(**overrides):
        values = {
            "token": TOKEN,
            "admin_chat_id": 900,
            "mini_app_url": "https://mini.example/catalog?lang=ru#home",
        }
        values.update(overrides)
        settings = BotSettings(_env_file=None, **values)
        session = RecordingSession()
        bot = Bot(settings.token.get_secret_value(), session=session)
        harness = Harness(settings, bot, create_dispatcher(settings), session)
        instances.append(harness)
        return harness

    yield factory
    for harness in instances:
        await harness.dispatcher.fsm.close()
        await harness.bot.session.close()
