from worker.monitoring import status_path, watch_worker
from worker.observability import run_cli
from worker.usage_providers import watch_usage_providers


async def main() -> None:
    async with watch_worker(status_path()) as monitor, watch_usage_providers(monitor):
        from worker.broker import Broker
        from worker.session import open_client

        async with open_client() as client:
            broker = Broker(client)
            await broker.start()

            async def check_connections() -> tuple[bool, bool]:
                return bool(client.is_connected()), await broker.is_connected()

            if monitor is not None:
                monitor.check_connections = check_connections
            try:
                await client.disconnected
            finally:
                if monitor is not None:
                    monitor.stopping = True
                await broker.stop()


if __name__ == "__main__":
    run_cli("worker", main)
