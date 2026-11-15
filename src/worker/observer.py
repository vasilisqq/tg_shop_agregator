from telethon import TelegramClient
from telethon.tl.types import Channel, MessageService, Message
from typing import List



async def synchronize_channel(client: TelegramClient, channel: Channel):
    messages = []
    grouped_id = None
    async for message  in client.iter_messages(channel, reverse=True, offset_id=1):
        if isinstance(message, MessageService):
            continue
        if not grouped_id and message.grouped_id:
            grouped_id = message.grouped_id
        messages.append(message)
    await make_post(messages)
        # elif grouped_id and message.grouped_id == grouped_id:
            # messages.append(message)
        
        
async def make_post(messages: List[Message]):
    text = "".join([message.text for message in messages])
    text

        
    