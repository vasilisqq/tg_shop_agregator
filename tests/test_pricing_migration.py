import asyncio
import hashlib
from datetime import UTC, datetime
from uuid import uuid4

from alembic import command
from sqlalchemy import MetaData, Uuid, inspect, literal, select
from sqlalchemy.ext.asyncio import create_async_engine


async def test_pricing_migration_preserves_products_and_does_not_invent_reply_metadata(
    database_settings, alembic_config,
):
    await asyncio.to_thread(command.upgrade, alembic_config, "b0d64f2e5379")
    engine = create_async_engine(database_settings.database_url.get_secret_value())
    legacy = MetaData()
    now = datetime.now(UTC)
    channel_id, post_id = -1001234567890, uuid4()
    text = "Куртка 80 €"
    data = {"processing": {
        "status": "pending", "source_hash": hashlib.sha256(text.encode()).hexdigest(),
        "available_at": now.isoformat(timespec="microseconds"),
    }}
    try:
        async with engine.begin() as connection:
            await connection.run_sync(legacy.reflect)
            await connection.execute(legacy.tables["telegram_channels"].insert().values(
                id=channel_id, title="Канал", username=None,
            ))
            messages = legacy.tables["telegram_messages"]
            await connection.execute(messages.insert().values(
                channel_id=channel_id, message_id=1, text=text, deleted=False,
                source_at=now, observed_at=now, last_origin="history",
            ))
            await connection.execute(legacy.tables["telegram_posts"].insert().values(
                id=literal(post_id, type_=Uuid()), channel_id=channel_id, data=data,
                last_update=now, deleted=False,
            ))
            await connection.execute(legacy.tables["telegram_post_messages"].insert().values(
                channel_id=channel_id, message_id=1, post_id=literal(post_id, type_=Uuid()),
            ))
            before = {
                name: (await connection.execute(select(table))).mappings().all()
                for name, table in legacy.tables.items() if name != "alembic_version"
            }
        await engine.dispose()
        await asyncio.to_thread(command.upgrade, alembic_config, "head")
        current = MetaData()
        async with engine.connect() as connection:
            await connection.run_sync(current.reflect)
            for name, rows in before.items():
                actual = (await connection.execute(select(legacy.tables[name]))).mappings().all()
                assert actual == rows
            [message] = (await connection.execute(select(
                current.tables["telegram_messages"],
            ))).mappings().all()
            assert message["published_at"] is None
            assert message["reply_to_message_id"] is message["reply_to_channel_id"] is None
            assert message["pricing_allowed"]
            events = await connection.execute(select(current.tables["telegram_pricing_events"]))
            assert events.all() == []
            foreign_keys = await connection.run_sync(
                lambda sync: inspect(sync).get_foreign_keys("telegram_pricing_events"),
            )
            assert {tuple(fk["constrained_columns"]) for fk in foreign_keys} == {
                ("channel_id", "message_id"), ("channel_id", "post_id"),
            }
        await engine.dispose()
        await asyncio.to_thread(command.downgrade, alembic_config, "b0d64f2e5379")
        async with engine.connect() as connection:
            for name, rows in before.items():
                actual = (await connection.execute(select(legacy.tables[name]))).mappings().all()
                assert actual == rows
    finally:
        await engine.dispose()
