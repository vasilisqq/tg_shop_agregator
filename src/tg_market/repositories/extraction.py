import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tg_market.db.models import Message, Post, PostMessage
from tg_market.parsing.llm import ExtractionError, ExtractionResponse
from tg_market.schemas.product import ExtractionState
from tg_market.schemas.types import as_utc


@dataclass(frozen=True)
class ExtractionJob:
    post_id: UUID
    token: UUID
    source_hash: str
    text: str


class ExtractionRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _pending(source_hash: str, now: datetime, *, skipped: bool = False) -> dict:
        return {"processing": ExtractionState(
            status="skipped" if skipped else "pending", source_hash=source_hash, available_at=now,
        ).model_dump(mode="json")}

    async def refresh(
        self, post: Post, text: str, now: datetime, *, force: bool = False,
    ) -> None:
        """Той же транзакцией отозвать JSON товара при изменении исходных сообщений."""
        source_hash = hashlib.sha256(text.encode()).hexdigest()
        previous = (post.data or {}).get("processing", {})
        skipped = bool(
            post.deleted or post.is_container or not text.strip()
            or "unresolved_split" in (post.split_issues or [])
        )
        if force or previous.get("source_hash") != source_hash or (
            (previous.get("status") == "skipped") != skipped
        ):
            post.data = self._pending(source_hash, now, skipped=skipped)
            await self.session.flush()

    async def configure(self, parser_key: str, now: datetime) -> None:
        state = Post.data["processing"]
        rows = await self.session.scalars(select(Post).where(
            state["parser_key"].as_string().is_not(None),
            state["parser_key"].as_string() != parser_key,
            state["status"].as_string() != "skipped",
        ).with_for_update())
        for row in rows:
            row.data = self._pending(row.data["processing"]["source_hash"], now)

    async def claim(
        self, *, parser_key: str, model: str, now: datetime, debounce: float,
        lease_seconds: float,
    ) -> ExtractionJob | None:
        state = Post.data["processing"]
        available = state["available_at"].as_string()
        query = select(Post).where(
            Post.deleted.is_(False), Post.is_container.is_(False),
            or_(
                and_(
                    state["status"].as_string() == "pending",
                    available <= as_utc(now - timedelta(seconds=debounce)).isoformat(
                        timespec="microseconds",
                    ),
                ),
                and_(
                    state["status"].as_string() == "processing",
                    available <= as_utc(now).isoformat(timespec="microseconds"),
                ),
            ),
        ).order_by(Post.last_update.desc(), available, Post.id).limit(1)
        row = await self.session.scalar(query.with_for_update(of=Post, skip_locked=True))
        if row is None:
            return None
        if row.parent_id is not None:
            text = row.item["text"]
        else:
            texts = await self.session.scalars(select(Message.text).join(PostMessage).where(
                PostMessage.post_id == row.id, Message.deleted.is_(False),
            ).order_by(Message.message_id))
            text = "\n\n".join(value for value in texts if value)
        if not text.strip():
            await self.refresh(row, text, now, force=True)
            return None
        previous = ExtractionState.model_validate(row.data["processing"])
        claimed = previous.model_copy(update={
            "status": "processing", "lease_token": uuid4(),
            "available_at": now + timedelta(seconds=lease_seconds),
            "attempts": previous.attempts + 1, "parser_key": parser_key, "model": model,
            "source_hash": hashlib.sha256(text.encode()).hexdigest(), "error": None,
        })
        row.data = {"processing": claimed.model_dump(mode="json")}
        return ExtractionJob(row.id, claimed.lease_token, claimed.source_hash, text)

    async def _owned(self, job: ExtractionJob) -> Post | None:
        state = Post.data["processing"]
        return await self.session.scalar(select(Post).where(
            Post.id == job.post_id,
            state["lease_token"].as_string() == str(job.token),
            state["source_hash"].as_string() == job.source_hash,
        ).with_for_update())

    async def complete(
        self, job: ExtractionJob, response: ExtractionResponse, now: datetime,
    ) -> bool:
        row = await self._owned(job)
        if row is None:
            return False
        state = ExtractionState.model_validate(row.data["processing"]).model_copy(update={
            "status": "done", "model": response.model, "error": None,
            "lease_token": None, "available_at": now,
        })
        row.data = {**response.result.model_dump(mode="json"), "processing": state.model_dump(
            mode="json",
        )}
        return True

    async def fail(self, job: ExtractionJob, error: ExtractionError, now: datetime) -> None:
        row = await self._owned(job)
        if row is None:
            return
        state = ExtractionState.model_validate(row.data["processing"])
        attempts = state.attempts
        if error.rate_limited or error.configuration:
            attempts -= 1
            retry = True
        else:
            limit = 2 if error.code == "invalid_output" else 3
            retry = error.retryable and attempts < limit
        failed = state.model_copy(update={
            "status": "pending" if retry else "failed", "attempts": attempts,
            "error": error.code, "lease_token": None,
            "available_at": now + timedelta(seconds=max(
                error.retry_after, min(300, 5 * 2 ** min(attempts, 6)),
            )),
        })
        row.data = {"processing": failed.model_dump(mode="json")}

    async def release(self, job: ExtractionJob, now: datetime) -> None:
        row = await self._owned(job)
        if row is None:
            return
        state = ExtractionState.model_validate(row.data["processing"])
        released = state.model_copy(update={
            "status": "pending", "lease_token": None, "available_at": now,
            "attempts": state.attempts - 1,
        })
        row.data = {"processing": released.model_dump(mode="json")}
