import asyncio
import re
from collections.abc import Awaitable, Callable
from time import perf_counter
from typing import Any

from aiogram import Bot, Dispatcher, Router
from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramNetworkError, TelegramServerError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.methods import Response, TelegramMethod
from aiogram.types import Message, TelegramObject
from broker import send_command
from pydantic import ValidationError

from worker.observability import EventLogger, elapsed_ms, log_context, request_id
from worker.schemas.queue_schemas import QueueRequest
from worker.settings import bot_settings

log = EventLogger("bot.handlers")


async def telegram_retry[T](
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

    delay, attempt = 2, 1
    while True:
        try:
            result = await operation()
        except (
            TimeoutError,
            TelegramNetworkError,
            OSError,
            TelegramServerError,
        ) as error:
            log.warning(
                "bot.telegram_retry",
                outcome="retry",
                error_type=type(error).__name__,
                attempt=attempt,
                retry_in_s=delay,
            )
            await asyncio.sleep(delay)
            attempt += 1
            delay = min(delay * 2, max_delay)
        else:
            log.debug("bot.telegram_retry", outcome="completed", attempt=attempt)
            return result


settings = bot_settings()
bot = Bot(settings.TG_BOT_TOKEN.get_secret_value())
dp = Dispatcher()
operations = Router()
dp.include_router(operations)


async def log_telegram_call[T](
    make_request: NextRequestMiddlewareType[T], bot: Bot, method: TelegramMethod[T]
) -> Response[T]:
    # Observe aiogram's polling attempts too; its retry/backoff behavior stays unchanged.
    started = perf_counter()
    operation = type(method).__name__
    try:
        result = await make_request(bot, method)
    except Exception as error:
        log.warning(
            "bot.telegram",
            operation=operation,
            outcome="failed",
            error_type=type(error).__name__,
            elapsed_ms=elapsed_ms(started),
        )
        raise
    log.debug(
        "bot.telegram",
        operation=operation,
        outcome="completed",
        elapsed_ms=elapsed_ms(started),
    )
    return result


async def log_bot_message(
    handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
    event: TelegramObject,
    data: dict[str, Any],
) -> Any:
    assert isinstance(event, Message)
    # A Telegram message ID is local to a chat. A fresh request ID links this update to RPC.
    with log_context(request_id=request_id(), bot_message_id=event.message_id):
        try:
            return await handler(event, data)
        except Exception as error:
            log.error("bot.message", outcome="failed", error_type=type(error).__name__)
            raise


bot.session.middleware.register(log_telegram_call)
dp.message.outer_middleware.register(log_bot_message)


async def require_operator(
    handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
    event: TelegramObject,
    data: dict[str, Any],
) -> Any:
    assert isinstance(event, Message)
    # Always check the Telegram user ID and keep operational replies out of group chats.
    if (
        event.chat.type != ChatType.PRIVATE
        or event.from_user is None
        or event.from_user.id not in settings.BOT_ALLOWED_USER_IDS
    ):
        log.info("bot.command", outcome="rejected", reason="not_operator")
        return None
    return await handler(event, data)


operations.message.middleware.register(require_operator)


@operations.message(Command("ping"))
async def check_observer(message: Message):
    await message.answer("проверка парсера")
    answer = await send_command(QueueRequest(command="ping"))
    if answer is not None:
        await message.answer(answer)


def _sync_post_id(channel: str, post: str) -> int:
    # Treat a permalink as an ID only if it belongs to the requested channel.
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


@operations.message(Command("sync"))
async def sync_channel(message: Message, command: CommandObject):
    args = (command.args or "").split()
    if not 1 <= len(args) <= 2:
        log.info("bot.command", command="sync", outcome="rejected", reason="usage")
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
        log.info(
            "bot.command", command="sync", outcome="rejected", reason="invalid_start_id"
        )
        await message.answer("Некорректный ID начального поста.")
        return
    except ValueError as error:
        log.info(
            "bot.command",
            command="sync",
            outcome="rejected",
            reason="invalid_start_argument",
        )
        await message.answer(str(error))
        return

    answer = await send_command(request)
    await message.answer(answer or "Команда синхронизации уже отправлена.")


@operations.message(Command("join"))
async def join_channel(message: Message, command: CommandObject):
    args = (command.args or "").split()
    if not args:
        log.info(
            "bot.command", command="join", outcome="rejected", reason="missing_channel"
        )
        await message.answer("Укажи канал: /join @username")
        return
    if len(args) > 1:
        log.info("bot.command", command="join", outcome="rejected", reason="usage")
        await message.answer(
            "Укажи один канал без пробелов. Например: /join @username."
        )
        return
    await message.answer("Проверяю подключение к каналу…")
    answer = await send_command(QueueRequest(command="join", entity=args[0]))
    await message.answer(answer or "Команда подключения уже отправлена.")


@operations.message(Command("leave"))
async def leave_channel(message: Message, command: CommandObject):
    args = (command.args or "").split()
    if not args:
        log.info(
            "bot.command", command="leave", outcome="rejected", reason="missing_channel"
        )
        await message.answer("Укажи канал: /leave @username")
        return
    if len(args) > 1:
        log.info("bot.command", command="leave", outcome="rejected", reason="usage")
        await message.answer(
            "Укажи один канал без пробелов. Например: /leave @username."
        )
        return
    await message.answer("Проверяю подключение к каналу…")
    answer = await send_command(QueueRequest(command="leave", entity=args[0]))
    await message.answer(answer or "Команда отключения уже отправлена.")


@dp.message(CommandStart())
async def command_start_handler(message: Message) -> None:
    if message.from_user is not None:
        await message.answer(f"Привет, <b>{message.from_user.full_name}</b>!")
    else:
        await message.answer("Привет!")
    log.info("bot.command", command="start", outcome="replied")


async def start_bot() -> None:
    if not settings.BOT_ALLOWED_USER_IDS:
        log.warning("bot.access", outcome="disabled", reason="no_operators")
    async with bot:
        log.info("bot.polling", outcome="preparing", operation="delete_webhook")
        await telegram_retry(bot.delete_webhook)
        log.info("bot.polling", outcome="starting")
        try:
            await dp.start_polling(bot, close_bot_session=False)
        finally:
            log.info("bot.polling", outcome="stopped")
