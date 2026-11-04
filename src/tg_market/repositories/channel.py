from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.db.models import Channel
from tg_market.repositories._sql import insert


class ChannelRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def upsert(self, channel_id: int, title: str, username: str | None) -> None:
        # Повторная регистрация обновляет метаданные, сохраняя границу синхронизации.
        stmt = insert(self.session, Channel).values(id=channel_id, title=title, username=username)
        await self.session.execute(stmt.on_conflict_do_update(
            index_elements=[Channel.id], set_={"title": title, "username": username},
        ))

    async def get(self, channel_id: int, *, for_update: bool = False) -> Channel | None:
        return await self.session.get(Channel, channel_id, with_for_update=for_update)

    async def list_ids(self) -> list[int]:
        return list(await self.session.scalars(select(Channel.id).order_by(Channel.id)))
