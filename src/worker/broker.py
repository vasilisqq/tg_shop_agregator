from faststream.rabbit import Channel, RabbitBroker
from telethon import TelegramClient

from worker.config import settings
from worker.db import get_db
from worker.exceptions import *
from worker.schemas.queue_schemas import QueueRequest
from worker.services.channel_service import ChannelService
from worker.services.telegram_client_service import TelegramClientService
import traceback

class Broker:
    def __init__(self, client: TelegramClient):
        self.client = client
        self.telegram_client = TelegramClientService(client)
        self.broker = RabbitBroker(
            settings.rabbitmq_url,
            default_channel=Channel(prefetch_count=1, on_return_raises=True),
            timeout=10,
        )

        self.broker.subscriber("queue")(self._handle_command)

    async def start(self):
        await self.broker.start()

    async def _handle_command(self, data: QueueRequest):

        async with get_db() as session:
            channel_service = ChannelService(session, self.telegram_client)

            if data.command == "ping":
                await self.telegram_client.check_connection()

            elif data.command == "join":

                try:
                    return await channel_service.join_channel(data.entity)

                except (
                    ChannelNotFoundError,
                    NotAChannelError,
                    AlreadySubscribedError,
                    TelegramOperationError,
                ) as e:
                    return str(e)

                except Exception as exc:
                    print(traceback.print_exc())
                    return "Неизвестная ошибка"

            elif data.command == "leave":

                try:
                    return await channel_service.leave_channel(data.entity)

                except (
                    ChannelNotFoundError,
                    NotAChannelError,
                    AlreadySubscribedError,
                    TelegramOperationError,
                ) as e:
                    return str(e)

            return "Неизвестная команда"

    async def stop(self):
        await self.broker.stop()
