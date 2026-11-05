import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from telethon import errors, functions, types, utils


@dataclass(frozen=True)
class ChannelReference:
    kind: Literal["username", "id", "invite"]
    value: str | int


def message_url(channel_id: int, message_id: int, username: str | None = None) -> str:
    """Ссылка из текущих метаданных канала; в /c/ нужен ID без префикса -100."""
    path = username or f"c/{utils.resolve_id(channel_id)[0]}"
    return f"https://t.me/{path}/{message_id}"


def parse_channel_reference(value: str) -> ChannelReference:
    """Разобрать username, ID или ссылку без обращения к Telegram."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Укажи канал строкой: @username, Telegram-ссылка или ID")
    value = value.strip()
    # Числовой ID может быть обычным MTProto ID или peer ID вида -100….
    if re.fullmatch(r"-?\d+", value):
        number = int(value)
        if number > 0:
            return ChannelReference("id", number)
        # resolve_id возвращает исходный ID и тип peer.
        real_id, peer_type = utils.resolve_id(number)
        if real_id > 0 and peer_type is types.PeerChannel:
            return ChannelReference("id", real_id)
        raise ValueError("Для канала нужен положительный MTProto ID или ID вида -100…")
    if value.startswith(("t.me/", "telegram.me/")):
        value = "https://" + value
    if "://" in value:
        url = urlsplit(value)
        if url.scheme not in {"https", "http"} or url.netloc.lower() not in {
            "t.me", "telegram.me", "www.t.me", "www.telegram.me"
        }:
            raise ValueError("Ожидается Telegram-ссылка t.me, username или ID канала")
        parts = [part for part in url.path.split("/") if part]
        if parts and parts[0] == "s":
            parts = parts[1:]
        if len(parts) >= 2 and parts[0] == "c" and parts[1].isdigit():
            if int(parts[1]) <= 0 or len(parts) > 3:
                raise ValueError("Некорректная ссылка на закрытый канал")
            if len(parts) == 3 and not parts[2].isdigit():
                raise ValueError("Некорректный ID сообщения в ссылке")
            return ChannelReference("id", int(parts[1]))
        if len(parts) == 1 and parts[0].startswith("+"):
            return _invite_reference(parts[0][1:])
        # Старый формат пригласительной ссылки.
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
    return ChannelReference("username", username)


def _invite_reference(value: str) -> ChannelReference:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Некорректная пригласительная ссылка")
    return ChannelReference("invite", value)


async def resolve_channel(client, value: str, *, join: bool = False):
    """Найти вещательный канал и при необходимости подтвердить вступление в него."""
    ref = parse_channel_reference(value)
    if ref.kind == "invite":
        invitation = await client(functions.messages.CheckChatInviteRequest(ref.value))
        if isinstance(invitation, types.ChatInviteAlready):
            entity = invitation.chat
        elif join:
            target = invitation.chat if isinstance(invitation, types.ChatInvitePeek) else invitation
            if not getattr(target, "broadcast", False):
                raise ValueError("Приглашение должно вести в вещательный канал")
            try:
                result = await client(functions.messages.ImportChatInviteRequest(ref.value))
            except errors.UserAlreadyParticipantError as exc:
                # Аккаунт мог вступить параллельно; перечитываем сущность канала.
                invitation = await client(functions.messages.CheckChatInviteRequest(ref.value))
                if not isinstance(invitation, types.ChatInviteAlready):
                    raise RuntimeError(
                        "Telegram не вернул канал после подтверждения членства"
                    ) from exc
                entity = invitation.chat
            else:
                entity = next(
                    (chat for chat in result.chats if isinstance(chat, types.Channel)), None,
                )
        else:
            raise ValueError("Аккаунт ещё не в канале: вступи в Telegram или отправь /join боту")
    # Числовой ID разрешается через сущности, известные текущей сессии.
    elif ref.kind == "id":
        peer = types.PeerChannel(ref.value)
        try:
            entity = await client.get_entity(peer)
        except ValueError:
            raise ValueError(
                "Канал с этим ID не найден в сессии. "
                "Используй @username или пригласительную ссылку."
            ) from None
    else:
        try:
            entity = await client.get_entity(ref.value)
        except ValueError:
            raise ValueError("Канал не найден. Проверь @username или ссылку.") from None

    if not isinstance(entity, types.Channel) or not entity.broadcast:
        raise ValueError("Указан не вещательный канал (возможно, пользователь или группа)")
    if join:
        # Проверка членства позволяет повторно обработать /join для уже подключённого канала.
        try:
            await client(functions.channels.GetParticipantRequest(entity, types.InputPeerSelf()))
        except errors.UserNotParticipantError:
            try:
                await client(functions.channels.JoinChannelRequest(entity))
            except errors.UserAlreadyParticipantError:
                # Сохраняем найденную сущность и при изменении членства между запросами.
                pass
    return entity
