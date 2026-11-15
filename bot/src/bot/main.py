import asyncio
import logging

from broker import broker

from bot import start_bot


async def main():
    logging.basicConfig(level=logging.INFO)
    await broker.connect()
    await start_bot()


if __name__ == "__main__":
    asyncio.run(main())
