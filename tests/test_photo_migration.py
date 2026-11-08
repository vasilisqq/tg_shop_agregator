import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import MetaData, Uuid, literal, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from tg_market.db.database import Database
from tg_market.services import MessageService, PostService
from tg_market.telegram.records import snapshot


async def test_photo_migration_preserves_urls_tombstones_ordering_and_post_uuid(
    database_settings, alembic_config, monkeypatch,
):
    await asyncio.to_thread(command.upgrade, alembic_config, "d9e20a6b7134")
    engine = create_async_engine(database_settings.database_url.get_secret_value())
    monkeypatch.setattr("tg_market.db.database.settings", database_settings)
    database = Database()
    legacy = MetaData()
    now = datetime.now(UTC)
    channel_id, other_channel = -1001234567890, -1001234567891
    photo_id, grouped_id = 9007199254740993, 9007199254740995
    post_id = uuid4()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(legacy.reflect)
            channels = legacy.tables["telegram_channels"]
            messages = legacy.tables["telegram_messages"]
            links = legacy.tables["telegram_post_messages"]
            await connection.execute(channels.insert(), [
                {"id": channel_id, "title": "Канал", "username": "market_test"},
                {"id": other_channel, "title": "Другой канал", "username": None},
            ])
            for source_channel, message_id in (
                (channel_id, 1), (channel_id, 2), (channel_id, 3), (channel_id, 4),
                (other_channel, 1),
            ):
                has_photo = message_id in (1, 3)
                await connection.execute(messages.insert().values(
                    channel_id=source_channel, message_id=message_id,
                    text="Фото 🧥" if has_photo else "", deleted=message_id >= 3,
                    grouped_id=grouped_id if message_id != 4 else None,
                    source_at=now if message_id != 4 else None, observed_at=now,
                    last_pts=20, last_origin="live_edit" if message_id < 3 else "live_delete",
                    photo_id=photo_id if has_photo else None,
                    photo_url=f"https://photos.example.com/{source_channel}%2F{message_id}.jpg"
                    if has_photo else None,
                ))
            await connection.execute(legacy.tables["telegram_posts"].insert().values(
                id=literal(post_id, type_=Uuid()), channel_id=channel_id, grouped_id=grouped_id,
                text="Фото 🧥", deleted=False, last_update=now,
            ))
            for message_id in (1, 2, 3, 4):
                await connection.execute(links.insert().values(
                    channel_id=channel_id, message_id=message_id,
                    post_id=literal(post_id, type_=Uuid()),
                ))
            query = select(messages).order_by(messages.c.channel_id, messages.c.message_id)
            originals = (await connection.execute(query)).mappings().all()

        await engine.dispose()
        await asyncio.to_thread(command.upgrade, alembic_config, "head")
        saved = await PostService(database).get_for_message(channel_id, 4)
        assert saved.id == post_id
        assert saved.message_ids == (1, 2)
        assert saved.grouped_id == grouped_id
        assert saved.text == "Фото 🧥"
        assert [(photo.message_id, photo.photo_id, photo.url) for photo in saved.photos] == [
            (1, photo_id, f"https://photos.example.com/{channel_id}%2F1.jpg"),
        ]
        snapshots = {
            (item.channel_id, item.message_id): item
            for item in await MessageService(database).list_messages(include_deleted=True)
        }
        assert len(snapshots) == len(originals)
        for original in originals:
            item = snapshots[original.channel_id, original.message_id]
            assert item.text == original.text
            assert item.deleted == original.deleted
            assert item.pts == original.last_pts
            assert item.origin == original.last_origin
            assert item.grouped_id == original.grouped_id
            assert [(photo.id, photo.url) for photo in item.photos] == (
                [(original.photo_id, original.photo_url)] if original.photo_id else []
            )
        assert snapshots[channel_id, 4].source_at is None
        async with engine.connect() as connection:
            assert (await connection.execute(select(links.c.message_id).order_by(
                links.c.message_id,
            ))).scalars().all() == [1, 2, 3, 4]
            if connection.dialect.name == "sqlite":
                assert (await connection.execute(text("PRAGMA foreign_key_check"))).all() == []

        await database.close()
        await engine.dispose()
        await asyncio.to_thread(command.downgrade, alembic_config, "d9e20a6b7134")
        async with engine.connect() as connection:
            assert (await connection.execute(query)).mappings().all() == originals
            assert await connection.run_sync(lambda sync: compare_metadata(
                MigrationContext.configure(sync), legacy,
            )) == []
        await engine.dispose()
        await asyncio.to_thread(command.upgrade, alembic_config, "head")
        restored = await PostService(database).get_for_message(channel_id, 4)
        # После отката ниже версии LLM очередь создаётся заново с текущим временем.
        exclude = {"data": {"processing": {"available_at"}}}
        assert restored.model_dump(exclude=exclude) == saved.model_dump(exclude=exclude)
    finally:
        await database.close()
        await engine.dispose()


async def test_downgrade_with_multiple_photos_leaves_schema_and_data_intact(
    database, alembic_config, message_service, channel, make_rich_message,
):
    item = snapshot(make_rich_message(), channel)
    await message_service.ingest(item)
    await database.engine.dispose()
    await asyncio.to_thread(command.downgrade, alembic_config, "e7f31c9a2046")
    legacy = MetaData()
    async with database.engine.connect() as connection:
        await connection.run_sync(legacy.reflect)
        queries = {
            name: select(table).order_by(*table.primary_key.columns)
            for name, table in legacy.tables.items()
        }
        before = {
            name: (await connection.execute(query)).mappings().all()
            for name, query in queries.items()
        }
    await database.engine.dispose()
    with pytest.raises(RuntimeError, match="multiple photos"):
        await asyncio.to_thread(command.downgrade, alembic_config, "d9e20a6b7134")
    async with database.engine.connect() as connection:
        for name, query in queries.items():
            assert (await connection.execute(query)).mappings().all() == before[name]
        assert await connection.run_sync(lambda sync: compare_metadata(
            MigrationContext.configure(sync), legacy,
        )) == []
        assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == (
            "e7f31c9a2046"
        )
