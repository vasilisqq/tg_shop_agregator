import asyncio
import logging
from bot.src.bot.bot import start_bot
from broker import broker


async def main():
    logging.basicConfig(level=logging.INFO)
    await broker.connect()
    await start_bot()


if __name__ == "__main__":
    asyncio.run(main())