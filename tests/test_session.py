import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from filelock import FileLock

from worker.session import open_client


@pytest.mark.asyncio
@pytest.mark.parametrize("exists", [False, True])
async def test_unattended_worker_never_prompts_for_a_new_session(
    tmp_path, monkeypatch, exists
):
    path = tmp_path / "telegram" / "account.session"
    if exists:
        path.parent.mkdir()
        path.touch()
    settings = SimpleNamespace(
        session_path=path,
        TG_INTERACTIVE_LOGIN=False,
        TG_API_ID="123",
        TG_API_HASH="unused",
    )
    monkeypatch.setitem(
        sys.modules, "worker.config", SimpleNamespace(settings=settings)
    )
    client = SimpleNamespace(
        connect=AsyncMock(),
        start=AsyncMock(),
        disconnect=AsyncMock(),
        get_me=AsyncMock(return_value=None),
    )
    constructor = Mock(return_value=client)
    monkeypatch.setattr("worker.session.TelegramClient", constructor)
    with pytest.raises(ValueError, match="авторизуй"):
        async with open_client():
            pytest.fail("An unauthorized session cannot start a worker")
    client.start.assert_not_awaited()
    if exists:
        client.connect.assert_awaited_once()
        client.disconnect.assert_awaited_once()
        with FileLock(str(path) + ".lock", timeout=0):
            pass
    else:
        constructor.assert_not_called()
        assert not path.parent.exists()
