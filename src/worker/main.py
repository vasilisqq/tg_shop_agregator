import asyncio
from asyncio.exceptions import CancelledError

from worker.broker import Broker
from worker.session import open_client


async def main():
    async with open_client() as client:
        broker = Broker(client)
        await broker.start()
        try:
            await asyncio.Event().wait()
        except CancelledError:
            print("\nОстанавливаем брокер...")
            await broker.stop()
            


if __name__ == "__main__":
    asyncio.run(main())
