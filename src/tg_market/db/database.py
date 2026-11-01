import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tg_market.config import settings


class Database:
    """Connection pool and session/transaction lifecycle for one application process."""

    def __init__(self):
        self.engine = create_async_engine(settings.database_url.get_secret_value())

        self._sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        # Shared by all services using this database, including SQLite writers.
        # self._write_lock = asyncio.Lock()

    def session(self) -> AsyncSession:
        return self._sessions()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        """Commit the whole operation on success; roll it back on failure/cancellation."""
        async with self._sessions.begin() as session:
            yield session

    async def close(self) -> None:
        await self.engine.dispose()

db = Database()
