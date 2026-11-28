from contextlib import asynccontextmanager
from time import perf_counter

from filelock import FileLock, Timeout
from telethon import TelegramClient, utils
from telethon.tl.types import User

from worker.config import settings
from worker.observability import EventLogger, elapsed_ms

log = EventLogger(__name__)


@asynccontextmanager
async def open_client():
    """Открыть пользовательскую MTProto-сессию и освободить её ресурсы при выходе."""
    path = settings.session_path.expanduser().resolve()
    if not str(path).endswith(".session"):
        path = path.with_name(path.name + ".session")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Файл сессии защищён от одновременного открытия; блокировку держим до disconnect().
    lock = FileLock(str(path) + ".lock")
    try:
        lock.acquire(timeout=0)
    except Timeout:
        log.error("telegram.session", outcome="rejected", reason="session_locked")
        raise ValueError(
            "Эта MTProto-сессия уже используется другим процессом"
        ) from None
    log.debug("telegram.session", outcome="locked")
    client = None
    started = perf_counter()
    try:
        client = TelegramClient(
            str(path),
            int(settings.TG_API_ID),
            settings.TG_API_HASH,
            # Observer включает обновления после восстановления каналов и регистрации callback.
            receive_updates=False,
            sequential_updates=True,
            connection_retries=5,
            # Telethon waits for short FLOOD_WAITs itself; long ones reach the caller.
            flood_sleep_threshold=60,
        )
        path.chmod(0o600)
        log.info("telegram.session", outcome="connecting")
        await utils.maybe_async(client.start())
        me = await client.get_me()
        if not isinstance(me, User) or me.bot:
            log.error("telegram.session", outcome="rejected", reason="not_user_session")
            raise ValueError("Нужна пользовательская Telegram-сессия, не бот")
        log.info("telegram.session", outcome="ready", elapsed_ms=elapsed_ms(started))
        yield client
    finally:
        try:
            if client is not None:
                await utils.maybe_async(client.disconnect())
                log.info("telegram.session", outcome="disconnected")
        finally:
            lock.release()
            log.debug("telegram.session", outcome="unlocked")
