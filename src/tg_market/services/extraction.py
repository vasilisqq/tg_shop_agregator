from datetime import UTC, datetime, timedelta

from tg_market.config import Settings
from tg_market.db.database import Database
from tg_market.parsing.llm import ExtractionError, ExtractionResponse
from tg_market.repositories.extraction import ExtractionJob, ExtractionRepository
from tg_market.schemas.types import as_utc


class ExtractionService:
    """Лимиты API в памяти обработчика и короткие транзакции обработки."""

    def __init__(self, database: Database, settings: Settings, parser_key: str):
        self.database = database
        self.settings = settings
        self.parser_key = parser_key
        self._next_request_at = datetime.now(UTC)
        self._request_day = self._next_request_at.date()
        self._requests = 0

    async def configure(self) -> None:
        async with self.database.transaction() as session:
            await ExtractionRepository(session).configure(self.parser_key, datetime.now(UTC))

    async def claim(self, *, now: datetime | None = None) -> ExtractionJob | None:
        async with self.database.transaction() as session:
            now = as_utc(now or datetime.now(UTC))
            if self._request_day < now.date():
                self._request_day, self._requests = now.date(), 0
            if (
                self._requests >= self.settings.llm_daily_request_limit
                or self._next_request_at > now
            ):
                return None
            job = await ExtractionRepository(session).claim(
                parser_key=self.parser_key, model=self.settings.llm_model,
                now=now, debounce=self.settings.llm_debounce_seconds,
                lease_seconds=self.settings.llm_timeout + 10,
            )
            if job is not None:
                self._requests += 1
                self._next_request_at = now + timedelta(
                    seconds=60 / self.settings.llm_requests_per_minute,
                )
            return job

    async def complete(self, job: ExtractionJob, response: ExtractionResponse) -> bool:
        async with self.database.transaction() as session:
            return await ExtractionRepository(session).complete(job, response, datetime.now(UTC))

    async def fail(self, job: ExtractionJob, error: ExtractionError) -> None:
        now = datetime.now(UTC)
        if error.rate_limited:
            self._next_request_at = max(
                self._next_request_at, now + timedelta(seconds=error.retry_after),
            )
        async with self.database.transaction() as session:
            await ExtractionRepository(session).fail(job, error, now)

    async def release(self, job: ExtractionJob) -> None:
        async with self.database.transaction() as session:
            await ExtractionRepository(session).release(job, datetime.now(UTC))
