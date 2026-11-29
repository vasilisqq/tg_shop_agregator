import asyncio

from alembic.config import Config

from alembic import command
from worker.observability import run_cli


async def main() -> None:
    # The pilot CLI leaves logging under run_cli, including on a failed upgrade.
    config = Config()
    config.set_main_option("script_location", "alembic")
    await asyncio.to_thread(command.upgrade, config, "head")


if __name__ == "__main__":
    run_cli("migrate", main)
