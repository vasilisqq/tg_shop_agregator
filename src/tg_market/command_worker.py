import logging

from faststream import AckPolicy
from faststream.exceptions import RejectMessage
from faststream.rabbit import RabbitResponse

from tg_market.messaging import (
    COMMAND_QUEUE,
    CommandMessage,
    CommandResult,
    create_broker,
    declare_command_queues,
)

logger = logging.getLogger(__name__)


class CommandWorker:
    """FastStream получает команды и возвращает результат выполнения через RabbitMQ."""

    def __init__(self, client):
        self.client = client
        self.broker = create_broker()
        self.broker.subscriber(
            COMMAND_QUEUE, ack_policy=AckPolicy.REJECT_ON_ERROR,
        )(self.process)

    async def run(self) -> None:
        try:
            # настройка rabbitMQ
            await self.broker.connect()
            await declare_command_queues(self.broker)
            await self.broker.start()
            logger.info("Смотритель ожидает команды RabbitMQ: %s", COMMAND_QUEUE.name)
            await self.client.disconnected
            raise RuntimeError("Telegram-сессия отключилась")
        finally:
            await self.broker.stop()

    async def process(self, message: CommandMessage) -> RabbitResponse:
        try:
            result = await self.handle_command(message)
        except ValueError as exc:
            logger.warning("Команда %s: %s", message.command_id, exc)
            response = CommandResult(
                command_id=message.command_id, status="failed", error=str(exc),
            )
        except Exception as exc:
            logger.warning(
                "Команда %s: %s; RabbitMQ повторит доставку",
                message.command_id, type(exc).__name__,
            )
            # basic.reject учитывается в delivery-limit, basic.nack в RabbitMQ 4.3+ — нет.
            raise RejectMessage(requeue=True) from exc
        else:
            logger.info("Команда %s (%s): done", message.command_id, message.name)
            response = CommandResult(
                command_id=message.command_id, status="done", result=result,
            )
        # После таймаута отправитель может уже не ждать ответ: это не повод повторять команду.
        return RabbitResponse(response, mandatory=False)

    async def handle_command(self, command: CommandMessage) -> dict:
        if command.name == "ping":
            return await self.ping()
        raise ValueError(f"Команда {command.name!r} пока не поддерживается")

    async def ping(self) -> dict:
        return {"pong": True, "telegram_connected": self.client.is_connected()}
