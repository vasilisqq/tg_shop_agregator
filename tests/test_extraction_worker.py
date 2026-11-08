import asyncio
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import types, utils

from tg_market.config import Settings
from tg_market.db.models import Post as StoredPost
from tg_market.extraction_worker import ExtractionWorker
from tg_market.parsing.llm import ExtractionError, ExtractionResponse
from tg_market.repositories.extraction import ExtractionRepository
from tg_market.schemas.product import Price, ProductExtraction
from tg_market.services.extraction import ExtractionService
from tg_market.telegram.post import Post
from tg_market.telegram.records import deletion, snapshot


def response(title="Куртка", **fields):
    return ExtractionResponse(
        ProductExtraction(classification="product", title=title, **fields),
        "openai/gpt-oss-20b", 450, 120,
    )


@pytest.fixture
def extraction_settings():
    return Settings(
        _env_file=None, llm_api_key="test-key", llm_debounce_seconds=0,
        llm_requests_per_minute=1000, llm_poll_interval=0.01,
    )


@pytest.fixture
def extraction_service(database, extraction_settings):
    return ExtractionService(database, extraction_settings, "a" * 64)


async def test_saved_posts_queue_atomically_and_unchanged_text_reuses_result(
    database, post_service, extraction_service, channel, make_photo_message,
):
    message = make_photo_message(text="Куртка L, 2500 ₽")
    await post_service.save(Post.from_messages([message], channel))
    [post] = await post_service.list_posts()
    assert post.data.processing.status == "pending" and post.data.classification is None
    now = datetime.now(UTC) + timedelta(seconds=1)
    job = await extraction_service.claim(now=now)
    extracted = response(size="L", price=Price(kind="fixed", amount_minor="250000", currency="RUB"))
    assert await extraction_service.complete(job, extracted)
    [saved] = await post_service.list_posts()
    assert saved.data.processing.status == "done"
    assert saved.data.model_dump(exclude={"processing"}) == extracted.result.model_dump()

    # Повтор истории и замена фотографии не меняют вход текстовой модели.
    await post_service.save(Post.from_messages([message], channel))
    await post_service.capture(snapshot(make_photo_message(
        text=message.message, photo_id=999, edit_date=channel.date + timedelta(hours=1),
    ), channel, origin="live_edit", pts=2))
    [refreshed] = await post_service.list_posts()
    assert refreshed.data == saved.data
    assert refreshed.photos[0].photo_id == 999
    assert await extraction_service.claim(now=now + timedelta(seconds=1)) is None
    async with database.session() as session:
        row = await session.get(StoredPost, job.post_id)
        assert row.data["processing"]["attempts"] == 1
        assert {key: value for key, value in row.data.items() if key != "processing"} == (
            extracted.result.model_dump(mode="json")
        )


@pytest.mark.parametrize("change", ["edit", "delete"])
async def test_late_model_response_cannot_overwrite_edit_or_restore_deleted_post(
    post_service, extraction_service, channel, make_message, change,
):
    await post_service.save(Post.from_messages([make_message(text="Куртка 2500 ₽")], channel))
    now = datetime.now(UTC) + timedelta(seconds=1)
    old_job = await extraction_service.claim(now=now)
    if change == "edit":
        item = snapshot(make_message(
            text="Худи", edit_date=channel.date + timedelta(hours=1),
        ), channel, origin="live_edit", pts=2)
    else:
        item = deletion(utils.get_peer_id(channel), 1, origin="live_delete", pts=2)
    await post_service.capture(item)
    current = await post_service.get_for_message(utils.get_peer_id(channel), 1)
    assert current.data.processing.status == ("pending" if change == "edit" else "skipped")
    assert current.data.classification is None
    assert not await extraction_service.complete(old_job, response(size="L"))
    if change == "edit":
        new_job = await extraction_service.claim(now=now + timedelta(seconds=1))
        assert new_job.text == "Худи" and new_job.token != old_job.token
        assert await extraction_service.complete(new_job, response("Худи"))
        current = await post_service.get_for_message(utils.get_peer_id(channel), 1)
        assert current.data.title == "Худи"
        result = current.data
        assert result.price.amount_minor is result.size is None
    else:
        assert current.deleted
        assert await extraction_service.claim(now=now + timedelta(minutes=1)) is None


async def test_successful_extraction_is_withdrawn_immediately_on_text_edit(
    post_service, extraction_service, channel, make_message,
):
    await post_service.save(Post.from_messages([make_message()], channel))
    job = await extraction_service.claim()
    assert await extraction_service.complete(job, response())
    await post_service.capture(snapshot(make_message(
        text="", edit_date=channel.date + timedelta(hours=1),
    ), channel, origin="live_edit", pts=2))
    [post] = await post_service.list_posts()
    assert post.data.processing.status == "skipped" and post.data.classification is None


async def test_album_captions_are_debounced_and_parsed_together(
    database, extraction_settings, post_service, channel, make_message,
):
    service = ExtractionService(database, extraction_settings.model_copy(update={
        "llm_debounce_seconds": 3,
    }), "a" * 64)
    texts = [(3, "2500 ₽"), (1, "Куртка"), (2, "Размер L")]
    for message_id, text in texts:
        await post_service.capture(snapshot(make_message(
            message_id, text, grouped_id=123,
        ), channel, origin="live_new", pts=message_id + 10), create_post=True)
        assert await service.claim() is None
    job = await service.claim(now=datetime.now(UTC) + timedelta(seconds=4))
    assert job.text == "Куртка\n\nРазмер L\n\n2500 ₽"
    [post] = await post_service.list_posts()
    assert post.id == job.post_id and post.message_ids == (1, 2, 3)


async def test_extraction_invalidation_rolls_back_with_source_write_failure(
    post_service, extraction_service, channel, make_message, monkeypatch,
):
    await post_service.save(Post.from_messages([make_message()], channel))
    job = await extraction_service.claim()
    await extraction_service.complete(job, response())
    [original] = await post_service.list_posts()
    refresh = ExtractionRepository.refresh

    async def interrupted(repository, *args):
        await refresh(repository, *args)
        raise RuntimeError("Не удалось поставить текст на разбор")

    monkeypatch.setattr(ExtractionRepository, "refresh", interrupted)
    with pytest.raises(RuntimeError, match="поставить текст"):
        await post_service.capture(snapshot(make_message(
            text="Худи", edit_date=channel.date + timedelta(hours=1),
        ), channel, origin="live_edit", pts=2))
    assert await post_service.list_posts() == [original]


async def test_expired_lease_is_reclaimed_and_previous_worker_loses_ownership(
    database, post_service, extraction_settings, channel, make_message,
):
    await post_service.save(Post.from_messages([make_message()], channel))
    first = ExtractionService(database, extraction_settings, "a" * 64)
    second = ExtractionService(database, extraction_settings, "a" * 64)
    now = datetime.now(UTC) + timedelta(seconds=1)
    old = await first.claim(now=now.astimezone(timezone(timedelta(hours=3))))
    assert await second.claim(now=now + timedelta(seconds=1)) is None
    new = await second.claim(now=now + timedelta(seconds=41))
    assert new.post_id == old.post_id and new.token != old.token
    assert not await first.complete(old, response("Поздний ответ"))
    assert await second.complete(new, response())
    [post] = await post_service.list_posts()
    assert post.data.title == "Куртка"


@pytest.mark.parametrize("reset", ["next_day", "restart"])
async def test_in_memory_request_limits_reset_next_utc_day_or_restart(
    database, post_service, extraction_settings, channel, make_message, reset,
):
    settings = extraction_settings.model_copy(update={
        "llm_daily_request_limit": 2, "llm_requests_per_minute": 2,
    })
    service = ExtractionService(database, settings, "a" * 64)
    for message_id in range(1, 4):
        await post_service.save(Post.from_messages([make_message(message_id)], channel))
    now = datetime.now(UTC) + timedelta(seconds=1)
    for seconds in (0, 30):
        job = await service.claim(now=now + timedelta(seconds=seconds))
        assert job is not None
        await service.complete(job, response())
        assert await service.claim(now=now + timedelta(seconds=seconds + 29)) is None
    assert await service.claim(now=now + timedelta(minutes=1)) is None
    if reset == "restart":
        service = ExtractionService(database, settings, "a" * 64)
        await service.configure()
        now += timedelta(minutes=1)
    else:
        now += timedelta(days=1)
    assert await service.claim(now=now) is not None


async def test_rate_limit_pauses_all_posts_even_if_failed_input_has_changed(
    post_service, extraction_service, channel, make_message,
):
    await post_service.save(Post.from_messages([make_message()], channel))
    old_job = await extraction_service.claim()
    await post_service.capture(snapshot(make_message(
        text="Худи", edit_date=channel.date + timedelta(hours=1),
    ), channel, origin="live_edit", pts=2))
    await extraction_service.fail(old_job, ExtractionError(
        "llm_rate_limit", rate_limited=True, retryable=True, retry_after=3600,
    ))
    now = datetime.now(UTC)
    assert await extraction_service.claim(now=now + timedelta(minutes=59)) is None
    assert await extraction_service.claim(now=now + timedelta(hours=1, seconds=1)) is not None


@pytest.mark.parametrize(("code", "attempts"), [("invalid_output", 2), ("llm_timeout", 3)])
async def test_retries_are_bounded_and_failed_input_waits_for_change(
    post_service, extraction_service, channel, make_message, code, attempts,
):
    await post_service.save(Post.from_messages([make_message()], channel))
    now = datetime.now(UTC) + timedelta(minutes=1)
    for index in range(attempts):
        job = await extraction_service.claim(now=now + timedelta(minutes=index))
        assert job is not None
        await extraction_service.fail(job, ExtractionError(code, retryable=True))
    [post] = await post_service.list_posts()
    assert post.data.processing.status == "failed" and post.data.processing.error == code
    assert post.data.classification is None
    assert await extraction_service.claim(now=now + timedelta(hours=1)) is None
    assert await post_service.reprocess(post.id)
    assert await extraction_service.claim(now=now + timedelta(hours=1)) is not None


async def test_429_does_not_permanently_fail_the_post(
    post_service, extraction_service, channel, make_message,
):
    await post_service.save(Post.from_messages([make_message()], channel))
    now = datetime.now(UTC) + timedelta(minutes=1)
    for index in range(4):
        job = await extraction_service.claim(now=now + timedelta(minutes=index))
        await extraction_service.fail(job, ExtractionError(
            "llm_rate_limit", rate_limited=True, retryable=True, retry_after=30,
        ))
    [post] = await post_service.list_posts()
    assert post.data.processing.status == "pending"
    assert await extraction_service.claim(now=now + timedelta(minutes=5)) is not None


@pytest.mark.parametrize("status", ["done", "failed"])
async def test_model_change_reprocesses_cached_and_failed_results(
    database, post_service, extraction_settings, extraction_service, channel, make_message,
    status,
):
    await post_service.save(Post.from_messages([make_message()], channel))
    old_job = await extraction_service.claim()
    if status == "done":
        await extraction_service.complete(old_job, response())
    else:
        await extraction_service.fail(old_job, ExtractionError("input_too_long"))
    settings = extraction_settings.model_copy(update={"llm_model": "another-model"})
    changed = ExtractionService(database, settings, "b" * 64)
    await changed.configure()
    [post] = await post_service.list_posts()
    assert post.data.processing.status == "pending" and post.data.classification is None
    job = await changed.claim(now=datetime.now(UTC) + timedelta(seconds=1))
    assert job is not None
    assert not await extraction_service.complete(old_job, response("Поздний ответ"))


async def test_cancelling_http_releases_job_and_never_holds_database_lock(
    database, post_service, extraction_settings, channel, make_message,
):
    await post_service.save(Post.from_messages([make_message()], channel))
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def extract(_text):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    extractor = SimpleNamespace(parser_key="a" * 64, extract=extract)
    worker = ExtractionWorker(database, extractor, extraction_settings.model_copy(update={
        "llm_daily_request_limit": 1,
    }))
    task = asyncio.create_task(worker.process_next())
    try:
        async with asyncio.timeout(3):
            await entered.wait()
            # Пока HTTP заблокирован, новое событие Telegram свободно сохраняется.
            await post_service.save(Post.from_messages([make_message(2)], channel))
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert stopped.is_set()
    posts = await post_service.list_posts()
    assert all(post.data.processing.status == "pending" for post in posts)
    assert await worker.service.claim(now=datetime.now(UTC) + timedelta(seconds=1)) is None


async def test_configuration_error_pauses_extraction_and_keeps_job_for_restart(
    database, post_service, extraction_settings, channel, make_message,
):
    await post_service.save(Post.from_messages([make_message()], channel))
    extractor = SimpleNamespace(parser_key="a" * 64, extract=AsyncMock(
        side_effect=ExtractionError("llm_http_401", configuration=True),
    ))
    worker = ExtractionWorker(database, extractor, extraction_settings)
    assert await worker.process_next()
    assert worker.paused
    [post] = await post_service.list_posts()
    assert post.data.processing.status == "pending" and post.data.processing.error == "llm_http_401"


async def test_worker_logs_validation_detail_and_keeps_stable_retry_code(
    database, post_service, extraction_settings, channel, make_message, caplog,
):
    await post_service.save(Post.from_messages([make_message()], channel))
    error = ExtractionError(
        "invalid_output", retryable=True, detail="evidence_missing:description.0",
    )
    extractor = SimpleNamespace(parser_key="a" * 64, extract=AsyncMock(side_effect=error))
    worker = ExtractionWorker(database, extractor, extraction_settings)
    assert await worker.process_next()
    [post] = await post_service.list_posts()
    assert f"post={post.id}: invalid_output: evidence_missing:description.0" in caplog.text
    assert "Куртка" not in caplog.text and "test-key" not in caplog.text
    assert post.data.processing.status == "pending"
    assert post.data.processing.error == "invalid_output"


async def test_late_extraction_and_reprocessing_preserve_reply_prices_and_channel_discounts(
    database, post_service, extraction_service, extraction_settings,
    channel, make_photo_message, make_message,
):
    await post_service.save(Post.from_messages([
        make_photo_message(text="Куртка L, 100 €"),
    ], channel))
    job = await extraction_service.claim()
    for message in (
        make_message(2, "Теперь 80", date=channel.date + timedelta(hours=1),
                     reply_to=types.MessageReplyHeader(reply_to_msg_id=1)),
        make_message(3, "На всё скидка 10%", date=channel.date + timedelta(hours=2)),
    ):
        await post_service.capture(snapshot(message, channel), create_post=True)
    [before] = await post_service.list_posts()
    assert before.data.processing.status == "processing"
    assert before.pricing.effective_price.amount_minor == "7200"
    assert job.text == "Куртка L, 100 €"
    assert await extraction_service.complete(job, response(
        size="L", price=Price(kind="fixed", amount_minor="10000", currency="EUR"),
    ))
    [after] = await post_service.list_posts()
    assert after.id == before.id and after.data.price.amount_minor == "10000"
    assert after.pricing == before.pricing
    assert await extraction_service.claim(now=datetime.now(UTC) + timedelta(seconds=1)) is None
    other_model = ExtractionService(database, extraction_settings, "b" * 64)
    await other_model.configure()
    [pending] = await post_service.list_posts()
    assert pending.pricing == before.pricing
    next_job = await other_model.claim(now=datetime.now(UTC) + timedelta(seconds=2))
    assert next_job.text == job.text
    await other_model.fail(next_job, ExtractionError("input_too_long"))
    [failed] = await post_service.list_posts()
    assert failed.pricing == before.pricing and failed.data.processing.status == "failed"
