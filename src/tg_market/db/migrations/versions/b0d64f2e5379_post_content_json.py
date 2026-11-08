"""Move extracted product fields into telegram_posts.data and derive source text.

Revision ID: b0d64f2e5379
Revises: a9c53e1d4268
"""

import hashlib
from datetime import UTC, datetime
from itertools import groupby
from uuid import UUID

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b0d64f2e5379"
down_revision = "a9c53e1d4268"
branch_labels = None
depends_on = None


def _json():
    return sa.JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


def _utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _sources(connection, posts):
    messages = sa.table(
        "telegram_messages", sa.column("channel_id"), sa.column("message_id"),
        sa.column("text"), sa.column("deleted"),
    )
    links = sa.table(
        "telegram_post_messages", sa.column("channel_id"), sa.column("message_id"),
        sa.column("post_id"),
    )
    query = sa.select(
        posts.c.id, posts.c.text, messages.c.text.label("source_text"), messages.c.deleted,
    ).select_from(posts.outerjoin(links, links.c.post_id == posts.c.id).outerjoin(
        messages, sa.and_(
            messages.c.channel_id == links.c.channel_id,
            messages.c.message_id == links.c.message_id,
        ),
    )).order_by(posts.c.id, links.c.message_id)
    for post_id, members in groupby(connection.execute(query), key=lambda row: row.id):
        rows = list(members)
        source = "\n\n".join(row.source_text for row in rows if not row.deleted and row.source_text)
        yield post_id, rows[0].text, source


def upgrade():
    connection = op.get_bind()
    posts = sa.Table("telegram_posts", sa.MetaData(), autoload_with=connection)
    # Проверяем восстановимость текста до удаления колонок и таблицы.
    for post_id, previous, source in _sources(connection, posts):
        if previous != source:
            raise RuntimeError(f"Cannot reconstruct telegram_posts.text from messages: {post_id}")

    op.add_column("telegram_posts", sa.Column("data", _json(), nullable=True))
    metadata = sa.MetaData()
    posts = sa.Table("telegram_posts", metadata, autoload_with=connection)
    extractions = sa.Table("post_extractions", metadata, autoload_with=connection)
    query = sa.select(posts.c.id, posts.c.text, posts.c.deleted, extractions).select_from(
        posts.outerjoin(extractions, extractions.c.post_id == posts.c.id),
    ).order_by(posts.c.id)
    now = datetime.now(UTC)
    statement = posts.update().where(posts.c.id == sa.bindparam("target_id")).values(
        data=sa.bindparam("payload"),
    )
    for batch in connection.execute(query).mappings().partitions(500):
        values = []
        for row in batch:
            source_hash = hashlib.sha256(row["text"].encode()).hexdigest()
            current = row["source_hash"] == source_hash
            status = row["status"] if current else "pending"
            attempts = row["attempts"] if current else 0
            available = _utc(row["available_at"]) if current else now
            error = row["error"] if current else None
            if row["deleted"] or not row["text"].strip():
                status, attempts, error = "skipped", 0, None
            elif status == "processing":
                status, attempts, available, error = "pending", max(0, attempts - 1), now, None
            data = dict(row["result"]) if status == "done" else {}
            data["processing"] = {
                "status": status, "source_hash": source_hash,
                "available_at": available.isoformat(timespec="microseconds"),
                "attempts": attempts, "parser_key": row["parser_key"] if current else None,
                "model": row["model"] if current else None, "error": error, "lease_token": None,
            }
            values.append({"target_id": row["id"], "payload": data})
        connection.execute(statement, values)
    op.drop_table("post_extractions")
    with op.batch_alter_table("telegram_posts") as batch:
        batch.drop_column("text")
        batch.alter_column("data", existing_type=_json(), nullable=False)


def downgrade():
    op.add_column("telegram_posts", sa.Column("text", sa.Text(), nullable=True))
    connection = op.get_bind()
    posts = sa.Table("telegram_posts", sa.MetaData(), autoload_with=connection)
    for post_id, _, source in _sources(connection, posts):
        connection.execute(posts.update().where(posts.c.id == post_id).values(text=source))

    extractions = op.create_table(
        "post_extractions",
        sa.Column("post_id", sa.Uuid(), primary_key=True),
        sa.Column("source_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_token", sa.Uuid(), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("parser_key", sa.String(64), nullable=True),
        sa.Column("model", sa.String(200), nullable=True),
        sa.Column("prompt_version", sa.String(32), nullable=True),
        sa.Column("result", _json(), nullable=True),
        sa.Column("error", sa.String(64), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["post_id"], ["telegram_posts.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'done', 'failed', 'skipped')",
            name="ck_post_extractions_status",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_post_extractions_attempts"),
        sa.CheckConstraint(
            "(status = 'processing' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) "
            "OR (status != 'processing' AND lease_token IS NULL AND lease_until IS NULL)",
            name="ck_post_extractions_lease",
        ),
        sa.CheckConstraint(
            "(status = 'done' AND result IS NOT NULL) OR (status != 'done' AND result IS NULL)",
            name="ck_post_extractions_result",
        ),
    )
    op.create_index("ix_post_extractions_pending", "post_extractions", ["status", "available_at"])
    for batch in connection.execute(sa.select(posts)).mappings().partitions(500):
        values = []
        for row in batch:
            data = row["data"]
            state = data["processing"]
            available = _utc(datetime.fromisoformat(state["available_at"]))
            status, attempts = state["status"], state["attempts"]
            if status == "processing":
                status, attempts = "pending", max(0, attempts - 1)
                available = datetime.now(UTC)
            values.append({
                "post_id": UUID(str(row["id"])),
                "source_hash": state["source_hash"], "status": status,
                "requested_at": available, "available_at": available, "attempts": attempts,
                "lease_token": None, "lease_until": None, "parser_key": state["parser_key"],
                "model": state["model"], "error": state["error"],
                "result": {key: value for key, value in data.items() if key != "processing"}
                if status == "done" else None,
                "finished_at": available if status in {"done", "failed"} else None,
            })
        connection.execute(extractions.insert(), values)
    with op.batch_alter_table("telegram_posts") as batch:
        batch.drop_column("data")
        batch.alter_column("text", existing_type=sa.Text(), nullable=False)
