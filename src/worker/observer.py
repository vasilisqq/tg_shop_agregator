import asyncio

from telethon.tl.types import Channel, MessageMediaPhoto, MessageService
from telethon.utils import get_peer_id

from worker.llm import analyze_images, analyze_text
from worker.s3 import s3_put_image
from worker.schemas.messages import MessageSnap
from worker.services.post_service import PostService
from worker.services.message_service import MessageService as Ms
from worker.services.telegram_client_service import TelegramClientService
from worker.db import get_db


class Observer:
    def __init__(self, client_service: TelegramClientService):
        self.client_service = client_service
        self.client = client_service.get_client()
        self.posts_semaphroe = asyncio.Semaphore(5)

    async def synchronize_channel(self, channel: Channel):
        converted_messages = []
        grouped_id = None
        channel_id = get_peer_id(channel)

        async for message in self.client.iter_messages(
            channel, reverse=True, offset_id=1
        ):
            if isinstance(message, MessageService):
                continue

            if not grouped_id and message.grouped_id:
                grouped_id = message.grouped_id

            image = None

            if message.media and isinstance(message.media, MessageMediaPhoto):
                image = message.media

            converted_messages.append(
                MessageSnap(
                    id=message.id,
                    image=image,
                    text=message.text,
                    channel_id=channel_id,
                    grouped_id=grouped_id,
                )
            )
        asyncio.create_task(self.make_post(converted_messages))

    async def make_post(self, messages: list[MessageSnap]):
        async with self.posts_semaphroe:
            text = "".join([message.text for message in messages])
            analyzed_text = await analyze_text(text)

            if analyzed_text.text_type == "cloth_description":
                medias = await asyncio.gather(
                    *(
                        self.client_service.download_image(msg.image)
                        for msg in messages
                        if msg.image
                    )
                )
                analyzed_images = await analyze_images(medias)
                tasks = []

                for i in range(len(analyzed_images.image_numbers)):
                    current_number_photo = analyzed_images.image_numbers[i] - 1
                    current_image = medias[current_number_photo]
                    tasks.append(
                        asyncio.create_task(
                            asyncio.to_thread(
                                s3_put_image,
                                current_image.bytes,
                                messages[0].channel_id,
                                messages[0].id,
                                current_image.image_id,
                            )
                        )
                    )
                
                await asyncio.gather(*tasks)

                async with get_db() as session:
                    from worker.services.channel_service import ChannelService
                    post_service = PostService(session)
                    message_service = Ms(session)
                    channel_service = ChannelService(session)

                    post_id = await post_service.create_post(
                        messages[0].channel_id, analyzed_images.clothes_type, analyzed_text
                    )

                    for message in messages:
                        await message_service.create_message(
                            message.id, message.channel_id, post_id
                        )
                    await channel_service.change_watermark(
                        message.channel_id,
                        message.id
                    )
            ...

