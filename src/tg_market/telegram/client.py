import logging
from contextlib import asynccontextmanager

from filelock import FileLock, Timeout
from telethon import TelegramClient

from tg_market.config import Settings

logger = logging.getLogger(__name__)


@asynccontextmanager
async def open_client(settings: Settings):
    """Открыть пользовательскую MTProto-сессию и освободить её ресурсы при выходе."""
    api_id, api_hash = settings.telegram_credentials()
    path = settings.session_path.expanduser().resolve()
    if not str(path).endswith(".session"):
        path = path.with_name(path.name + ".session")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Файл сессии защищён от одновременного открытия; блокировку держим до disconnect().
    lock = FileLock(str(path) + ".lock")
    try:
        lock.acquire(timeout=0)
    except Timeout:
        raise ValueError("Эта MTProto-сессия уже используется другим процессом") from None
    client = None
    try:
        client = TelegramClient(
            str(path), api_id, api_hash,
            # Live-приём включает Observer.run после регистрации обработчиков.
            receive_updates=False,
            sequential_updates=True,
            auto_reconnect=True,
            # RPC должен сразу вернуть срок FLOOD_WAIT, а не ждать его внутри Telethon.
            flood_sleep_threshold=0,
            request_retries=5,
            raise_last_call_error=True,
            connection_retries=5,
        )
        path.chmod(0o600)
        await client.start()
        me = await client.get_me()
        if me is None or me.bot:
            raise ValueError("Нужна пользовательская Telegram-сессия, не бот")
        logger.info("Сессия готова: @%s, user_id=%s", me.username or "без_username", me.id)
        yield client
    finally:
        try:
            if client is not None:
                await client.disconnect()
        finally:
            lock.release()
