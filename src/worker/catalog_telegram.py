"""Build Telegram actions without forwarding a contact string or using it as a URL."""

import re
from dataclasses import dataclass
from urllib.parse import quote, unquote

from worker.schemas.catalog import PreviewAction

_USERNAME = r"[A-Za-z][A-Za-z0-9_]{3,31}"
# These are Telegram actions, not usernames (https://core.telegram.org/api/links).
_RESERVED = {
    "addemoji",
    "addlist",
    "addstickers",
    "addstyle",
    "addtheme",
    "auction",
    "auth",
    "boost",
    "call",
    "confirmphone",
    "contact",
    "giftcode",
    "invoice",
    "joinchat",
    "login",
    "nft",
    "premium",
    "proxy",
    "setlanguage",
    "share",
    "socks",
    "web",
}
_CONTACT_LINK = re.compile(
    rf"(?:https?://)?(?:t\.me|telegram\.me)/({_USERNAME})/?", re.IGNORECASE | re.ASCII
)
_SOURCE_LINK = re.compile(
    rf"https://t\.me/(?:(?P<username>{_USERNAME})|c/[1-9][0-9]{{0,18}})/[1-9][0-9]{{0,9}}"
)
_DRAFT_LINK = re.compile(rf"https://t\.me/({_USERNAME})\?text=([A-Za-z0-9%_.~-]+)")
_DRAFT_PREFIX = "Здравствуйте! Объявление ещё актуально?\n"
_MARKED_CHANNEL_OFFSET = 10**12  # Telegram peer ID = -(10**12 + MTProto channel ID).


def _username(value: str) -> str | None:
    if re.fullmatch(_USERNAME, value) and value.lower() not in _RESERVED:
        return value
    return None


def _source_link(
    peer_id: int, channel: str, message_id: int | None, *, public_only: bool
) -> str | None:
    if message_id is None or not 0 < message_id <= 2**31 - 1:
        return None
    if username := _username(channel.removeprefix("@")):
        return f"https://t.me/{username}/{message_id}"
    if not public_only and peer_id < -_MARKED_CHANNEL_OFFSET:
        return f"https://t.me/c/{-peer_id - _MARKED_CHANNEL_OFFSET}/{message_id}"
    return None


def _seller_link(username: str, source: str) -> str:
    return f"https://t.me/{username}?text={quote(_DRAFT_PREFIX + source, safe='')}"


@dataclass(frozen=True, slots=True)
class TelegramActions:
    channel: str | None
    seller: str | None

    @classmethod
    def from_listing(
        cls,
        *,
        peer_id: int,
        channel: str,
        message_id: int | None,
        contact: str | None,
        public_only: bool = False,
    ) -> "TelegramActions":
        source = _source_link(peer_id, channel, message_id, public_only=public_only)
        seller = None
        if source and contact:
            contact = contact.strip()
            if contact.startswith("@"):
                username = _username(contact[1:])
            else:
                match = _CONTACT_LINK.fullmatch(contact)
                username = _username(match[1]) if match else None
            if username:
                seller = _seller_link(username, source)
        return cls(channel=source, seller=seller)


def _valid_source(url: str, *, public_only: bool) -> bool:
    match = _SOURCE_LINK.fullmatch(url)
    if match is None:
        return False
    username = match["username"]
    return not public_only if username is None else _username(username) is not None


def valid_telegram_redirect(
    url: str, action: PreviewAction, *, public_only: bool = False
) -> bool:
    # The panel must not turn arbitrary upstream Location headers into redirects.
    if len(url) > 1024:
        return False
    if action == "channel":
        return _valid_source(url, public_only=public_only)
    if (match := _DRAFT_LINK.fullmatch(url)) and (username := _username(match[1])):
        draft = unquote(match[2])
        source = draft.removeprefix(_DRAFT_PREFIX)
        return (
            _valid_source(source, public_only=public_only)
            and _seller_link(username, source) == url
        )
    return False
