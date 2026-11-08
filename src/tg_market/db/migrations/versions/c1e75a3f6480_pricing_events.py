"""Keep reply targets, publication dates and independent pricing facts.

Revision ID: c1e75a3f6480
Revises: b0d64f2e5379
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c1e75a3f6480"
down_revision = "b0d64f2e5379"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("telegram_messages", sa.Column("published_at", sa.DateTime(timezone=True)))
    op.add_column("telegram_messages", sa.Column("reply_to_channel_id", sa.BigInteger()))
    op.add_column("telegram_messages", sa.Column("reply_to_message_id", sa.Integer()))
    op.add_column("telegram_messages", sa.Column(
        "pricing_allowed", sa.Boolean(), nullable=False, server_default=sa.true(),
    ))
    op.create_table(
        "telegram_pricing_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.Integer(), nullable=False),
        sa.Column("grouped_id", sa.BigInteger()),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("post_id", sa.Uuid()),
        sa.Column("target_message_id", sa.Integer()),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("data", sa.JSON(none_as_null=True).with_variant(
            JSONB(none_as_null=True), "postgresql",
        ), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_pts", sa.Integer()),
        sa.Column("first_seen_edited", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["channel_id", "message_id"],
            ["telegram_messages.channel_id", "telegram_messages.message_id"],
            name="fk_telegram_pricing_events_source",
        ),
        sa.ForeignKeyConstraint(
            ["channel_id", "post_id"], ["telegram_posts.channel_id", "telegram_posts.id"],
            name="fk_telegram_pricing_events_post",
        ),
    )
    for name, columns, unique in (
        ("source", ["channel_id", "message_id"], True),
        ("grouped", ["channel_id", "grouped_id"], True),
        ("post", ["post_id"], False),
        ("channel", ["channel_id", "kind"], False),
    ):
        op.create_index(f"ix_telegram_pricing_events_{name}", "telegram_pricing_events",
                        columns, unique=unique)


def downgrade():
    op.drop_table("telegram_pricing_events")
    for column in ("pricing_allowed", "reply_to_message_id", "reply_to_channel_id", "published_at"):
        op.drop_column("telegram_messages", column)
