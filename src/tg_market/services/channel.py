from datetime import UTC, datetime

from tg_market.db.database import Database
from tg_market.db.models import Channel
from tg_market.repositories import ChannelRepository


class ChannelService:
    """Хранить реестр каналов, их метаданные и границу успешной синхронизации в БД."""

    def __init__(self, database: Database):
        self.database = database

    async def register(self, channel_id: int, title: str, username: str | None) -> None:
        async with self.database.transaction() as session:
            await ChannelRepository(session).upsert(channel_id, title, username)

    async def get(self, channel_id: int) -> Channel | None:
        async with self.database.session() as session:
            return await ChannelRepository(session).get(channel_id)

    async def list_ids(self) -> list[int]:
        async with self.database.session() as session:
            return await ChannelRepository(session).list_ids()

    async def watermark(self, channel_id: int) -> int | None:
        channel = await self.get(channel_id)
        return channel.high_watermark if channel is not None else None

    async def mark_synced(self, channel_id: int, watermark: int) -> None:
        async with self.database.transaction() as session:
            channel = await ChannelRepository(session).get(channel_id, for_update=True)
            if channel is None:
                raise ValueError(f"Канал {channel_id} ещё не зарегистрирован")
            # Удаление последних сообщений в Telegram не должно сдвигать границу назад.
            channel.high_watermark = max(channel.high_watermark or 0, watermark)
            channel.synced_at = datetime.now(UTC)
