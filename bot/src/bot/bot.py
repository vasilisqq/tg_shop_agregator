import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import TypeVar

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramNetworkError, TelegramServerError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import Message
from broker import send_command
from pydantic import ValidationError

from worker.config import settings
from worker.schemas.queue_schemas import QueueRequest

logger = logging.getLogger(__name__)


T = TypeVar("T")


async def telegram_retry(
    operation: Callable[[], Awaitable[T]],
    max_delay: int = 60,
) -> T:
    """
    Повторяет Telegram API запрос при сетевых ошибках.

    Задержка увеличивается:
    2 → 4 → 8 → 16 → 32 → 60 секунд.

    Повторяет попытки бесконечно, пока запрос не выполнится
    или пока процесс не будет остановлен.
    """

    delay = 2

    while True:
        try:
            # Выполняем переданную операцию
            return await operation()

        except (TimeoutError, TelegramNetworkError, OSError, TelegramServerError) as e:
            logger.warning(
                "Telegram API недоступен: %s. Повторная попытка через %s сек.",
                e,
                delay,
            )

            # Ждём перед повторной попыткой
            await asyncio.sleep(delay)

            # Увеличиваем задержку, но не больше max_delay
            delay = min(delay * 2, max_delay)


bot = Bot(settings.TG_BOT_TOKEN)
dp = Dispatcher()


@dp.message(Command("ping"))
async def check_observer(message: Message):
    await message.answer("проверка парсера")
    answer = await send_command(QueueRequest(command="ping"))
    if answer is not None:
        await message.answer(answer)


def _sync_post_id(channel: str, post: str) -> int:
    if not (post.isascii() and post.isdecimal()):
        match = re.fullmatch(
            r"(?:https?://)?t\.me/(?:s/)?([a-z0-9_]+)/([0-9]+)(?:[?#].*)?",
            post,
            flags=re.IGNORECASE | re.ASCII,
        )
        if match is None:
            raise ValueError(
                "Укажи ID поста или ссылку вида https://t.me/username/1500."
            )
        username, post = match.groups()
        if username.lower() != channel.removeprefix("@").lower():
            raise ValueError("Ссылка должна вести на пост в указанном канале.")
    if len(post) > 10:
        raise ValueError("Некорректный ID начального поста.")
    return int(post)


@dp.message(Command("sync"))
async def sync_channel(message: Message, command: CommandObject):
    args = (command.args or "").split()
    if not 1 <= len(args) <= 2:
        await message.answer("Укажи канал: /sync @username [ID или ссылка на пост]")
        return

    channel = args[0]
    try:
        request = QueueRequest(
            command="sync",
            entity=channel,
            from_message_id=_sync_post_id(channel, args[1]) if len(args) == 2 else None,
        )
    except ValidationError:
        await message.answer("Некорректный ID начального поста.")
        return
    except ValueError as error:
        await message.answer(str(error))
        return

    answer = await send_command(request)
    await message.answer(answer or "Команда синхронизации уже отправлена.")


@dp.message(Command("join"))
async def join_channel(message: Message, command: CommandObject):
    args = (command.args or "").split()
    if not args:
        await message.answer("Укажи канал: /join @username")
        return
    if len(args) > 1:
        await message.answer(
            "Укажи один канал без пробелов. Например: /join @username."
        )
        return
    await message.answer("Проверяю подключение к каналу…")
    answer = await send_command(QueueRequest(command="join", entity=args[0]))
    await message.answer(answer)


@dp.message(Command("leave"))
async def leave_channel(message: Message, command: CommandObject):
    args = (command.args or "").split()
    if not args:
        await message.answer("Укажи канал: /leave @username")
        return
    if len(args) > 1:
        await message.answer(
            "Укажи один канал без пробелов. Например: /leave @username."
        )
        return
    await message.answer("Проверяю подключение к каналу…")
    answer = await send_command(QueueRequest(command="leave", entity=args[0]))
    await message.answer(answer)


@dp.message(CommandStart())
async def command_start_handler(message: Message) -> None:
    await message.answer(f"Привет, <b>{message.from_user.full_name}</b>!")


async def start_bot():
    logging.basicConfig(level=logging.INFO)
    await telegram_retry(bot.delete_webhook)
    await dp.start_polling(bot)
