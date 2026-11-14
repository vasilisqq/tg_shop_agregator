from faststream.rabbit import RabbitBroker
from worker.config import settings


broker = RabbitBroker(
    settings.rabbitmq_url.get_secret_value(),
    default_channel=Channel(prefetch_count=1, on_return_raises=True),
    timeout=10,
)