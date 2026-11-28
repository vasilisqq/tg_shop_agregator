"""Track enabled channels and the applied version of each Telegram message.

Revision ID: 2e87d041ba6c
Revises: a4c8f22e137b
"""

import sqlalchemy as sa

from alembic import op

revision = "2e87d041ba6c"  # pragma: allowlist secret
down_revision = "a4c8f22e137b"  # pragma: allowlist secret
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "channels",
        sa.Column(
            "live_enabled", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
    )
    op.add_column("channels", sa.Column("sync_start_id", sa.Integer(), nullable=True))
    op.execute("""
        UPDATE channels SET live_enabled = TRUE
        WHERE is_active AND high_watermark IS NOT NULL
    """)
    op.add_column(
        "messages", sa.Column("edit_date", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "messages",
        sa.Column("deleted", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.drop_constraint("uq_posts_publication_position", "posts", type_="unique")
    op.create_unique_constraint(
        "uq_posts_publication_position",
        "posts",
        ["publication_id", "position"],
        deferrable=True,
        initially="DEFERRED",
    )


def downgrade() -> None:
    op.drop_constraint("uq_posts_publication_position", "posts", type_="unique")
    op.create_unique_constraint(
        "uq_posts_publication_position", "posts", ["publication_id", "position"]
    )
    op.drop_column("messages", "deleted")
    op.drop_column("messages", "edit_date")
    op.drop_column("channels", "sync_start_id")
    op.drop_column("channels", "live_enabled")
