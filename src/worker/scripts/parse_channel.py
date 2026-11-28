import asyncio
from asyncio.exceptions import CancelledError
from telethon import TelegramClient
from worker.broker import Broker
from worker.session import open_client
from worker.config import settings
import json

import os


async def main():
    file_name = "data.json"
    if os.path.exists(file_name):
        with open("data.json", "r", encoding="utf-8") as f:
            messages = json.load(f)
    else:
        messages = {
            "cloth_description": [],
            "sold": [],
            "sale": [],
            "price": [],
            "other": [],
            "multiple_clothes": [],
        }
    async with open_client() as client:
        client: TelegramClient
        channel = await client.get_entity(settings.TEST_CHANNEL_USERNAME)
        async for message in client.iter_messages(channel, limit=50):
            if message.text:
                print(message.text)
                type_ = input()
                messages[type_].append(message.text)
    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(messages, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    asyncio.run(main())
