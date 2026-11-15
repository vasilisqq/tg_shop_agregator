import hashlib
import json

from faststream.rabbit import Channel, RabbitBroker

from worker.config import settings
from worker.schemas.queue_schemas import QueueRequest


class CommandRegistry:
    def __init__(self):
        # Команды, которые уже отправлены в RabbitMQ
        # и ещё не завершили обработку.
        self.processing: set[str] = set()

    def _get_hash(self, command: QueueRequest) -> str:
        data = command.model_dump(mode="json")
        payload = json.dumps(
            data,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def register(self, command: QueueRequest) -> bool:
        hash = self._get_hash(command)
        # Если команда уже выполняется — отклоняем повтор.
        if hash in self.processing:
            return False

        self.processing.add(hash)
        return True

    def unregister(self, command: str) -> None:
        hash = self._get_hash(command)
        self.processing.discard(hash)


registry = CommandRegistry()


broker = RabbitBroker(
    settings.rabbitmq_url,
    default_channel=Channel(prefetch_count=1, on_return_raises=True),
    timeout=30,
)


async def send_command(command: QueueRequest) -> str:

    # Проверяем, выполняется ли уже такая команда.
    if not registry.register(command):
        return None
    try:
        response = await broker.request(
            command,
            queue="queue",
            timeout=10,
        )
        return response.body
    except TimeoutError:
        return "Воркер не отвечает"
    finally:
        # Освобождаем команду после получения ответа
        # или ошибки запроса.
        registry.unregister(command)
