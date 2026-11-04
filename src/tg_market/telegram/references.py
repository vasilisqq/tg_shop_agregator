import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from telethon import errors, functions, types, utils


@dataclass(frozen=True)
class ChannelReference:
    kind: Literal["username", "id", "invite"]
    value: str | int


def parse_channel_reference(value: str) -> ChannelReference:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Укажи канал строкой: @username, Telegram-ссылка или ID")
    value = value.strip()
    # если передан id канала
    if re.fullmatch(r"-?\d+", value):
        number = int(value)
        # если id публичный
        if number > 0:
            return ChannelReference("id", number)
        # получаем реальный id по пирам 
        real_id, peer_type = utils.resolve_id(number)
        if real_id > 0 and peer_type is types.PeerChannel:
            return ChannelReference("id", real_id)
        raise ValueError("Для канала нужен положительный MTProto ID или ID вида -100…")
    # если канал передан ссылкой
    if value.startswith(("t.me/", "telegram.me/")):
        value = "https://" + value
    if "://" in value:
        url = urlsplit(value)
        if url.scheme not in {"https", "http"} or url.netloc.lower() not in {
            "t.me", "telegram.me", "www.t.me", "www.telegram.me"
        }:
            raise ValueError("Ожидается Telegram-ссылка t.me, username или ID канала")
        # получаем все части ссылки без домена
        parts = [part for part in url.path.split("/") if part]
        if parts and parts[0] == "s":
            parts = parts[1:]
        if len(parts) >= 2 and parts[0] == "c" and parts[1].isdigit():
            if int(parts[1]) <= 0 or len(parts) > 3:
                raise ValueError("Некорректная ссылка на закрытый канал")
            if len(parts) == 3 and not parts[2].isdigit():
                raise ValueError("Некорректный ID сообщения в ссылке")
            return ChannelReference("id", int(parts[1]))
        # если ссылка - это приглашение
        if len(parts) == 1 and parts[0].startswith("+"):
            return _invite_reference(parts[0][1:])
        # если это публичная ссылка
        if len(parts) == 2 and parts[0] == "joinchat":
            return _invite_reference(parts[1])
        if not parts or len(parts) > 2 or (len(parts) == 2 and not parts[1].isdigit()):
            raise ValueError("Ожидается ссылка на канал или его публикацию")
        value = parts[0]
    username = value.removeprefix("@")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", username):
        raise ValueError("Некорректный username канала")
    if username.lower() in {"joinchat", "share", "proxy", "socks", "addstickers", "c", "s"}:
        raise ValueError("Эта Telegram-ссылка не указывает на канал")
    # У канала уканаз юзернейм
    return ChannelReference("username", username)


def _invite_reference(value: str) -> ChannelReference:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Некорректная пригласительная ссылка")
    return ChannelReference("invite", value)


async def resolve_channel(client, value: str, *, join: bool = False, live: bool = False):
    # получаем референс канала
    ref = parse_channel_reference(value)
    if ref.kind == "invite":
        # Проверяем приглашение и получаем сведения о нём
        invitation = await client(functions.messages.CheckChatInviteRequest(str(ref.value)))
        # Если Telegram сообщает, что аккаунт уже состоит в канале
        if isinstance(invitation, types.ChatInviteAlready):
            # Берём объект канала из ответа Telegram
            entity = invitation.chat
        # Если аккаунт ещё не участник, но функции разрешено вступать
        elif join:
            # Для приглашения-предпросмотра берём сам канал из поля chat
            # Для остальных типов ответа проверяем сам объект приглашения
            target = invitation.chat if isinstance(invitation, types.ChatInvitePeek) else invitation
            # Проверяем, что приглашение ведёт в вещательный канал
            if not getattr(target, "broadcast", False):
                raise ValueError("Приглашение должно вести в вещательный канал")
            try:
                # Пытаемся вступить в канал по пригласительной ссылке
                result = await client(functions.messages.ImportChatInviteRequest(str(ref.value)))
            # Если аккаунт успел вступить в канал параллельно.
            except errors.UserAlreadyParticipantError as exc:
                # Повторно проверяем приглашение, чтобы получить сведения о канале
                invitation = await client(functions.messages.CheckChatInviteRequest(str(ref.value)))
                # Проверяем, что Telegram теперь вернул подтверждение членства
                if not isinstance(invitation, types.ChatInviteAlready):
                    raise RuntimeError(
                        "Telegram не вернул канал после подтверждения членства"
                    ) from exc
                # Берём объект канала из повторного ответа
                entity = invitation.chat
            # Если вступление прошло без ошибки
            else:
                # Ищем в результате вступления объект типа Channel.
                # Если такого объекта нет, результатом будет None.
                entity = next(
                    (chat for chat in result.chats if isinstance(chat, types.Channel)), None,
                )
        else:
            raise ValueError("Аккаунт ещё не в канале: вступи в Telegram или отправь /join боту")
    # вступление по id
    elif ref.kind == "id":
        # получаем реальный id
        peer = types.PeerChannel(int(ref.value))
        try:
            # Сначала пытаемся найти канал через клиент Telethon
            entity = await client.get_entity(peer)
        except ValueError:
                raise ValueError(
                    "Канал с этим ID не найден в сессии. "
                    "Используй @username или пригласительную ссылку."
                ) from None
    # если username или публичная ссылка
    else:
        # Пытаемся найти объект Telegram по переданному значению
        try:
            entity = await client.get_entity(str(ref.value))
        except ValueError:
            raise ValueError("Канал не найден. Проверь @username или ссылку.") from None

    if not isinstance(entity, types.Channel) or not entity.broadcast:
        raise ValueError("Указан не вещательный канал (возможно, пользователь или группа)")
    # Если нужно проверить членство или вступить в канал
    if live or join:
        try:
            # Првоерка участия в этом канале
            await client(functions.channels.GetParticipantRequest(entity, types.InputPeerSelf()))
        except errors.UserNotParticipantError:
            # ветвление, если нужно выполнять действия другие с каналом
            # if not join:
            #     raise ValueError(
            #         "Для live-событий аккаунт должен быть подписан на канал. "
            #         "Вступи в Telegram или отправь /join боту."
            #     ) from None
            try:
                # вступаем в канал
                await client(functions.channels.JoinChannelRequest(entity))
            except errors.UserAlreadyParticipantError:
                # Сохраняем найденную сущность и при изменении членства между запросами.
                pass
    return entity
