from pathlib import Path

from alembic import command
from alembic.config import Config

from tg_market.config import Settings


def migrate(settings: Settings) -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    config.attributes["settings"] = settings
    command.upgrade(config, "head")
