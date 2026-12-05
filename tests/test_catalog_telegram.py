from urllib.parse import parse_qs, urlsplit

import pytest

from worker.catalog_telegram import TelegramActions, valid_telegram_redirect


@pytest.mark.parametrize(
    "contact", ["@seller_demo", " https://t.me/seller_demo/ ", "t.me/seller_demo"]
)
def test_private_channel_source_link_and_draft_are_normalized(contact):
    actions = TelegramActions.from_listing(
        peer_id=-1000000008248,
        channel="https://t.me/+private_invite",
        message_id=17,
        contact=contact,
    )
    source = "https://t.me/c/8248/17"
    assert actions.channel == source
    assert actions.seller is not None
    parts = urlsplit(actions.seller)
    assert parts.netloc == "t.me" and parts.path == "/seller_demo"
    assert parse_qs(parts.query)["text"][0].endswith(f"\n{source}")
    assert valid_telegram_redirect(actions.channel, "channel")
    assert valid_telegram_redirect(actions.seller, "seller")
    assert not valid_telegram_redirect(actions.channel, "channel", public_only=True)
    assert not valid_telegram_redirect(actions.seller, "seller", public_only=True)


@pytest.mark.parametrize(
    "contact",
    [
        "@seller_demo @other_demo",
        "+1 234 567 8901",
        "https://other.invalid/seller_demo",
        "https://t.me@other.invalid/seller_demo",
        "https://t.me/seller_demo?start=other",
        "https://t.me/+private_invite",
        "https://t.me/joinchat",
        "https://t.me/%73eller_demo",
        "@seller_demo\nmessage",
    ],
)
def test_unknown_or_ambiguous_contacts_never_become_buttons(contact):
    actions = TelegramActions.from_listing(
        peer_id=-1000000000018, channel="@test_shop", message_id=10, contact=contact
    )
    assert actions.channel == "https://t.me/test_shop/10"
    assert actions.seller is None


def test_redirect_requires_a_telegram_post_and_the_expected_draft():
    assert not valid_telegram_redirect("https://t.me/share/17", "channel")
    assert not valid_telegram_redirect(
        "https://t.me/test_shop/17?text=other", "channel"
    )
    assert not valid_telegram_redirect(
        "https://t.me/seller_demo?text=bad%0D%0A", "seller"
    )
    assert not valid_telegram_redirect(
        "https://t.me/seller_demo?text=https%3A%2F%2Ft.me%2Ftest_shop%2F17", "seller"
    )
    assert TelegramActions.from_listing(
        peer_id=-1000000000018,
        channel="test_shop",
        message_id=None,
        contact="@seller_demo",
    ) == TelegramActions(channel=None, seller=None)
