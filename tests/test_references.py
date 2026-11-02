from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import errors, functions, types

from tg_market.telegram.references import parse_channel_reference, resolve_channel


@pytest.mark.parametrize(
    ("value", "kind", "expected"),
    [
        (" @market_test ", "username", "market_test"),
        ("market_test", "username", "market_test"),
        ("https://t.me/market_test", "username", "market_test"),
        ("t.me/market_test/15?single", "username", "market_test"),
        ("https://t.me/s/market_test/15", "username", "market_test"),
        ("https://telegram.me/market_test", "username", "market_test"),
        ("1234567890", "id", 1234567890),
        ("-1001234567890", "id", 1234567890),
        ("https://t.me/c/1234567890/15", "id", 1234567890),
        ("https://t.me/+Abc_123-xyz", "invite", "Abc_123-xyz"),
        ("t.me/joinchat/Abc_123-xyz", "invite", "Abc_123-xyz"),
    ],
)
def test_channel_reference(value, kind, expected):
    result = parse_channel_reference(value)
    assert (result.kind, result.value) == (kind, expected)


@pytest.mark.parametrize(
    "value",
    [
        None, 123, [], {}, "   ", "", "0", "-1234567890", "@user name",
        "https://example.com/market_test",
        "https://t.me/share/url?url=example.com", "https://t.me/market_test/not-a-post",
        "https://t.me/c/0/15", "https://t.me/c/1234567890/bad", "https://t.me/+",
    ],
)
def test_reject_non_channel_references(value):
    with pytest.raises(ValueError):
        parse_channel_reference(value)


async def test_numeric_id_populates_entity_from_dialogs(channel):
    async def dialogs():
        yield SimpleNamespace(entity=channel)

    client = AsyncMock()
    client.get_entity.side_effect = ValueError("No access hash in session")
    client.iter_dialogs = dialogs
    assert await resolve_channel(client, "-1001234567890") is channel


@pytest.mark.parametrize("join", [False, True])
async def test_live_membership_requires_explicit_join(channel, join):
    client = AsyncMock()
    client.get_entity.return_value = channel
    client.side_effect = [errors.UserNotParticipantError(request=None), None]
    if join:
        assert await resolve_channel(client, "@market_test", live=True, join=True) is channel
        assert isinstance(client.call_args.args[0], functions.channels.JoinChannelRequest)
    else:
        with pytest.raises(ValueError, match="подписан"):
            await resolve_channel(client, "@market_test", live=True)
        assert client.call_count == 1


async def test_group_invite_is_not_joined():
    client = AsyncMock(return_value=types.ChatInvite(
        title="Группа", photo=types.PhotoEmpty(1), participants_count=2, color=0, megagroup=True
    ))
    with pytest.raises(ValueError, match="вещательный"):
        await resolve_channel(client, "https://t.me/+invite", join=True)
    assert client.call_count == 1


async def test_existing_invite(channel):
    client = AsyncMock(return_value=types.ChatInviteAlready(channel))
    assert await resolve_channel(client, "https://t.me/+invite") is channel


async def test_user_is_not_a_channel():
    client = AsyncMock()
    client.get_entity.return_value = types.User(id=123)
    with pytest.raises(ValueError, match="не вещательный"):
        await resolve_channel(client, "@username")
