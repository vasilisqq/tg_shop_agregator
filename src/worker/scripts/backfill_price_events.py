import argparse
from functools import partial
from time import perf_counter

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from worker.database.models import Channel, Message, Publication
from worker.observability import (
    EventLogger,
    elapsed_ms,
    log_context,
    request_id,
    run_cli,
)
from worker.repositories.price_event_repo import PriceEventRepository
from worker.services.pricing import analyze_pricing

log = EventLogger(__name__)


async def backfill(channel_id: int, limit: int) -> int:
    started = perf_counter()
    with log_context(
        channel_id=channel_id,
        request_id=request_id(),
        source="backfill",
        db_operation="pricing.backfill",
    ):
        log.info("pricing.backfill", outcome="started", limit=limit)
        try:
            processed = await _backfill(channel_id, limit)
        except Exception as error:
            log.error(
                "pricing.backfill",
                outcome="failed",
                error_type=type(error).__name__,
                elapsed_ms=elapsed_ms(started),
            )
            raise
        log.info(
            "pricing.backfill",
            outcome="completed",
            processed=processed,
            reason="limit_reached"
            if processed == limit
            else "no_more_eligible_sources",
            elapsed_ms=elapsed_ms(started),
        )
        return processed


async def _backfill(channel_id: int, limit: int) -> int:
    from worker.db import get_db

    processed = 0
    for _ in range(limit):
        # Commit each source separately so already saved paid work isn't repeated.
        async with get_db() as db:
            row = (
                await db.execute(
                    select(Publication, Channel)
                    .join(Channel, Channel.id == Publication.channel_id)
                    .where(
                        Publication.channel_id == channel_id,
                        Publication.pricing_checked.is_(False),
                        Publication.text_type.in_(("price", "sale")),
                        Publication.first_message_id.is_not(None),
                        Publication.messages.any(Message.deleted.is_(False)),
                        ~Publication.posts.any(),
                    )
                    .options(selectinload(Publication.messages))
                    .order_by(Publication.first_message_id)
                    .limit(1)
                )
            ).one_or_none()
            if row is None:
                break
            publication, channel = row
            first_id = publication.first_message_id
            kind = publication.text_type
            assert first_id is not None and kind in ("price", "sale")
            messages = [m for m in publication.messages if not m.deleted]
            text = "\n".join(m.text for m in messages if m.text and m.text.strip())
            result = "no_text"
            with log_context(message_id=first_id, publication_id=publication.id):
                log.debug(
                    "pricing.backfill_source", outcome="checking", source_kind=kind
                )
                if text:
                    analysis = await analyze_pricing(
                        text,
                        kind,
                        channel,
                        first_id,
                        publication.published_at,
                        reply_ids={
                            m.reply_to_message_id
                            for m in messages
                            if m.reply_to_message_id is not None
                        },
                        external_reply=any(m.external_reply for m in messages),
                    )
                    if analysis.event is not None:
                        await PriceEventRepository(db).replace(
                            publication.id, channel_id, analysis.event, text
                        )
                        result = "event"
                    else:
                        result = "no_eligible_event"
                # A legitimately empty result is still a completed check.
                publication.pricing_checked = True
                log.debug("pricing.backfill_source", outcome="staged", result=result)
        processed += 1
        log.info(
            "pricing.backfill_source",
            outcome="committed",
            message_id=first_id,
            publication_id=publication.id,
            result=result,
        )
    return processed


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Разобрать уже сохранённые ценовые посты. Останови воркер перед запуском."
    )
    parser.add_argument("--channel-id", required=True, type=int)
    parser.add_argument(
        "--limit", required=True, type=int, help="От 1 до 100 публикаций за запуск"
    )
    args = parser.parse_args()
    if not 1 <= args.limit <= 100:
        parser.error("--limit должен быть от 1 до 100")
    run_cli("backfill", partial(backfill, args.channel_id, args.limit))


if __name__ == "__main__":
    main()
