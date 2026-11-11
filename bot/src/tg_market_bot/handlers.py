import logging

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import Message
from aiohttp import ClientError, ClientResponseError

from tg_market_bot.config import BotSettings
from tg_market_bot.links import catalog_keyboard, product_context
from tg_market_bot.observer import request_command

logger = logging.getLogger(__name__)


async def start(message: Message, command: CommandObject, bot_settings: BotSettings):
    """Подготовить кнопку каталога или товара из аргумента /start."""
    context = product_context(command.args)
    keyboard = catalog_keyboard(bot_settings, context)
    text = "TG Market — каталог одежды из Telegram-каналов."
    if keyboard is None:
        text += "\n\nMini App пока не подключена."
    elif context:
        text += "\n\nНажми кнопку, чтобы открыть товар в Mini App."
    else:
        text += "\n\nНажми кнопку, чтобы открыть каталог в Mini App."
    text += "\n\n/ping — проверить сессию смотрителя."
    text += "\n/join @username — подписать смотрителя на канал."
    await message.answer(text, reply_markup=keyboard)


async def ping(message: Message, bot_settings: BotSettings):
    """Проверить ответ смотрителя и подключение его пользовательской Telegram-сессии."""
    await message.answer("Проверяю сессию смотрителя…")
    try:
        command = await request_command(bot_settings, "ping")
    except TimeoutError:
        text = "Не удалось дождаться результата проверки. Проверь, что API и смотритель запущены."
    except ClientError:
        text = "Не удалось обратиться к API. Проверь запуск tg-market-api и TG_BOT_API_URL."
    except ValueError:
        text = "API вернул некорректный ответ на проверку сессии."
    else:
        result = command.result or {}
        if command.status == "failed":
            text = "Смотритель сообщил об ошибке проверки. Подробности — в его логах."
        elif result.get("pong") is True and result.get("telegram_connected") is True:
            text = "Смотритель отвечает. Сессия Telegram подключена."
        elif result.get("pong") is True and result.get("telegram_connected") is False:
            text = "Смотритель отвечает, но сессия Telegram отключена."
        else:
            text = "Смотритель вернул некорректный результат проверки сессии."
    await message.answer(text)


async def join_channel(message: Message, command: CommandObject, bot_settings: BotSettings):
    args = (command.args or "").split()
    if not args:
        logger.info("Команда /join: не указан канал, chat_id=%s", message.chat.id)
        await message.answer(
            "Укажи канал: /join @username или /join https://t.me/username.\n"
            "Также поддерживаются пригласительная ссылка и ID известного смотрителю канала."
        )
        return
    if len(args) > 1:
        logger.info("Команда /join: лишние аргументы, chat_id=%s", message.chat.id)
        await message.answer("Укажи один канал без пробелов. Например: /join @username.")
        return
    # Сохранение истории может занять много времени; сразу подтверждаем получение команды.
    await message.answer("Проверяю подключение к каналу…")
    try:
        response = await request_command(
            bot_settings, "join_channel", payload={"channel": args[0]},
        )
    except TimeoutError:
        text = (
            "Не удалось дождаться результата подписки. "
            "Команда могла выполниться или ещё ожидает обработки. Проверь подписку в Telegram."
        )
    except ClientResponseError as exc:
        if exc.status == 422:
            text = f"Некорректный канал: {exc.message}"
        elif exc.status == 503:
            text = "API не удалось связаться со смотрителем через RabbitMQ. Проверь его запуск."
        elif exc.status == 502:
            text = "API получил некорректный ответ смотрителя. Проверь подписку в Telegram и логи."
        else:
            text = f"Ошибка API (HTTP {exc.status}) при запросе подписки."
    except ClientError:
        text = "Не удалось обратиться к API. Проверь запуск tg-market-api и TG_BOT_API_URL."
    except ValueError:
        text = "API вернул некорректный ответ на запрос подписки."
    else:
        result = response.result or {}
        if response.status == "failed":
            reason = response.error or "Причина не указана; проверь логи смотрителя."
            text = f"Не удалось подписаться на канал: {reason}"
        elif result.get("joined") is True:
            if result.get("already_joined") is True:
                text = "В канал уже войдено"
            else:
                text = f"Смотритель подписан на канал: {result.get('channel') or args[0]}"
        elif result.get("joined") is False and result.get("request_sent") is True:
            text = "Заявка на вступление отправлена. Ожидается одобрение администратора канала."
        else:
            logger.warning(
                "Команда command_id=%s name=join_channel: некорректный результат подписки",
                response.command_id,
            )
            text = "Смотритель вернул некорректный результат подписки."
    await message.answer(text)


async def fallback(message: Message):
    await message.answer(
        "/start — открыть TG Market.\n"
        "/ping — проверить сессию смотрителя.\n"
        "/join @username — подписать смотрителя на канал."
    )


def create_router() -> Router:
    """Команды и справка доступны только в личных чатах с ботом."""
    router = Router(name="market_bot")
    router.message.filter(F.chat.type == ChatType.PRIVATE)
    router.message.register(start, CommandStart())
    router.message.register(ping, Command("ping"))
    router.message.register(join_channel, Command("join"))
    # Общий обработчик идёт последним, иначе он перехватит и известные команды.
    router.message.register(fallback)
    return router
