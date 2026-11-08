import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import MetaData, Uuid, literal, select
from sqlalchemy.ext.asyncio import create_async_engine

from tg_market.config import Settings
from tg_market.parsing.llm import ExtractionError, ExtractionResponse
from tg_market.schemas.product import Price, ProductExtraction, TextEvidence
from tg_market.services.extraction import ExtractionService
from tg_market.telegram.post import Post


async def test_existing_posts_are_backfilled_without_changing_source_data(
    database_settings, alembic_config,
):
    await asyncio.to_thread(command.upgrade, alembic_config, "e7f31c9a2046")
    engine = create_async_engine(database_settings.database_url.get_secret_value())
    legacy = MetaData()
    channel_id = -1001234567890
    now = datetime.now(UTC)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(legacy.reflect)
            await connection.execute(legacy.tables["telegram_channels"].insert().values(
                id=channel_id, title="Канал", username=None,
            ))
            posts = legacy.tables["telegram_posts"]
            for message_id, (text, deleted) in enumerate([
                ("Куртка L, 2500 ₽", False), ("", False), ("", True),
            ], start=1):
                post_id = uuid4()
                await connection.execute(legacy.tables["telegram_messages"].insert().values(
                    channel_id=channel_id, message_id=message_id, grouped_id=None,
                    text=text, deleted=deleted, source_at=now, observed_at=now,
                    last_origin="history",
                ))
                await connection.execute(posts.insert().values(
                    id=literal(post_id, type_=Uuid()), channel_id=channel_id, grouped_id=None,
                    text=text, deleted=deleted, last_update=now,
                ))
                await connection.execute(legacy.tables["telegram_post_messages"].insert().values(
                    post_id=literal(post_id, type_=Uuid()), channel_id=channel_id,
                    message_id=message_id,
                ))
            query = select(posts).order_by(posts.c.id)
            original = (await connection.execute(query)).mappings().all()
        await engine.dispose()
        await asyncio.to_thread(command.upgrade, alembic_config, "head")
        current = MetaData()
        async with engine.connect() as connection:
            await connection.run_sync(current.reflect)
            assert "llm_request_budget" not in current.tables
            assert "post_extractions" not in current.tables
            current_posts = current.tables["telegram_posts"]
            assert "text" not in current_posts.c and "data" in current_posts.c
            rows = (await connection.execute(select(current_posts))).mappings().all()
            by_id = {row["id"]: row for row in rows}
            assert len(rows) == 3
            for post in original:
                row = by_id[post["id"]]
                state = row["data"]["processing"]
                assert state["source_hash"] == hashlib.sha256(post["text"].encode()).hexdigest()
                assert state["status"] == ("pending" if post["text"] else "skipped")
                assert row["data"].get("classification") is None and state["attempts"] == 0
                assert {key: value for key, value in row.items() if key != "data"} == {
                    **{key: value for key, value in post.items() if key != "text"},
                    "parent_id": None, "item_number": None, "item": None,
                    "is_container": False, "split_issues": [],
                }
        await engine.dispose()
        await asyncio.to_thread(command.downgrade, alembic_config, "e7f31c9a2046")
        async with engine.connect() as connection:
            assert (await connection.execute(query)).mappings().all() == original
    finally:
        await engine.dispose()


@pytest.mark.parametrize("status", ["done", "failed", "processing"])
async def test_product_json_migration_preserves_results_and_requeues_interrupted_work(
    database, post_service, channel, make_message, alembic_config, status,
):
    await post_service.save(Post.from_messages([make_message(
        text="Куртка L. Не новая, пятно. 2 500 ₽",
    )], channel))
    service = ExtractionService(
        database, Settings(_env_file=None, llm_debounce_seconds=0), "a" * 64,
    )
    job = await service.claim()
    assert job is not None
    response = ExtractionResponse(ProductExtraction(
        classification="product", title="Куртка", description="Не новая, пятно.", size="L",
        price=Price(kind="fixed", amount_minor="250000", currency="RUB", raw="2 500 ₽"),
        evidence=TextEvidence(
            title=("Куртка",), description=("Не новая, пятно.",), size="L", price="2 500 ₽",
        ),
    ), "test-model", 500, 100)
    if status == "done":
        assert await service.complete(job, response)
    elif status == "failed":
        await service.fail(job, ExtractionError("input_too_long"))
    [original] = await post_service.list_posts()
    await database.engine.dispose()
    await asyncio.to_thread(command.downgrade, alembic_config, "f8a42d0b3157")
    legacy = MetaData()
    now = datetime.now(UTC)
    async with database.engine.begin() as connection:
        await connection.run_sync(legacy.reflect)
        await connection.execute(legacy.tables["llm_request_budget"].insert().values(
            id=1, day=now.date(), requests=100, next_request_at=now + timedelta(days=1),
        ))
        if status == "processing":
            await connection.execute(legacy.tables["post_extractions"].update().values(
                status="processing", attempts=1, lease_token=literal(job.token, type_=Uuid()),
                lease_until=now + timedelta(minutes=5),
            ))
    await database.engine.dispose()
    await asyncio.to_thread(command.upgrade, alembic_config, "head")
    current = MetaData()
    async with database.engine.connect() as connection:
        await connection.run_sync(current.reflect)
    assert "llm_request_budget" not in current.tables
    assert "post_extractions" not in current.tables
    assert "text" not in current.tables["telegram_posts"].c
    [saved] = await post_service.list_posts()
    if status == "processing":
        assert saved.data.processing.status == "pending"
        assert saved.data.processing.attempts == 0 and saved.data.processing.lease_token is None
        assert not await service.complete(job, response)
        restarted = await service.claim(now=now + timedelta(minutes=1))
        assert restarted.post_id == job.post_id and restarted.token != job.token
    else:
        # Эта миграция сохраняет LLM JSON. Ценовые факты более новой версии схемы
        # удалены downgrade и появятся заново при следующем чтении Telegram.
        assert saved.model_dump(exclude={"pricing"}) == original.model_dump(exclude={"pricing"})


async def test_migration_checks_source_text_before_removing_it(
    database, post_service, channel, make_message, alembic_config,
):
    await post_service.save(Post.from_messages([make_message()], channel))
    await database.engine.dispose()
    await asyncio.to_thread(command.downgrade, alembic_config, "a9c53e1d4268")
    legacy = MetaData()
    async with database.engine.begin() as connection:
        await connection.run_sync(legacy.reflect)
        posts = legacy.tables["telegram_posts"]
        await connection.execute(posts.update().values(text="Текст без исходного сообщения"))
    await database.engine.dispose()
    with pytest.raises(RuntimeError, match="Cannot reconstruct telegram_posts.text"):
        await asyncio.to_thread(command.upgrade, alembic_config, "head")
    current = MetaData()
    async with database.engine.connect() as connection:
        await connection.run_sync(current.reflect)
        assert "text" in current.tables["telegram_posts"].c
        assert "data" not in current.tables["telegram_posts"].c
        assert "post_extractions" in current.tables
        assert await connection.scalar(select(posts.c.text)) == "Текст без исходного сообщения"
