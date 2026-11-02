import logging
from html import escape

from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, ReplyParameters
from aiohttp import ClientError, ClientResponseError

from tg_market_bot.config import BotSettings
from tg_market_bot.links import catalog_keyboard, product_context
from tg_market_bot.observer import join_channel_observer, ping_observer

logger = logging.getLogger(__name__)


class Feedback(StatesGroup):
    waiting_text = State()


async def show_catalog(message: Message, settings: BotSettings, context: str | None = None):
    keyboard = catalog_keyboard(settings, context)
    text = "TG Market — каталог одежды из Telegram-каналов."
    if keyboard is None:
        text += "\n\nMini App пока не подключена. Справка: /help, связь с владельцем: /feedback."
    elif context:
        text += "\n\nНажми кнопку, чтобы открыть товар в Mini App."
    else:
        text += "\n\nНажми кнопку, чтобы открыть каталог в Mini App."
    text += "\n\n/ping — проверить сессию смотрителя."
    text += "\n/join @username — подписать смотрителя на канал."
    await message.answer(text, reply_markup=keyboard)


async def start(
    message: Message, command: CommandObject, state: FSMContext, bot_settings: BotSettings,
):
    await state.clear()
    context = product_context(command.args)
    if context:
        await state.update_data(product_context=context)
    await show_catalog(message, bot_settings, context)


async def catalog(message: Message, state: FSMContext, bot_settings: BotSettings):
    await state.clear()
    await show_catalog(message, bot_settings)


async def help_command(message: Message, bot_settings: BotSettings):
    text = (
        "TG Market собирает объявления об одежде из Telegram-каналов в общий каталог.\n\n"
        "/catalog — открыть Mini App\n"
        "/ping — проверить сессию смотрителя\n"
        "/join @username — подписать смотрителя на канал\n"
        "/feedback — написать владельцу агрегатора\n"
        "/cancel — отменить ввод обращения\n"
        "/id — узнать свой Telegram ID\n\n"
        "Можно сразу отправить /feedback и текст обращения в одном сообщении. "
        "Для вопроса о товаре укажи его ссылку или начни с /feedback p_<public_id>."
    )
    if bot_settings.admin_chat_id is None:
        text += "\n\nПриём обращений пока не настроен."
    await message.answer(text)


async def identify(message: Message):
    if message.from_user is not None:
        await message.answer(
            f"Твой Telegram ID: {message.from_user.id}\nID чата: {message.chat.id}"
        )


async def ping(message: Message, bot_settings: BotSettings):
    await message.answer("Проверяю сессию смотрителя…")
    try:
        command = await ping_observer(bot_settings)
    except TimeoutError:
        text = "Не удалось дождаться результата проверки. Проверь, что API и смотритель запущены."
    except ClientError as exc:
        logger.warning("Ошибка обращения к API: %s", type(exc).__name__)
        text = "Не удалось обратиться к API. Проверь запуск tg-market-api и TG_BOT_API_URL."
    except ValueError as exc:
        logger.warning("Некорректный ответ API: %s", type(exc).__name__)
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
    await message.answer("Подписываю смотрителя на канал…")
    try:
        response = await join_channel_observer(bot_settings, args[0])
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


async def cancel(message: Message, state: FSMContext):
    pending = await state.get_state()
    await state.set_state(None)
    await message.answer(
        "Отправка обращения отменена." if pending else "Сейчас нет незавершённого обращения."
    )


async def deliver_feedback(
    message: Message, bot: Bot, state: FSMContext, settings: BotSettings,
):
    if settings.admin_chat_id is None or message.from_user is None:
        await message.answer("Приём обращений пока не настроен.")
        return
    user = message.from_user
    data = await state.get_data()
    header = (
        "Обратная связь TG Market\n"
        f'От: <a href="tg://user?id={user.id}">{escape(user.full_name)}</a>\n'
        f"Telegram ID: {user.id}"
    )
    if user.username:
        header += f"\nUsername: @{escape(user.username)}"
    if data.get("product_context"):
        header += f"\nТовар: {escape(data['product_context'])}"
    try:
        context_message = await bot.send_message(
            settings.admin_chat_id, header, parse_mode=ParseMode.HTML,
        )
        # Copy the original separately so even a 4096-character message fits without truncation.
        await bot.copy_message(
            chat_id=settings.admin_chat_id,
            from_chat_id=message.chat.id,
            message_id=message.message_id,
            reply_parameters=ReplyParameters(message_id=context_message.message_id),
        )
    except TelegramAPIError as exc:
        logger.warning("Не удалось передать обращение: %s", type(exc).__name__)
        await message.answer(
            "Не удалось передать обращение администратору. "
            "Повтори сообщение чуть позже или используй /cancel."
        )
        return
    await state.set_state(None)
    await message.answer("Обращение передано администратору. Спасибо!")


async def feedback(
    message: Message, command: CommandObject, bot: Bot,
    state: FSMContext, bot_settings: BotSettings,
):
    if bot_settings.admin_chat_id is None:
        await message.answer("Приём обращений пока не настроен.")
        return
    text = (command.args or "").strip()
    parts = text.split(maxsplit=1)
    context = product_context(parts[0]) if parts else None
    if context:
        await state.update_data(product_context=context)
        text = parts[1].strip() if len(parts) > 1 else ""
    await state.set_state(Feedback.waiting_text)
    if text:
        await deliver_feedback(message, bot, state, bot_settings)
        return
    await message.answer(
        "Напиши обращение одним текстовым сообщением. "
        "При необходимости добавь ссылку на товар. Отмена: /cancel."
    )


async def feedback_text(
    message: Message, bot: Bot, state: FSMContext, bot_settings: BotSettings,
):
    if message.text and message.text.strip():
        await deliver_feedback(message, bot, state, bot_settings)
    else:
        await feedback_requires_text(message)


async def feedback_requires_text(message: Message):
    await message.answer("Пришли обращение текстом. Для отмены используй /cancel.")


async def fallback(message: Message):
    await message.answer("Каталог: /catalog. Для связи с владельцем используй /feedback.")


def create_router() -> Router:
    router = Router(name="market_bot")
    router.message.filter(F.chat.type == ChatType.PRIVATE)
    router.message.register(start, CommandStart())
    router.message.register(ping, Command("ping"))
    router.message.register(join_channel, Command("join"))
    router.message.register(feedback_text, Feedback.waiting_text, F.text)
    router.message.register(feedback_requires_text, Feedback.waiting_text)
    router.message.register(fallback)
    return router
