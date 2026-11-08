"""Store product-text extraction and a persistent LLM request budget.

Revision ID: f8a42d0b3157
Revises: e7f31c9a2046
"""

import hashlib
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f8a42d0b3157"
down_revision = "e7f31c9a2046"
branch_labels = None
depends_on = None


def upgrade():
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
        sa.Column("result", sa.JSON(none_as_null=True).with_variant(
            JSONB(none_as_null=True), "postgresql",
        ), nullable=True),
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
    op.create_table(
        "llm_request_budget",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("requests", sa.Integer(), nullable=False),
        sa.Column("next_request_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_llm_request_budget_singleton"),
        sa.CheckConstraint("requests >= 0", name="ck_llm_request_budget_requests"),
    )
    posts = sa.table(
        "telegram_posts", sa.column("id", sa.Uuid()),
        sa.column("text", sa.Text()), sa.column("deleted", sa.Boolean()),
    )
    connection = op.get_bind()
    now = datetime.now(UTC)
    # Старые публикации тоже получают разбор при первом включении API.
    for batch in connection.execute(sa.select(posts)).mappings().partitions(500):
        connection.execute(extractions.insert(), [
            {
                "post_id": row["id"],
                "source_hash": hashlib.sha256(row["text"].encode()).hexdigest(),
                "status": "skipped" if row["deleted"] or not row["text"].strip() else "pending",
                "requested_at": now, "available_at": now, "attempts": 0,
            }
            for row in batch
        ])


def downgrade():
    op.drop_table("llm_request_budget")
    op.drop_table("post_extractions")
