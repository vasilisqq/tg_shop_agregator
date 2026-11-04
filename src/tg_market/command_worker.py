import logging

from faststream import AckPolicy
from faststream.exceptions import RejectMessage
from faststream.rabbit import RabbitResponse
from telethon import errors, utils

from tg_market.db.database import db
from tg_market.messaging import (
    COMMAND_QUEUE,
    CommandMessage,
    CommandResult,
    create_broker,
    declare_command_queues,
)
from tg_market.services import ChannelService
from tg_market.telegram.references import resolve_channel

logger = logging.getLogger(__name__)


class CommandWorker:
    """FastStream получает команды и возвращает результат выполнения через RabbitMQ."""

    def __init__(self, client):
        self.client = client
        self.channel_service = ChannelService(db)
        self.message_service = MessageService(db)
        self.observer = Observer(self.client, [], 
            channel_service=self.channel_service, 
            message_service=self.message_service
        )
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
        logger.info("Команда command_id=%s name=%s: получена", message.command_id, message.name)
        try:
            result = await self.handle_command(message)
        except ValueError as exc:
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
            return await self.ping()
        if command.name == "join_channel":
            channel = command.payload.get("channel")
            return await self.join_channel(channel)
        raise ValueError(f"Команда {command.name!r} пока не поддерживается")

    async def ping(self) -> dict:
        return {"pong": True, "telegram_connected": self.client.is_connected()}

    async def join_channel(self, channel: str) -> dict:
        try:
            # получаем канал, в который вступили
            entity = await resolve_channel(self.client, channel, join=True)
        except errors.InviteRequestSentError:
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
        # получаем реальный id канала
        channel_id = utils.get_peer_id(entity)
        # добавляем канал в базу данных
        await self.channel_service.register(channel_id, entity.title, entity.username)
        logger.info("Канал сохранён в БД: channel_id=%s, username=%s", channel_id, entity.username)
        await observer.synchronize_history(entity)
        # возвращаем в rabbit уведомление об успешном вступлении в канал
        return {"joined": True, "channel": channel.strip()}
