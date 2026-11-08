import asyncio
import logging

from tg_market.config import Settings
from tg_market.db.database import Database
from tg_market.parsing.llm import ExtractionError, ProductExtractor
from tg_market.services.extraction import ExtractionService

logger = logging.getLogger(__name__)


class ExtractionWorker:
    """Фоновый разбор сохранённых текстов с ограничением квоты и повторов API."""

    def __init__(self, database: Database, extractor: ProductExtractor, settings: Settings):
        self.extractor = extractor
        self.settings = settings
        self.service = ExtractionService(database, settings, extractor.parser_key)
        self.paused = False

    async def process_next(self) -> bool:
        job = await self.service.claim()
        if job is None:
            return False
        try:
            response = await self.extractor.extract(job.text)
        except asyncio.CancelledError:
            await self.service.release(job)
            raise
        except ExtractionError as exc:
            await self.service.fail(job, exc)
            logger.warning("Разбор текста post=%s: %s", job.post_id, exc)
            if exc.configuration:
                self.paused = True
                logger.error("Разбор приостановлен: проверь TG_LLM_* и перезапусти смотрителя")
        else:
            applied = await self.service.complete(job, response)
            logger.info(
                "Разбор текста post=%s: %s, model=%s, tokens=%s/%s",
                job.post_id, "done" if applied else "superseded", response.model,
                response.input_tokens, response.output_tokens,
            )
        return True

    async def run(self) -> None:
        await self.service.configure()
        logger.info(
            "Разбор товаров включён: model=%s, до %s запросов/сутки",
            self.settings.llm_model, self.settings.llm_daily_request_limit,
        )
        while True:
            if self.paused:
                await asyncio.Future()
            if not await self.process_next():
                await asyncio.sleep(self.settings.llm_poll_interval)
