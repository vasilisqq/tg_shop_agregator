import asyncio

from faststream.rabbit import RabbitBroker, RabbitQueue
from faststream.rabbit.schemas import Channel, QueueType

from tg_market.config import settings
from tg_market.schemas import CommandMessage, CommandResult

# После исчерпания повторов команда остаётся здесь для разбора причины сбоя.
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
    # prefetch_count=1 выдаёт обработчику следующую команду после подтверждения текущей.
    # on_return_raises вместе с mandatory=True сообщает об отсутствии очереди-получателя.
    return RabbitBroker(
        settings.rabbitmq_url.get_secret_value(),
        default_channel=Channel(prefetch_count=1, on_return_raises=True),
        timeout=10,
    )


async def declare_command_queues(broker: RabbitBroker) -> None:
    # Сначала создаём очередь для команд с исчерпанными повторами, затем основную.
    await broker.declare_queue(FAILED_COMMAND_QUEUE)
    await broker.declare_queue(COMMAND_QUEUE)


async def request_command(broker: RabbitBroker, command: CommandMessage) -> CommandResult:
    """Отправить команду и дождаться результата с тем же UUID.

    Таймаут прекращает ожидание RPC; принятая команда может продолжать выполняться.
    """
    # В лимите /join учитываем время чтения всей истории канала.
    timeout = (
        settings.history_sync_timeout
        if command.name == "join_channel" else settings.command_timeout
    )
    # Общий срок охватывает объявление очередей, RPC и разбор ответа.
    async with asyncio.timeout(timeout):
        await declare_command_queues(broker)
        reply = await broker.request(
            command,
            queue=COMMAND_QUEUE,
            persist=True,
            mandatory=True,
            message_id=str(command.command_id),
            timeout=timeout,
        )
        result = CommandResult.model_validate(await reply.decode())
        if result.command_id != command.command_id:
            raise ValueError("Смотритель вернул результат другой команды")
        return result
