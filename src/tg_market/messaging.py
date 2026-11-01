import asyncio
from typing import Literal
from uuid import UUID

from faststream.rabbit import RabbitBroker, RabbitQueue
from faststream.rabbit.schemas import Channel, QueueType
from pydantic import BaseModel, ConfigDict, Field

from tg_market.config import settings


class CommandMessage(BaseModel):
    """Общий формат команды для отправителя и смотрителя."""

    model_config = ConfigDict(extra="forbid")

    command_id: UUID
    name: str = Field(min_length=1, max_length=64)
    payload: dict = Field(default_factory=dict)


class CommandResult(BaseModel):
    """Ответ смотрителя на текущий запрос."""

    command_id: UUID
    status: Literal["done", "failed"]
    result: dict | None = None
    error: str | None = None


FAILED_COMMAND_QUEUE = RabbitQueue(
    "tg_market.observer.commands.failed", queue_type=QueueType.QUORUM, durable=True,
    arguments={"x-delivery-limit": -1},
)
COMMAND_QUEUE = RabbitQueue(
    "tg_market.observer.commands",
    queue_type=QueueType.QUORUM,
    durable=True,
    arguments={
        "x-delivery-limit": 5,
        # Задержку и счётчик повторов ведёт RabbitMQ 4.3+.
        "x-delayed-retry-type": "failed",
        "x-delayed-retry-min": 5_000,
        "x-delayed-retry-max": 30_000,
        "x-dead-letter-exchange": "",
        "x-dead-letter-routing-key": FAILED_COMMAND_QUEUE.name,
        "x-dead-letter-strategy": "at-least-once",
        "x-overflow": "reject-publish",
    },
)


def create_broker() -> RabbitBroker:
    # prefetch_count=1 — смотрителю выдаётся максимум одна
    # неподтверждённая команда одновременно.
    # Пока она обрабатывается, следующая ждёт в очереди.
    # Так наш обработчик выполняет команды последовательно.
    # on_return_raises=True — если RabbitMQ вернул отправленное сообщение,
    # потому что его не удалось направить ни в одну очередь,
    # библиотека выбросит исключение. Это работает вместе с mandatory=True при публикации.
    return RabbitBroker(
        settings.rabbitmq_url.get_secret_value(),
        default_channel=Channel(prefetch_count=1, on_return_raises=True),
        timeout=10,
    )


async def declare_command_queues(broker: RabbitBroker) -> None:
    await broker.declare_queue(FAILED_COMMAND_QUEUE)
    await broker.declare_queue(COMMAND_QUEUE)


async def request_command(broker: RabbitBroker, command: CommandMessage) -> CommandResult:
    async with asyncio.timeout(settings.command_timeout):
        await declare_command_queues(broker)
        reply = await broker.request(
            command,
            queue=COMMAND_QUEUE,
            persist=True,
            mandatory=True,
            message_id=str(command.command_id),
            timeout=settings.command_timeout,
        )
        result = CommandResult.model_validate(await reply.decode())
        if result.command_id != command.command_id:
            raise ValueError("Смотритель вернул результат другой команды")
        return result
