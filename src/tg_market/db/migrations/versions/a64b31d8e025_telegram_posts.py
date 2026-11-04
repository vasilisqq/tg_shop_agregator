"""Store assembled Telegram publications alongside their source messages.

Revision ID: a64b31d8e025
Revises: f53a20c7d914
"""

import sqlalchemy as sa
from alembic import op

revision = "a64b31d8e025"
down_revision = "f53a20c7d914"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("telegram_channels") as batch:
        batch.create_unique_constraint("uq_telegram_channels_username", ["username"])
    op.create_table(
        "telegram_posts",
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("last_message_id", sa.Integer(), nullable=False),
        sa.Column("grouped_id", sa.BigInteger(), nullable=True),
        sa.Column("message_ids", sa.JSON(), nullable=False),
        sa.Column("message_len", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("photos", sa.JSON(), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("deleted", sa.Boolean(), nullable=False),
        sa.Column("last_update", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["channel_id"], ["telegram_channels.id"]),
        sa.PrimaryKeyConstraint("channel_id", "last_message_id"),
    )
    op.create_index("ix_telegram_posts_updated", "telegram_posts", ["last_update"])
    op.create_index(
        "ix_telegram_posts_grouped", "telegram_posts", ["channel_id", "grouped_id"], unique=True,
    )
    op.create_index("ix_telegram_posts_last_message_id", "telegram_posts", ["last_message_id"])


def downgrade():
    op.drop_table("telegram_posts")
    with op.batch_alter_table("telegram_channels") as batch:
        batch.drop_constraint("uq_telegram_channels_username", type_="unique")
