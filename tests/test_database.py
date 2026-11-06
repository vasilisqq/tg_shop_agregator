import asyncio

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from tg_market.db.models import Base
from tg_market.telegram.records import snapshot


async def test_migrations_are_repeatable_and_match_metadata(
    database, alembic_config, message_service, channel, make_photo_message,
):
    item = snapshot(make_photo_message(), channel, origin="live_new", pts=1)
    url = f"https://photos.example.com/{item.channel_id}/{item.message_id}/{item.photos[0].id}.jpg"
    item = item.model_copy(update={"photos": (item.photos[0].model_copy(update={"url": url}),)})
    await message_service.ingest(item)
    await asyncio.to_thread(command.upgrade, alembic_config, "head")
    async with database.engine.connect() as connection:
        differences = await connection.run_sync(
            lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata)
        )
    assert differences == []
    [saved] = await message_service.list_messages()
    assert saved.text == item.text
    assert saved.photos[0].url == url
