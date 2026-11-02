import logging

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    MenuButtonCommands,
    MenuButtonWebApp,
    WebAppInfo,
)

from tg_market_bot.config import BotSettings
from tg_market_bot.handlers import create_router
from tg_market_bot.links import mini_app_url

logger = logging.getLogger(__name__)

COMMANDS = [
    BotCommand(command="start", description="Открыть TG Market"),
    BotCommand(command="ping", description="Проверить сессию смотрителя"),
    BotCommand(command="join", description="Подписать смотрителя на канал"),
]


def create_dispatcher(settings: BotSettings) -> Dispatcher:
    dispatcher = Dispatcher(
        events_isolation=SimpleEventIsolation(),
        bot_settings=settings,
    )
    dispatcher.include_router(create_router())
    return dispatcher


async def configure_bot(bot: Bot, settings: BotSettings) -> None:
    await bot.set_my_commands(COMMANDS, scope=BotCommandScopeAllPrivateChats())
    url = mini_app_url(settings)
    menu = (
        MenuButtonWebApp(text="Каталог", web_app=WebAppInfo(url=url))
        if url else MenuButtonCommands()
    )
    await bot.set_chat_menu_button(menu_button=menu)
    await bot.delete_webhook(drop_pending_updates=False)


async def run(settings: BotSettings) -> None:
    bot = Bot(settings.token.get_secret_value())
    dispatcher = create_dispatcher(settings)
    try:
        async with bot.context():
            me = await bot.me()
            await configure_bot(bot, settings)
            logger.info("Бот @%s (%s) запущен через long polling", me.username, me.id)
            await dispatcher.start_polling(
                bot,
                polling_timeout=settings.polling_timeout,
                allowed_updates=dispatcher.resolve_used_update_types(),
                close_bot_session=False,
            )
    finally:
        await dispatcher.fsm.close()
