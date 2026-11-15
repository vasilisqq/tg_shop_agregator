from telethon import TelegramClient, errors
from telethon.tl.functions.channels import JoinChannelRequest, GetParticipantRequest
from telethon.tl.types import InputPeerSelf


class TelegramClientService:
    def __init__(self, client: TelegramClient):
        self.client = client


    async def check_connection(self):
        if self.client is None:
            return "Сессия не авторизована"
        try:
            me = await self.client.get_me()
            if me is not None:
                return f"Сессия: id -  {me.id} username - {(me.username or "")}"
            return "Сессия не авторизована"
        except:
            return "Ошибка доступа к сессии telegram (сам сервис в порядке)"
        

    async def join_channel(self, channel_username:str):
        try:
            channel = await self.client.get_entity(channel_username)
            await self.client(
                GetParticipantRequest(
                    channel=channel,
                    participant=InputPeerSelf()))
            return "воркер уже подписан на этот канал"
        except ValueError:
            return "такого канала не существует"
        except errors.UserNotParticipantError:
            await self.client(JoinChannelRequest(channel))
            return "воркер успешно подписался"