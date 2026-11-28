import asyncio
from asyncio.exceptions import CancelledError
from telethon import TelegramClient
from worker.broker import Broker
from worker.session import open_client
from worker.config import settings
from worker.observer import Observer
from worker.services.telegram_client_service import TelegramClientService
import json

import os


async def main():
    async with open_client() as client:
        service = TelegramClientService(client)
        observer = Observer(service)
        channel = await client.get_entity(settings.TEST_CHANNEL_USERNAME)
        await observer.synchronize_channel(channel)


if __name__ == "__main__":
    asyncio.run(main())
