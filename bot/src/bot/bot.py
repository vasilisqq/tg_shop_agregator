import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramNetworkError, TelegramServerError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import Message
from broker import send_command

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


@dp.message(Command("sync"))
async def check_observer(message: Message, command: CommandObject):
    args = (command.args or "").split()
    if not args or len(args) < 2:
        await message.answer("Укажи правильно аргументы: /sync @username link_first_post")
        return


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
async def join_channel(message: Message, command: CommandObject):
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
