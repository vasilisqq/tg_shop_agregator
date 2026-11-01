import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from aiohttp import web


@pytest.fixture
async def backend(unused_tcp_port):
    state = SimpleNamespace(
        submissions=[], post_status=200, reply_ready=asyncio.Event(),
        response={"status": "done", "result": {"pong": True, "telegram_connected": True}},
        url=f"http://127.0.0.1:{unused_tcp_port}",
    )
    state.reply_ready.set()

    async def submit(request):
        message = await request.json()
        state.submissions.append(message)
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
    await harness.feed("/help")
    assert "/ping" in harness.messages()[-1].text


async def test_result_for_another_command_is_not_used(make_harness, backend):
    backend.response["command_id"] = str(uuid4())
    harness = make_harness(api_url=backend.url)
    await harness.feed("/ping")
    assert "некорректный ответ" in harness.messages()[-1].text


async def test_ping_is_not_forwarded_as_feedback(make_harness, backend):
    harness = make_harness(api_url=backend.url)
    await harness.feed("/feedback")
    await harness.feed("/ping")
    assert not harness.copies()
    assert not harness.messages(900)
    await harness.feed("Мой вопрос")
    assert len(harness.copies()) == 1
