import logging
from contextlib import asynccontextmanager

import uvicorn
from aio_pika.exceptions import AMQPException
from fastapi import FastAPI, HTTPException, Request

from tg_market.config import settings
from tg_market.messaging import (
    create_broker,
    declare_command_queues,
    request_command,
)
from tg_market.schemas import CommandMessage, CommandResult
from tg_market.telegram.references import parse_channel_reference

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Разделять одно подключение к RabbitMQ между HTTP-запросами приложения."""
    broker = create_broker()
    app.state.broker = broker
    try:
        await broker.connect()
        await declare_command_queues(broker)
        yield
    finally:
        await broker.stop()


app = FastAPI(title="TG Market API", lifespan=lifespan)


@app.post("/commands")
async def submit_command(message: CommandMessage, request: Request) -> CommandResult:
    """Проверить команду, передать её в RabbitMQ и вернуть итог работы смотрителя."""
    logger.info(
        "Команда command_id=%s name=%s: HTTP-запрос принят", message.command_id, message.name,
    )
    # Некорректный канал отклоняем до публикации в очередь.
    if message.name == "join_channel":
        try:
            parse_channel_reference(message.payload.get("channel"))
        except ValueError as exc:
            logger.warning(
                "Команда command_id=%s name=%s: некорректные параметры: %s",
                message.command_id, message.name, exc,
            )
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        response = await request_command(request.app.state.broker, message)
    except TimeoutError as exc:
        logger.warning(
            "Команда command_id=%s name=%s: таймаут ожидания смотрителя",
            message.command_id, message.name,
        )
        raise HTTPException(status_code=504, detail="Ответ смотрителя не получен вовремя.") from exc
    except (AMQPException, OSError) as exc:
        logger.warning(
            "Команда command_id=%s name=%s: ошибка RabbitMQ: %s",
            message.command_id, message.name, type(exc).__name__,
        )
        raise HTTPException(
            status_code=503, detail="Не удалось связаться со смотрителем через RabbitMQ.",
        ) from exc
    except ValueError as exc:
        logger.warning(
            "Команда command_id=%s name=%s: некорректный ответ смотрителя: %s",
            message.command_id, message.name, type(exc).__name__,
        )
        raise HTTPException(status_code=502, detail="Некорректный ответ смотрителя.") from exc
    # failed — корректный RPC-ответ с ошибкой команды, поэтому HTTP-статус остаётся 200.
    if response.status == "failed":
        logger.warning(
            "Команда command_id=%s name=%s: failed: %s",
            message.command_id, message.name, response.error,
        )
    else:
        logger.info("Команда command_id=%s name=%s: done", message.command_id, message.name)
    return response


def main() -> None:
    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    uvicorn.run(
        app, host=settings.api_host, port=settings.api_port, log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
