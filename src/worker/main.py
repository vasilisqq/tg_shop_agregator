from worker.observability import run_cli


async def main() -> None:
    from worker.broker import Broker
    from worker.session import open_client

    async with open_client() as client:
        broker = Broker(client)
        await broker.start()
        try:
            await client.disconnected
        finally:
            await broker.stop()


if __name__ == "__main__":
    run_cli("worker", main)
