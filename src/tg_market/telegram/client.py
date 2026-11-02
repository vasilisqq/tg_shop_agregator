from contextlib import asynccontextmanager

from filelock import FileLock, Timeout
from telethon import TelegramClient

from tg_market.config import Settings


@asynccontextmanager
async def open_client(settings: Settings):
    api_id, api_hash = settings.telegram_credentials()
    # expanduser - раскрывает тильду в пути
    # resolve - превращает путь в абсолютный, раскрывает
    # сим линки, заменяет ..
    path = settings.session_path.expanduser().resolve()
    if not str(path).endswith(".session"):
        # берем директорию файла и подставляем безопасно имя файла + расширение
        path = path.with_name(path.name + ".session")
        # 0о - восьмиричная система, 700 - все  права для владдельца файла
        # у группы и остальных пользователей нет прав никаких
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # объект блока файла
    lock = FileLock(str(path) + ".lock")
    try:
        # блокировка файла для одиночного использования сессии
        lock.acquire(timeout=0)
    except Timeout:
        raise ValueError("Эта MTProto-сессия уже используется другим процессом") from None
    client = None
    try:
        client = TelegramClient(
            str(path), api_id, api_hash,
            receive_updates=False,
            sequential_updates=True,
            auto_reconnect=True,
            # RPC должен сразу вернуть срок FLOOD_WAIT, а не ждать его внутри Telethon.
            flood_sleep_threshold=0,
            request_retries=5,
            raise_last_call_error=True,
            connection_retries=5,
        )
        # меняем права только на чтение и запись
        path.chmod(0o600)
        # использовать старт или коннект бесмесленно, если клиент
        # авторизован, то start просто обнаружит активную сессию. 
        await client.start()
        me = await client.get_me()
        if me is None or me.bot:
            raise ValueError("Нужна пользовательская Telegram-сессия, не бот")
        # возвращаем клиента
        yield client
    finally:
        try:
            # корректно заверщаем сессию
            if client is not None:
                await client.disconnect()
        finally:
            # разблокировка файла
            lock.release()
