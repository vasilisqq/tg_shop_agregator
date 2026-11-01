from urllib.parse import parse_qs, urlsplit

import pytest
from aiogram.methods import CopyMessage, SendMessage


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


async def test_bot_works_before_mini_app_and_feedback_are_configured(make_harness):
    harness = make_harness(mini_app_url=None, admin_chat_id=None)
    await harness.feed("/start")
    assert harness.messages()[-1].reply_markup is None
    assert "пока не подключена" in harness.messages()[-1].text
    await harness.feed("/help")
    assert "/feedback" in harness.messages()[-1].text
    await harness.feed("/feedback Мой вопрос")
    assert "пока не настроен" in harness.messages()[-1].text
    assert not harness.copies()
    await harness.feed("/id")
    assert "Telegram ID: 42" in harness.messages()[-1].text


async def test_feedback_uses_product_context_and_confirms_after_delivery(make_harness):
    harness = make_harness()
    await harness.feed("/start p_coat")
    original = await harness.feed("/feedback Есть ошибка в цене")
    header = harness.messages(900)[-1]
    copied = harness.copies()[-1]
    assert "Товар: p_coat" in header.text
    assert "Telegram ID: 42" in header.text
    assert "&lt;Tester &amp; friend&gt;" in header.text
    assert copied.chat_id == 900
    assert copied.from_chat_id == 42
    assert copied.message_id == original.message_id
    assert copied.reply_parameters is not None
    confirmation = harness.messages()[-1]
    assert "передано администратору" in confirmation.text
    assert harness.session.calls.index(copied) < harness.session.calls.index(confirmation)
    await harness.feed("Это уже обычное сообщение")
    assert len(harness.copies()) == 1


async def test_feedback_prompt_accepts_full_length_message(make_harness):
    harness = make_harness()
    await harness.feed("/feedback p_jacket")
    assert not harness.messages(900)
    assert "текстовым сообщением" in harness.messages()[-1].text
    original = await harness.feed("а" * 4096)
    assert "Товар: p_jacket" in harness.messages(900)[-1].text
    assert harness.copies()[-1].message_id == original.message_id
    assert "передано администратору" in harness.messages()[-1].text


async def test_feedback_can_override_product_context(make_harness):
    harness = make_harness()
    await harness.feed("/start p_old")
    await harness.feed("/feedback p_new Вопрос о другом товаре")
    header = harness.messages(900)[-1].text
    assert "Товар: p_new" in header
    assert "p_old" not in header


async def test_product_context_is_private_to_each_user(make_harness):
    harness = make_harness()
    await harness.feed("/start p_private", user_id=42)
    await harness.feed("/feedback Вопрос", user_id=43)
    assert "p_private" not in harness.messages(900)[-1].text
    await harness.feed("/catalog", user_id=42)
    await harness.feed("/feedback Ещё вопрос", user_id=42)
    assert "p_private" not in harness.messages(900)[-1].text


@pytest.mark.parametrize("failed_method", [SendMessage, CopyMessage])
async def test_failed_delivery_is_not_confirmed_and_can_be_retried(make_harness, failed_method):
    harness = make_harness()
    harness.session.fail_next = failed_method
    await harness.feed("/feedback Моё обращение")
    assert "Не удалось передать" in harness.messages()[-1].text
    assert not any("передано администратору" in message.text for message in harness.messages())
    await harness.feed("Повтор обращения")
    assert "передано администратору" in harness.messages()[-1].text


@pytest.mark.parametrize("cancel_command", ["/cancel", "/start", "/catalog"])
async def test_commands_and_cancel_are_not_forwarded(make_harness, cancel_command):
    harness = make_harness()
    await harness.feed("/feedback")
    await harness.feed("/help")
    await harness.feed("/id")
    await harness.feed("/unknown")
    assert not harness.messages(900)
    await harness.feed(cancel_command)
    await harness.feed("Обычное сообщение")
    assert not harness.messages(900)
    assert not harness.copies()


async def test_feedback_requires_text_and_keeps_waiting_after_attachment(make_harness):
    harness = make_harness()
    await harness.feed("/feedback")
    await harness.feed(None)
    assert "текстом" in harness.messages()[-1].text
    assert not harness.copies()
    await harness.feed("Текст обращения")
    assert len(harness.copies()) == 1


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
async def test_bot_does_not_handle_group_conversations(make_harness, chat_type):
    harness = make_harness()
    await harness.feed("/start", chat_type=chat_type)
    await harness.feed("/feedback Личное обращение", chat_type=chat_type)
    await harness.feed("Сообщение группы", chat_type=chat_type)
    assert not harness.session.calls
