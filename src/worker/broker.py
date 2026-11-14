from faststream.rabbit import RabbitBroker, Channel
from worker.config import settings


class Broker:
    def __init__(self, client):
        self.client = client
        self.broker = RabbitBroker(
            settings.rabbitmq_url,
            default_channel=Channel(prefetch_count=1, on_return_raises=True),
            timeout=10,
        )

        self.broker.subscriber("queue")(self._handle_command)

    async def _handle_command(self, data:str):
        if data == "ping":
            return await self._check_connection()
    

    async def _check_connection(self):
        await self.client.get_me()
        return True

    async def start(self):
        await self.broker.start()
        await self.broker.connect()

