import asyncio
from datetime import UTC, datetime
from uuid import uuid4

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import MetaData, Uuid, inspect, literal, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from tg_market.db.database import Database
from tg_market.db.models import Base
from tg_market.repositories import MessageRepository
from tg_market.services import PostService


async def test_compaction_preserves_uuid_photos_ordering_and_unknown_deletions(
    database_settings, alembic_config, monkeypatch,
):
    await asyncio.to_thread(command.upgrade, alembic_config, "b17d942e6ac0")
    engine = create_async_engine(database_settings.database_url.get_secret_value())
    monkeypatch.setattr("tg_market.db.database.settings", database_settings)
    database = Database()
    service = PostService(database)
    legacy = MetaData()
    now = datetime.now(UTC)
    channel_id, grouped_id, photo_id = -1001234567890, 9007199254740993, 9007199254740995
    post_id = uuid4()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(legacy.reflect)
            await connection.execute(legacy.tables["telegram_channels"].insert().values(
                id=channel_id, title="Канал", username="market_test",
            ))
            for message_id in (1, 3, 5):
                removed = message_id == 5
                await connection.execute(legacy.tables["telegram_messages"].insert().values(
                    channel_id=channel_id, message_id=message_id, revision=4,
                    observed_at=now, source_at=None if removed else now, deleted=removed,
                    last_origin="live_delete" if removed else "live_edit", last_pts=20,
                    content_hash=None, raw=None if removed else {"id": message_id},
                    payload=None if removed else {
                        "grouped_id": str(grouped_id), "text": f"Подпись {message_id}",
                        "media": {"kind": "photo", "id": str(photo_id), "sizes": []}
                        if message_id == 1 else None,
                    },
                ))
            await connection.execute(legacy.tables["telegram_posts"].insert().values(
                id=literal(post_id, type_=Uuid()), channel_id=channel_id, grouped_id=grouped_id,
                last_message_id=3, message_len=2, text="Подпись 1\n\nПодпись 3",
                photos=[{"photo_id": str(photo_id), "message_id": 1, "url": None}],
                source_url="https://t.me/old_username/1", deleted=False, last_update=now,
            ))
            for message_id in (1, 3, 5):
                await connection.execute(legacy.tables["telegram_post_messages"].insert().values(
                    channel_id=channel_id, message_id=message_id,
                    post_id=literal(post_id, type_=Uuid()),
                ))
            await connection.execute(legacy.tables["telegram_events"].insert().values(
                id="old-event", channel_id=channel_id, message_id=1, kind="message_snapshot",
                origin="live_edit", received_at=now, pts=20, applied=True, raw={"id": 1},
            ))

        await asyncio.to_thread(command.upgrade, alembic_config, "head")
        saved = await service.get_for_message(channel_id, 5)
        assert saved.id == post_id
        assert saved.grouped_id == grouped_id
        assert saved.message_ids == (1, 3)
        assert saved.message_len == 2
        assert saved.photos[0].photo_id == photo_id
        assert saved.photos[0].url is None
        assert saved.source_url == "https://t.me/market_test/1"
        assert saved.text == "Подпись 1\n\nПодпись 3"
        async with database.session() as session:
            source = await MessageRepository(session).get(channel_id, 1)
            assert [photo.id for photo in source.photos] == [photo_id]
            assert source.grouped_id == grouped_id
            assert source.text == "Подпись 1"
            assert source.last_pts == 20
            assert source.last_origin == "live_edit"
            tombstone = await MessageRepository(session).get(channel_id, 5)
            assert tombstone.deleted and tombstone.source_at is None
            assert tombstone.photos == []
        async with engine.connect() as connection:
            assert "telegram_events" not in await connection.run_sync(
                lambda sync: inspect(sync).get_table_names(),
            )
            assert await connection.run_sync(lambda sync: compare_metadata(
                MigrationContext.configure(sync), Base.metadata,
            )) == []
            if connection.dialect.name == "sqlite":
                assert (await connection.execute(text("PRAGMA foreign_key_check"))).all() == []

        await database.close()
        await engine.dispose()
        await asyncio.to_thread(command.downgrade, alembic_config, "b17d942e6ac0")
        async with engine.connect() as connection:
            assert await connection.run_sync(lambda sync: compare_metadata(
                MigrationContext.configure(sync), legacy,
            )) == []
            assert (await connection.execute(select(legacy.tables["telegram_events"]))).all() == []
            table = legacy.tables["telegram_messages"]
            payload = (await connection.execute(select(table.c.payload).where(
                table.c.channel_id == channel_id, table.c.message_id == 1,
            ))).scalar_one()
            assert payload["text"] == "Подпись 1"
            assert payload["media"]["id"] == str(photo_id)
        await engine.dispose()
        await asyncio.to_thread(command.upgrade, alembic_config, "head")
        restored = await service.get_for_message(channel_id, 5)
        # После отката ниже версии LLM очередь создаётся заново с текущим временем.
        exclude = {"data": {"processing": {"available_at"}}}
        assert restored.model_dump(exclude=exclude) == saved.model_dump(exclude=exclude)
    finally:
        await database.close()
        await engine.dispose()
