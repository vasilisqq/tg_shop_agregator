import asyncio

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from tg_market.db.migrate import migrate
from tg_market.db.models import Base
from tg_market.telegram.records import snapshot


async def test_migrations_are_repeatable_and_match_metadata(
    database, database_settings, message_service, channel, make_message,
):
    await message_service.ingest(snapshot(make_message(), channel, origin="live_new", pts=1))
    await asyncio.to_thread(migrate, database_settings)
    async with database.engine.connect() as connection:
        differences = await connection.run_sync(
            lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata)
        )
    assert differences == []
    assert (await message_service.list_messages())[0]["message"]["text"] == make_message().message
