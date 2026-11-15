import asyncio

from worker.broker import Broker
from worker.session import open_client


async def main():
    async with open_client() as client:
        print(await client.get_me())
        broker = Broker(client)
        await broker.start()
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
