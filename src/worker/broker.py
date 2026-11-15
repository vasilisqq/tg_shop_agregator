from faststream.rabbit import RabbitBroker, Channel
from worker.config import settings
from worker.schemas.queue_schemas import QueueRequest
from worker.services.telegram_client_service import TelegramClientService
from worker.services.channel_service import ChannelService
from telethon import TelegramClient

class Broker:
    def __init__(self, client: TelegramClient):
        self.client = client
        self.client_service = TelegramClientService(client)
        self.channel_service = ChannelService(client)
        self.broker = RabbitBroker(
            settings.rabbitmq_url,
            default_channel=Channel(prefetch_count=1, on_return_raises=True),
            timeout=10,
        )

        self.broker.subscriber("queue")(self._handle_command)

    async def start(self):
        await self.broker.start()


    async def _handle_command(self, data:QueueRequest):
        if data.command == "ping":
            return await self.client_service.check_connection()
        elif data.command == "join":
            return await self.channel_service.join_channel(data.entity)
        return "Неизвестная команда"
    

