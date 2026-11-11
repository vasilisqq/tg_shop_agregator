import logging

from faststream import AckPolicy
from faststream.exceptions import RejectMessage
from faststream.rabbit import RabbitResponse
from telethon import errors

from tg_market.db.database import db
from tg_market.messaging import (
    COMMAND_QUEUE,
    create_broker,
    declare_command_queues,
)
from tg_market.schemas import CommandMessage, CommandResult
from tg_market.services import ChannelService, PostService
from tg_market.storage import S3Storage
from tg_market.telegram.observer import Observer
from tg_market.telegram.references import resolve_channel

logger = logging.getLogger(__name__)

# класс для работы с командами rabbitMQ
class CommandWorker:
    """FastStream получает команды и возвращает результат выполнения через RabbitMQ."""

    def __init__(self, client, *, photo_storage: S3Storage | None = None):
        self.client = client
        # класс для управления телеграм функциями
        self.observer = Observer(
            self.client, channel_service=ChannelService(db), post_service=PostService(db),
            photo_storage=photo_storage,
        )
        self.broker = create_broker()
        self.broker.subscriber(
            COMMAND_QUEUE, ack_policy=AckPolicy.REJECT_ON_ERROR,
        )(self.process)

    # старт воркера
    async def run(self) -> None:
        try:
            # подключаюсь к брокеру
            await self.broker.connect()
            # создание очередей
            await declare_command_queues(self.broker)
            await self.broker.start()
            logger.info("Смотритель ожидает команды RabbitMQ: %s", COMMAND_QUEUE.name)
            await self.observer.run()
        finally:
            await self.broker.stop()

    async def process(self, message: CommandMessage) -> RabbitResponse:
        """Вернуть итог команды или передать повторную доставку RabbitMQ."""
        logger.info("Команда command_id=%s name=%s: получена", message.command_id, message.name)
        try:
            result = await self.handle_command(message)
        except ValueError as exc:
            # Ожидаемая ошибка завершает доставку с failed-ответом без автоматического повтора.
            logger.warning(
                "Команда command_id=%s name=%s: failed, %s: %s",
                message.command_id, message.name, type(exc.__cause__ or exc).__name__, exc,
            )
            response = CommandResult(
                command_id=message.command_id, status="failed", error=str(exc),
            )
        except Exception as exc:
            logger.exception(
                "Команда command_id=%s name=%s: сбой; RabbitMQ повторит доставку",
                message.command_id, message.name,
            )
            # basic.reject учитывается в delivery-limit, basic.nack в RabbitMQ 4.3+ — нет.
            raise RejectMessage(requeue=True) from exc
        else:
            logger.info(
                "Команда command_id=%s name=%s: done%s",
                message.command_id, message.name,
                "; заявка на вступление отправлена" if result.get("request_sent") else "",
            )
            response = CommandResult(
                command_id=message.command_id, status="done", result=result,
            )
        # После таймаута отправитель может уже не ждать ответ: это не повод повторять команду.
        return RabbitResponse(response, mandatory=False)

    async def handle_command(self, command: CommandMessage) -> dict:
        if command.name == "ping":
            return {"pong": True, "telegram_connected": self.client.is_connected()}
        if command.name == "join_channel":
            return await self.join_channel(command.payload.get("channel"))
        raise ValueError(f"Команда {command.name!r} пока не поддерживается")

    async def join_channel(self, channel: str) -> dict:
        """Вступить в канал и завершить первичное сохранение всей доступной истории."""
        try:
            entity = await resolve_channel(self.client, channel, join=True)
        except errors.InviteRequestSentError:
            # Для чтения истории нужно одобрение заявки; сейчас возвращаем факт её отправки.
            return {"joined": False, "request_sent": True, "channel": channel.strip()}
        except (errors.FloodWaitError, errors.FloodPremiumWaitError) as exc:
            raise ValueError(
                f"Telegram ограничил запросы. Повтори через {exc.seconds} с."
            ) from exc
        except (errors.UsernameInvalidError, errors.UsernameNotOccupiedError) as exc:
            raise ValueError("Канал не найден. Проверь @username или ссылку.") from exc
        except (
            errors.InviteHashEmptyError,
            errors.InviteHashExpiredError,
            errors.InviteHashInvalidError,
        ) as exc:
            raise ValueError("Пригласительная ссылка недействительна или истекла.") from exc
        except (
            errors.ChannelPrivateError, errors.ChannelInvalidError, errors.UserBannedInChannelError,
        ) as exc:
            raise ValueError(
                "Канал недоступен или аккаунту смотрителя запрещено вступление."
            ) from exc
        except (errors.ChannelsTooMuchError, errors.UserChannelsTooMuchError) as exc:
            raise ValueError("Аккаунт смотрителя достиг лимита подписок на каналы.") from exc
        except errors.UsersTooMuchError as exc:
            raise ValueError("В канале достигнут лимит участников.") from exc
        except errors.PeerFloodError as exc:
            raise ValueError(
                "Telegram временно ограничил вступление в каналы. Попробуй позже."
            ) from exc
        except (errors.UnauthorizedError, errors.AuthKeyError) as exc:
            raise ValueError(
                "Сессия смотрителя недействительна. Нужна повторная авторизация."
            ) from exc
        except (errors.BadRequestError, errors.ForbiddenError, errors.NotFoundError) as exc:
            raise ValueError(f"Telegram отклонил вступление: {type(exc).__name__}.") from exc
        synchronization = await self.observer.synchronize_initial_history(entity)
        if synchronization is None:
            return {"joined": True, "already_joined": True, "channel": channel.strip()}
        # process() отправит итог через RabbitMQ после фиксации истории и её границы.
        return {
            "joined": True, "channel": channel.strip(),
            "synchronization": synchronization.model_dump(mode="json"),
        }
