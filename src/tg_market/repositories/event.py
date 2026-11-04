from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.db.models import Event
from tg_market.repositories._sql import insert


class EventRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def add_if_new(self, event: Event) -> bool:
        """Добавить событие единожды по ключу БД; True означает новую запись."""
        stmt = insert(self.session, Event).values(
            id=event.id, channel_id=event.channel_id, message_id=event.message_id,
            kind=event.kind, origin=event.origin, received_at=event.received_at,
            pts=event.pts, applied=event.applied, reason=event.reason,
            payload=event.payload, raw=event.raw,
        ).on_conflict_do_nothing(index_elements=[Event.id]).returning(Event.id)
        return await self.session.scalar(stmt) is not None
