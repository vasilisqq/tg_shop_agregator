import asyncio
import logging
import signal
import sys

from aio_pika.exceptions import AMQPException
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from telethon import errors

from tg_market.command_worker import CommandWorker
from tg_market.config import settings
from tg_market.db.database import db
from tg_market.db.migrate import migrate
from tg_market.telegram.client import open_client

logger = logging.getLogger(__name__)


async def run() -> None:
    """Держать пользовательскую сессию и получать команды через RabbitMQ."""
    logger.info("Обновление миграций")
    try:
        # Синхронный Alembic выполняется вне event loop до запуска обработчика команд.
        await asyncio.wait_for(
            asyncio.to_thread(migrate, settings),
            timeout=1.0,
        )
    except TimeoutError as exc:
        logger.error("Миграции превысили лимит времени 1 сек")
        raise RuntimeError("Запуск остановлен: миграции не завершились вовремя") from exc
    logger.info("Миграции выполнены")

    try:
        async with open_client(settings) as client:
            worker = CommandWorker(client)
            await worker.run()
    finally:
        await db.close()


async def _run_until_stopped() -> None:
    loop = asyncio.get_running_loop()
    # Отмена задачи по SIGTERM позволяет выполнить finally у worker, Telegram-клиента и БД.
    loop.add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    try:
        await run()
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def main() -> None:
    try:
        logging.basicConfig(
            level=settings.log_level, format="%(asctime)s %(levelname)s %(message)s"
        )
        logging.getLogger("telethon").setLevel(logging.WARNING)
        asyncio.run(_run_until_stopped())
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\nПриложение остановлено.")
    except EOFError:
        print("Для первого входа запусти tg-market в интерактивном терминале.", file=sys.stderr)
        raise SystemExit(1) from None
    except AMQPException:
        print("Ошибка RabbitMQ. Проверь TG_RABBITMQ_URL и доступность сервера.", file=sys.stderr)
        raise SystemExit(1) from None
    except (ValidationError, ValueError, errors.RPCError, OSError, RuntimeError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except SQLAlchemyError:
        # Текст исключения может содержать адрес подключения или содержимое постов.
        print("Ошибка базы данных. Проверь TG_DATABASE_URL, доступ и миграции.", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
