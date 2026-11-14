from aiogram import Bot, Dispatcher
from worker.config import settings
import asyncio
import logging
from aiogram.filters import CommandStart
from aiogram.types import Message
from aiogram.filters import Command, CommandObject
from broker import send_command, broker
import asyncio
import logging

from typing import Callable, Awaitable, TypeVar
from aiogram.exceptions import TelegramNetworkError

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

        except (TelegramNetworkError, asyncio.TimeoutError, OSError) as e:
            logger.warning(
                "Telegram API недоступен: %s. "
                "Повторная попытка через %s сек.",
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
    answer = await send_command("ping")
    await message.answer(answer)


@dp.message(Command("join"))
async def join_channel(message: Message, command: CommandObject):
    args = (command.args or "").split()
    if not args:
        # logger.info("Команда /join: не указан канал, chat_id=%s", message.chat.id)
        await message.answer(
            "Укажи канал: /join @username"
        )
        return
    if len(args) > 1:
        # logger.info("Команда /join: лишние аргументы, chat_id=%s", message.chat.id)
        await message.answer("Укажи один канал без пробелов. Например: /join @username.")
        return
    # Сохранение истории может занять много времени; сразу подтверждаем получение команды.
    await message.answer("Проверяю подключение к каналу…")
    # try:
    #     # response = await request_command(
    #     #     bot_settings, "join_channel", payload={"channel": args[0]},
    #     # )
    # except TimeoutError:
    #     text = (
    #         "Не удалось дождаться результата подписки. "
    #         "Команда могла выполниться или ещё ожидает обработки. Проверь подписку в Telegram."
    #     )
    # except ClientResponseError as exc:
    #     if exc.status == 422:
    #         text = f"Некорректный канал: {exc.message}"
    #     elif exc.status == 503:
    #         text = "API не удалось связаться со смотрителем через RabbitMQ. Проверь его запуск."
    #     elif exc.status == 502:
    #         text = "API получил некорректный ответ смотрителя. Проверь подписку в Telegram и логи."
    #     else:
    #         text = f"Ошибка API (HTTP {exc.status}) при запросе подписки."
    # except ClientError:
    #     text = "Не удалось обратиться к API. Проверь запуск tg-market-api и TG_BOT_API_URL."
    # except ValueError:
    #     text = "API вернул некорректный ответ на запрос подписки."
    # else:
    #     result = response.result or {}
    #     if response.status == "failed":
    #         reason = response.error or "Причина не указана; проверь логи смотрителя."
    #         text = f"Не удалось подписаться на канал: {reason}"
    #     elif result.get("joined") is True:
    #         if result.get("already_joined") is True:
    #             text = "В канал уже войдено"
    #         else:
    #             text = f"Смотритель подписан на канал: {result.get('channel') or args[0]}"
    #     elif result.get("joined") is False and result.get("request_sent") is True:
    #         text = "Заявка на вступление отправлена. Ожидается одобрение администратора канала."
    #     else:
    #         logger.warning(
    #             "Команда command_id=%s name=join_channel: некорректный результат подписки",
    #             response.command_id,
    #         )
    #         text = "Смотритель вернул некорректный результат подписки."
    await message.answer("работает")


@dp.message(CommandStart())
async def command_start_handler(message: Message) -> None:
    await message.answer(f"Привет, <b>{message.from_user.full_name}</b>!")


async def main():
    logging.basicConfig(level=logging.INFO)
    await broker.connect()
    await telegram_retry(bot.delete_webhook)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())