"""Store price changes and promotions without overwriting listing prices.

Revision ID: 7c3b0e5d964a
Revises: 2e87d041ba6c
"""

import sqlalchemy as sa

from alembic import op

revision = "7c3b0e5d964a"  # pragma: allowlist secret
down_revision = "2e87d041ba6c"  # pragma: allowlist secret
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "channels",
        sa.Column("timezone", sa.Text(), nullable=False, server_default="UTC"),
    )
    op.add_column(
        "posts",
        sa.Column("price_changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "publications",
        sa.Column(
            "pricing_checked", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        "messages",
        sa.Column(
            "external_reply", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.create_table(
        "price_events",
        sa.Column(
            "source_publication_id",
            sa.Uuid(),
            sa.ForeignKey("publications.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("post_id", sa.Uuid(), sa.ForeignKey("posts.id", ondelete="SET NULL")),
        sa.Column("target_message_id", sa.BigInteger()),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column(
            "channel_wide", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("is_all", sa.Boolean()),
        sa.Column("date_start", sa.Text()),
        sa.Column("date_end", sa.Text()),
        sa.Column("starts_at", sa.DateTime(timezone=True)),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "kind IN ('absolute', 'delta', 'sale')", name="ck_price_events_kind"
        ),
        sa.CheckConstraint("btrim(value) <> ''", name="ck_price_events_value"),
        sa.CheckConstraint(
            "NOT channel_wide OR (kind = 'sale' AND is_all IS TRUE"
            " AND post_id IS NULL AND target_message_id IS NULL)",
            name="ck_price_events_channel_wide",
        ),
    )
    op.create_index("ix_price_events_post_id", "price_events", ["post_id"])
    op.create_index(
        "ix_price_events_target_message_id", "price_events", ["target_message_id"]
    )


def downgrade() -> None:
    op.drop_table("price_events")
    op.drop_column("messages", "external_reply")
    op.drop_column("publications", "pricing_checked")
    op.drop_column("posts", "price_changed_at")
    op.drop_column("channels", "timezone")
