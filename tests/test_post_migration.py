import asyncio
from datetime import UTC, datetime
from uuid import UUID

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import MetaData, inspect, select
from sqlalchemy.ext.asyncio import create_async_engine

from tg_market.db.database import Database
from tg_market.db.models import Base, Channel, Message, PostMessage
from tg_market.services import PostService
from tg_market.telegram.records import deletion


async def test_post_membership_migration_preserves_sources_and_recovers_deleted_members(
    database_settings, alembic_config, monkeypatch,
):
    await asyncio.to_thread(command.upgrade, alembic_config, "a64b31d8e025")
    engine = create_async_engine(database_settings.database_url.get_secret_value())
    monkeypatch.setattr("tg_market.db.database.settings", database_settings)
    database = Database()
    service = PostService(database)
    previous_schema = MetaData()
    now = datetime.now(UTC)
    grouped_id = 9007199254740993

    def source(channel_id, message_id, group, *, deleted=False, payload=True):
        return {
            "channel_id": channel_id, "message_id": message_id, "deleted": deleted, "revision": 1,
            "observed_at": now, "source_at": now, "last_origin": "history",
            "payload": {
                "grouped_id": str(group) if group is not None else None,
                "text": f"Сообщение {message_id}", "media": None,
                "source_url": f"https://t.me/c/{channel_id}/{message_id}",
            } if payload else None,
            "raw": {"id": message_id},
        }

    def legacy_post(channel_id, group, message_ids, *, deleted=False):
        return {
            "channel_id": channel_id, "grouped_id": group, "message_ids": message_ids,
            "last_message_id": message_ids[-1], "message_len": len(message_ids),
            "text": "\n\n".join(f"Сообщение {message_id}" for message_id in message_ids),
            "photos": [], "deleted": deleted,
            "source_url": f"https://t.me/c/{channel_id}/{message_ids[0]}", "last_update": now,
        }

    try:
        async with engine.begin() as connection:
            await connection.run_sync(previous_schema.reflect)
            await connection.execute(Channel.__table__.insert(), [
                {"id": 123, "title": "Первый канал"}, {"id": 456, "title": "Второй канал"},
            ])
            messages = previous_schema.tables["telegram_messages"]
            await connection.execute(messages.insert(), [
                source(123, 3, grouped_id, deleted=True),
                source(123, 5, grouped_id), source(123, 9, grouped_id),
                source(123, 12, None, deleted=True, payload=False),
                source(123, 20, 789, deleted=True, payload=False),
                source(123, 24, 789, deleted=True),
                source(123, 50, 999),  # Ещё не собранная публикация.
                source(456, 5, grouped_id),
            ])
            await connection.execute(previous_schema.tables["telegram_posts"].insert(), [
                legacy_post(123, grouped_id, [5, 9]),
                legacy_post(123, None, [12], deleted=True),
                legacy_post(123, 789, [20], deleted=True),
                legacy_post(456, grouped_id, [5]),
            ])
            kept_columns = (
                "channel_id", "message_id", "deleted", "source_at", "observed_at",
                "last_pts", "last_origin",
            )
            original_sources = (await connection.execute(select(
                *(messages.c[name] for name in kept_columns),
            ).order_by(
                messages.c.channel_id, messages.c.message_id,
            ))).all()

        await asyncio.to_thread(command.upgrade, alembic_config, "b17d942e6ac0")
        membership_schema = MetaData()
        async with engine.connect() as connection:
            await connection.run_sync(membership_schema.reflect)
            table = membership_schema.tables["telegram_posts"]
            original_ids = {
                (row.channel_id, row.grouped_id): UUID(str(row.id))
                for row in (await connection.execute(select(table))).all()
            }
        await asyncio.to_thread(command.upgrade, alembic_config, "head")
        await asyncio.to_thread(command.upgrade, alembic_config, "head")
        async with engine.connect() as connection:
            columns = await connection.run_sync(
                lambda sync: inspect(sync).get_columns("telegram_posts"),
            )
            assert "message_ids" not in {column["name"] for column in columns}
            differences = await connection.run_sync(
                lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata),
            )
            assert differences == []
            assert (await connection.execute(select(
                *(Message.__table__.c[name] for name in kept_columns),
            ).order_by(
                Message.channel_id, Message.message_id,
            ))).all() == original_sources

        album = await service.get_for_message(123, 3)
        assert isinstance(album.id, UUID)
        assert album.id == original_ids[123, grouped_id]
        assert album.message_ids == (5, 9)
        assert album.last_message_id == 9
        assert album.text == "Сообщение 5\n\nСообщение 9"
        assert album.grouped_id == grouped_id
        assert await service.get_for_message(123, 5) == album
        assert await service.get_for_message(123, 9) == album
        other = await service.get_for_message(456, 5)
        assert other.id != album.id
        assert other.message_ids == (5,)
        assert await service.get_for_message(456, 3) is None
        assert await service.get_for_message(123, 50) is None

        standalone = await service.get_for_message(123, 12)
        deleted_album = await service.get_for_message(123, 24)
        assert standalone.id != deleted_album.id
        for deleted in (standalone, deleted_album):
            assert deleted.deleted
            assert deleted.message_ids == ()
            assert deleted.message_len == 0
            assert deleted.text == ""
            assert deleted.photos == ()
        assert deleted_album.id == original_ids[123, 789]
        assert deleted_album.last_message_id == 24
        assert await service.get_for_message(123, 20) == deleted_album
        _, post_id = await service.capture(deletion(123, 20, origin="live_delete", pts=2))
        assert post_id == deleted_album.id
        async with database.session() as session:
            assert set((await session.execute(select(
                PostMessage.channel_id, PostMessage.message_id, PostMessage.post_id,
            ))).all()) == {
                (123, 3, album.id), (123, 5, album.id), (123, 9, album.id),
                (123, 12, standalone.id), (123, 20, deleted_album.id),
                (123, 24, deleted_album.id), (456, 5, other.id),
            }

        await database.close()
        await engine.dispose()
        await asyncio.to_thread(command.downgrade, alembic_config, "a64b31d8e025")
        async with engine.connect() as connection:
            differences = await connection.run_sync(
                lambda sync: compare_metadata(MigrationContext.configure(sync), previous_schema),
            )
            assert differences == []
            table = previous_schema.tables["telegram_posts"]
            restored = {
                (row.channel_id, row.grouped_id): row
                for row in (await connection.execute(select(table))).all()
            }
            assert restored[123, grouped_id].message_ids == [5, 9]
            assert restored[123, None].message_ids == [12]
            assert restored[123, 789].message_ids == [20, 24]
            assert restored[123, 789].last_message_id == 24
            assert restored[123, 789].message_len == 2

        await engine.dispose()
        await asyncio.to_thread(command.upgrade, alembic_config, "head")
        # Повторный upgrade восстанавливает в том числе удалённые ID вне старого массива.
        migrated_again = await service.get_for_message(123, 3)
        assert migrated_again.message_ids == (5, 9)
        assert await service.get_for_message(123, 5) == migrated_again
        assert (await service.get_for_message(123, 24)).deleted
    finally:
        await database.close()
        await engine.dispose()
