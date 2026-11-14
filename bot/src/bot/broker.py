from faststream import FastStream
from faststream.rabbit import RabbitBroker, Channel
from worker.config import settings


broker = RabbitBroker(
    settings.rabbitmq_url,
    default_channel=Channel(prefetch_count=1, on_return_raises=True),
    timeout=10,
)

async def send_command(command:str) -> str:
  async with broker:
    try:
        answer = await broker.request(
            command, queue='queue', timeout=10
        )
        if answer.body:
            return "Воркер подключен"
        else:
           return "Воркер не залогинен или не работает"
    except TimeoutError:
       return "Воркер не отвечает"


# @broker.subscriber("send_to_bot")
# async def _handle_command(data:str):
#     if data == "pong":
#         print("pong")