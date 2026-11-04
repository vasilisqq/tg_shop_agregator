import asyncio
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import MetaData, Uuid, inspect, literal, select
from sqlalchemy.ext.asyncio import create_async_engine

from tg_market.db.migrate import migrate
from tg_market.db.models import Base, Channel, Event, Message


@pytest.mark.parametrize("previous", [
    "2c7d74797ead", "8a1c4e6f203b", "e42d91b8a603", "f53a20c7d914",
])
async def test_command_journal_is_removed_and_telegram_data_survives(database_settings, previous):
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).parents[1] / "src/tg_market/db/migrations"),
    )
    config.attributes["settings"] = database_settings
    await asyncio.to_thread(command.upgrade, config, previous)
    engine = create_async_engine(database_settings.database_url.get_secret_value())
    previous_schema = MetaData()
    now = datetime.now(UTC)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(previous_schema.reflect)
            await connection.execute(Channel.__table__.insert().values(id=123, title="Канал"))
            await connection.execute(Message.__table__.insert().values(
                channel_id=123, message_id=10, observed_at=now, last_origin="history",
                payload={"text": "Объявление"}, raw={"id": 10},
            ))
            await connection.execute(Event.__table__.insert().values(
                id="event", channel_id=123, message_id=10, kind="snapshot", origin="history",
                received_at=now, applied=True, raw={"id": 10},
            ))
            if "observer_commands" in previous_schema.tables:
                commands = previous_schema.tables["observer_commands"]
                values = {"name": "ping", "status": "done", "result": {"pong": True}}
                if "command_id" in commands.c:
                    values["command_id"] = literal(uuid4(), type_=Uuid())
                await connection.execute(commands.insert().values(**values))
            saved = {
                table.name: (await connection.execute(select(table))).all()
                for table in Base.metadata.sorted_tables
                if table.name in previous_schema.tables
            }

        await asyncio.to_thread(migrate, database_settings)
        await asyncio.to_thread(migrate, database_settings)
        async with engine.connect() as connection:
            tables = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
            assert set(tables) == {*Base.metadata.tables, "alembic_version"}
            assert "observer_commands" not in Base.metadata.tables
            foreign_keys = await connection.run_sync(
                lambda sync: inspect(sync).get_foreign_keys("telegram_messages"),
            )
            assert any(
                fk["constrained_columns"] == ["channel_id"]
                and fk["referred_table"] == "telegram_channels"
                and fk["referred_columns"] == ["id"]
                for fk in foreign_keys
            )
            for table in Base.metadata.sorted_tables:
                assert (await connection.execute(select(table))).all() == saved.get(table.name, [])
            differences = await connection.run_sync(
                lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata),
            )
            assert differences == []

        if previous == "e42d91b8a603":
            await asyncio.to_thread(command.downgrade, config, previous)
            async with engine.connect() as connection:
                differences = await connection.run_sync(
                    lambda sync: compare_metadata(
                        MigrationContext.configure(sync), previous_schema,
                    ),
                )
                assert differences == []
                assert (await connection.execute(
                    select(previous_schema.tables["observer_commands"]),
                )).all() == []
            await asyncio.to_thread(migrate, database_settings)
    finally:
        await engine.dispose()
