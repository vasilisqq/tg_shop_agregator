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
from tg_market.extraction_worker import ExtractionWorker
from tg_market.parsing.llm import open_extractor
from tg_market.storage import open_storage
from tg_market.telegram.client import open_client


async def run() -> None:
    """Открыть смотритель с начальной сверкой, live-обновлениями и командами RabbitMQ."""
    try:
        # открываю s3 соединение,
        # класс соединение с llm,
        # telegram клиента
        async with (
            open_storage(settings) as storage,
            open_extractor(settings) as extractor,
            open_client(settings) as client,
        ):
            worker = CommandWorker(client, photo_storage=storage)
            if extractor is None:
                await worker.run()
            else:
                tasks = [
                    asyncio.create_task(worker.run(), name="observer"),
                    asyncio.create_task(
                        ExtractionWorker(db, extractor, settings).run(), name="product-extraction",
                    ),
                ]
                try:
                    done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                    raise RuntimeError("Фоновый обработчик неожиданно завершился")
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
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
        # настройка логера
        logging.basicConfig(
            level=settings.log_level, format="%(asctime)s %(levelname)s %(message)s"
        )
        # логер для телетона ограничиваю, чтобы не спамил
        logging.getLogger("telethon").setLevel(logging.WARNING)
        # запуск смотрителя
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
