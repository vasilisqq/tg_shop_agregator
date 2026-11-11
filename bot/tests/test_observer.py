import asyncio
import logging
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from aiohttp import web


@pytest.fixture
async def backend(unused_tcp_port):
    state = SimpleNamespace(
        submissions=[], post_status=200, reply_ready=asyncio.Event(), received=asyncio.Event(),
        response={"status": "done", "result": {"pong": True, "telegram_connected": True}},
        url=f"http://127.0.0.1:{unused_tcp_port}",
    )
    state.reply_ready.set()

    async def submit(request):
        message = await request.json()
        state.submissions.append(message)
        state.received.set()
        await state.reply_ready.wait()
        return web.json_response(
            {"command_id": message["command_id"], **state.response},
            status=state.post_status,
        )

    application = web.Application()
    application.router.add_post("/commands", submit)
    runner = web.AppRunner(application)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", unused_tcp_port).start()
        yield state
    finally:
        state.reply_ready.set()
        await runner.cleanup()


async def test_ping_gets_result_from_one_post_request(make_harness, backend):
    harness = make_harness(api_url=backend.url)
    await harness.feed("/start")
    assert "/ping" in harness.messages()[-1].text
    await harness.feed("/ping")
    assert "Сессия Telegram подключена" in harness.messages()[-1].text
    [submitted] = backend.submissions
    assert UUID(submitted["command_id"])
    assert submitted["name"] == "ping"
    assert submitted["payload"] == {}


@pytest.mark.parametrize(("response", "expected"), [
    ({"status": "done", "result": {"pong": True, "telegram_connected": False}}, "отключена"),
    ({"status": "failed", "error": "failed"}, "об ошибке проверки"),
    ({"status": "done", "result": {"pong": True}}, "некорректный результат"),
    ({"status": "queued"}, "некорректный ответ"),
])
async def test_ping_does_not_report_failed_checks_as_healthy(
    make_harness, backend, response, expected,
):
    backend.response = response
    harness = make_harness(api_url=backend.url)
    await harness.feed("/ping")
    assert expected in harness.messages()[-1].text
    assert "Сессия Telegram подключена" not in harness.messages()[-1].text


async def test_api_error_does_not_break_start_command(make_harness, backend):
    backend.post_status = 503
    harness = make_harness(api_url=backend.url)
    await harness.feed("/ping")
    assert "Не удалось обратиться к API" in harness.messages()[-1].text
    assert len(backend.submissions) == 1
    await harness.feed("/start")
    assert "TG Market" in harness.messages()[-1].text


@pytest.mark.parametrize("api_timeout", [False, True])
async def test_ping_times_out_without_resubmitting(make_harness, backend, api_timeout):
    if api_timeout:
        backend.post_status = 504
    else:
        backend.reply_ready.clear()
    harness = make_harness(api_url=backend.url, command_timeout=0.1)
    await harness.feed("/ping")
    assert "Не удалось дождаться результата" in harness.messages()[-1].text
    assert len(backend.submissions) == 1
    await harness.feed("/start")
    assert "/ping" in harness.messages()[-1].text


async def test_result_for_another_command_is_not_used(make_harness, backend):
    backend.response["command_id"] = str(uuid4())
    harness = make_harness(api_url=backend.url)
    await harness.feed("/ping")
    assert "некорректный ответ" in harness.messages()[-1].text


@pytest.mark.parametrize(("text", "expected"), [
    ("/join", "Укажи канал"),
    ("/join   ", "Укажи канал"),
    ("/join \t\n ", "Укажи канал"),
    ("/join @first @second", "один канал"),
])
async def test_join_requires_one_argument_without_calling_api(
    make_harness, backend, text, expected,
):
    harness = make_harness(api_url=backend.url)
    await harness.feed(text)
    assert expected in harness.messages()[-1].text
    assert not backend.submissions


@pytest.mark.parametrize("reference", [
    "@market_test", "https://t.me/market_test", "https://t.me/+invite", "-1001234567890",
])
async def test_join_sends_one_command_and_logs_its_id(make_harness, backend, caplog, reference):
    backend.response = {"status": "done", "result": {"joined": True, "channel": reference}}
    harness = make_harness(api_url=backend.url)
    with caplog.at_level(logging.INFO, logger="tg_market_bot.observer"):
        await harness.feed(f"/join   {reference}  ")
    assert "Смотритель подписан на канал" in harness.messages()[-1].text
    assert reference in harness.messages()[-1].text
    [submitted] = backend.submissions
    assert UUID(submitted["command_id"])
    assert submitted["name"] == "join_channel"
    assert submitted["payload"] == {"channel": reference}
    assert f"command_id={submitted['command_id']} name=join_channel: done" in caplog.text


async def test_repeated_join_reports_that_channel_is_already_joined(make_harness, backend):
    backend.response = {
        "status": "done",
        "result": {"joined": True, "already_joined": True, "channel": "@market_test"},
    }
    harness = make_harness(api_url=backend.url)
    await harness.feed("/join @market_test")
    assert harness.messages()[-1].text == "В канал уже войдено"
    assert len(backend.submissions) == 1


@pytest.mark.parametrize(("response", "expected"), [
    (
        {"status": "done", "result": {"joined": False, "request_sent": True}},
        "Ожидается одобрение",
    ),
    (
        {"status": "failed", "error": "Telegram ограничил запросы. Повтори через 30 с."},
        "Повтори через 30 с.",
    ),
    ({"status": "failed"}, "Причина не указана"),
    ({"status": "done", "result": {"joined": False}}, "некорректный результат"),
    ({"status": "done", "result": {"joined": "true"}}, "некорректный результат"),
    ({"status": "queued"}, "некорректный ответ"),
    (
        {"command_id": str(uuid4()), "status": "done", "result": {"joined": True}},
        "некорректный ответ",
    ),
])
async def test_join_does_not_report_pending_or_failed_as_joined(
    make_harness, backend, response, expected,
):
    backend.response = response
    harness = make_harness(api_url=backend.url)
    await harness.feed("/join @market_test")
    text = harness.messages()[-1].text
    assert expected in text
    assert "Смотритель подписан" not in text
    assert len(backend.submissions) == 1


@pytest.mark.parametrize(("status", "expected"), [
    (422, "Некорректный username канала"),
    (503, "RabbitMQ"),
    (502, "некорректный ответ смотрителя"),
    (500, "HTTP 500"),
])
async def test_join_reports_http_errors_and_keeps_bot_running(
    make_harness, backend, caplog, status, expected,
):
    backend.post_status = status
    backend.response = {"detail": "Некорректный username канала"}
    harness = make_harness(api_url=backend.url)
    await harness.feed("/join bad/channel")
    assert expected in harness.messages()[-1].text
    [submitted] = backend.submissions
    assert f"command_id={submitted['command_id']} name=join_channel: HTTP {status}" in caplog.text
    await harness.feed("/start")
    assert "TG Market" in harness.messages()[-1].text


@pytest.mark.parametrize("api_timeout", [False, True])
async def test_join_timeout_does_not_resubmit_or_claim_failure(
    make_harness, backend, caplog, api_timeout,
):
    if api_timeout:
        backend.post_status = 504
    else:
        backend.reply_ready.clear()
    harness = make_harness(api_url=backend.url, history_sync_timeout=0.1)
    await harness.feed("/join @market_test")
    text = harness.messages()[-1].text
    assert "Не удалось дождаться результата подписки" in text
    assert "могла выполниться" in text
    assert "Смотритель подписан" not in text
    [submitted] = backend.submissions
    assert f"command_id={submitted['command_id']} name=join_channel: таймаут" in caplog.text


async def test_join_waits_for_history_beyond_the_short_command_timeout(make_harness, backend):
    backend.reply_ready.clear()
    backend.response = {"status": "done", "result": {"joined": True, "channel": "@market_test"}}
    harness = make_harness(api_url=backend.url, command_timeout=0.01, history_sync_timeout=2)
    task = asyncio.create_task(harness.feed("/join @market_test"))
    try:
        await asyncio.wait_for(backend.received.wait(), timeout=1)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=0.05)
    finally:
        backend.reply_ready.set()
        await task
    assert "Смотритель подписан на канал" in harness.messages()[-1].text
