
import asyncio 

from worker.session import open_client



async def main():
    async with open_client() as tg_client:
        print(await tg_client.get_me())

if __name__ == "__main__":
    asyncio.run(main())

