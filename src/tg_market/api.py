import logging
from contextlib import asynccontextmanager

import uvicorn
from aio_pika.exceptions import AMQPException
from fastapi import FastAPI, HTTPException, Request

from tg_market.config import settings
from tg_market.messaging import (
    CommandMessage,
    CommandResult,
    create_broker,
    declare_command_queues,
    request_command,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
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
    try:
        return await request_command(request.app.state.broker, message)
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="Ответ смотрителя не получен вовремя.") from exc
    except (AMQPException, OSError) as exc:
        logger.warning("Ошибка RabbitMQ: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503, detail="Не удалось связаться со смотрителем через RabbitMQ.",
        ) from exc
    except ValueError as exc:
        logger.warning("Некорректный ответ смотрителя: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Некорректный ответ смотрителя.") from exc


def main() -> None:
    uvicorn.run(
        app, host=settings.api_host, port=settings.api_port, log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
