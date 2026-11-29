from asyncio import CancelledError
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from time import perf_counter

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from worker.observability import EventLogger, elapsed_ms
from worker.settings import DatabaseSettings

log = EventLogger(__name__)


class Base(DeclarativeBase):
    """Базовый класс для всех ORM моделей"""


# Even if someone enables SQLAlchemy logging separately, don't print bound values.
engine = create_async_engine(
    DatabaseSettings.from_env().database_url, future=True, hide_parameters=True
)

AsyncSessionLocal = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)


@asynccontextmanager
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        started = perf_counter()
        phase = "work"
        try:
            yield session
            phase = "commit"
            await session.commit()
        except (Exception, CancelledError) as error:
            if phase == "commit":
                # Losing the connection/being cancelled during COMMIT isn't proof it failed.
                log.warning(
                    "db.transaction",
                    outcome="commit_not_confirmed",
                    error_type=type(error).__name__,
                    elapsed_ms=elapsed_ms(started),
                )
            try:
                await session.rollback()
            except Exception as rollback_error:  # noqa: BLE001 - preserve the original failure
                log.error(
                    "db.transaction",
                    outcome="rollback_failed",
                    phase=phase,
                    error_type=type(rollback_error).__name__,
                )
            else:
                log.debug(
                    "db.transaction",
                    outcome="rolled_back",
                    phase=phase,
                    error_type=type(error).__name__,
                    elapsed_ms=elapsed_ms(started),
                )
            raise
        else:
            log.debug(
                "db.transaction", outcome="committed", elapsed_ms=elapsed_ms(started)
            )
