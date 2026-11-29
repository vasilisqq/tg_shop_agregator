import asyncio
import hashlib
import json
from time import perf_counter

from faststream.rabbit import Channel, RabbitBroker

from worker.observability import (
    EventLogger,
    current_request_id,
    elapsed_ms,
    log_context,
)
from worker.schemas.queue_schemas import QueueRequest
from worker.settings import bot_settings

log = EventLogger("bot.broker")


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
        digest = self._get_hash(command)
        # Если команда уже выполняется — отклоняем повтор.
        if digest in self.processing:
            return False

        self.processing.add(digest)
        return True

    def unregister(self, command: QueueRequest) -> None:
        self.processing.discard(self._get_hash(command))


registry = CommandRegistry()


broker = RabbitBroker(
    bot_settings().rabbitmq_url,
    default_channel=Channel(prefetch_count=1, on_return_raises=True),
    timeout=30,
    logger=None,
)


async def send_command(command: QueueRequest) -> str | None:
    id_ = current_request_id()
    started = perf_counter()
    with log_context(request_id=id_, command=command.command):
        if not registry.register(command):
            log.info("rabbit.rpc", outcome="skipped", reason="duplicate_in_flight")
            return None
        try:
            log.info("rabbit.rpc", outcome="sending", start_id=command.from_message_id)
            response = await broker.request(
                command, queue="queue", timeout=10, correlation_id=id_
            )
            answer = await response.decode()
            if not isinstance(answer, str):
                log.warning(
                    "rabbit.rpc",
                    outcome="failed",
                    reason="invalid_response",
                    elapsed_ms=elapsed_ms(started),
                )
                return "Воркер вернул некорректный ответ"
            log.info("rabbit.rpc", outcome="replied", elapsed_ms=elapsed_ms(started))
            return answer
        except TimeoutError:
            log.warning("rabbit.rpc", outcome="timeout", elapsed_ms=elapsed_ms(started))
            return "Воркер не отвечает"
        except asyncio.CancelledError:
            log.info("rabbit.rpc", outcome="cancelled", elapsed_ms=elapsed_ms(started))
            raise
        except Exception as error:  # noqa: BLE001 - broker failures can include connection credentials
            log.error(
                "rabbit.rpc",
                outcome="failed",
                error_type=type(error).__name__,
                elapsed_ms=elapsed_ms(started),
            )
            return "Не удалось связаться с воркером"
        finally:
            # The guard is local to concurrent attempts, not a permanent command cache.
            registry.unregister(command)
