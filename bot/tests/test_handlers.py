from urllib.parse import parse_qs, urlsplit

import pytest


@pytest.mark.parametrize(("argument", "expected_context"), [
    ("p_jacket-42", "p_jacket-42"),
    ("admin", None),
    ("p_" + "x" * 63, None),
])
async def test_start_routes_to_product_or_catalog(make_harness, argument, expected_context):
    harness = make_harness(
        mini_app_url="https://mini.example/catalog?lang=ru&tgWebAppStartParam=p_old#home",
    )
    await harness.feed(f"/start {argument}")
    button = harness.messages()[-1].reply_markup.inline_keyboard[0][0]
    url = urlsplit(button.web_app.url)
    assert url.scheme == "https"
    assert url.path == "/catalog"
    assert url.fragment == "home"
    query = parse_qs(url.query)
    assert query["lang"] == ["ru"]
    assert query.get("tgWebAppStartParam") == ([expected_context] if expected_context else None)


async def test_bot_works_before_mini_app_is_configured(make_harness):
    harness = make_harness(mini_app_url=None)
    await harness.feed("/start")
    assert harness.messages()[-1].reply_markup is None
    assert "пока не подключена" in harness.messages()[-1].text
    assert "/ping" in harness.messages()[-1].text
    await harness.feed("/unknown")
    assert "/start" in harness.messages()[-1].text
    assert "/join" in harness.messages()[-1].text


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
async def test_bot_does_not_handle_group_conversations(make_harness, chat_type):
    harness = make_harness()
    await harness.feed("/start", chat_type=chat_type)
    await harness.feed("/ping", chat_type=chat_type)
    await harness.feed("/join @market_test", chat_type=chat_type)
    await harness.feed("Сообщение группы", chat_type=chat_type)
    assert not harness.session.calls
