from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.db.models import Event
from tg_market.repositories._sql import insert


class EventRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def add_if_new(self, event: Event) -> bool:
        stmt = insert(self.session, Event).values(
            id=event.id, channel_id=event.channel_id, message_id=event.message_id,
            kind=event.kind, origin=event.origin, received_at=event.received_at,
            pts=event.pts, applied=event.applied, reason=event.reason,
            payload=event.payload, raw=event.raw,
        ).on_conflict_do_nothing(index_elements=[Event.id]).returning(Event.id)
        return await self.session.scalar(stmt) is not None

    async def record_result(self, event_id: str, *, applied: bool, reason: str) -> None:
        await self.session.execute(update(Event).where(Event.id == event_id).values(
            applied=applied, reason=reason,
        ))
