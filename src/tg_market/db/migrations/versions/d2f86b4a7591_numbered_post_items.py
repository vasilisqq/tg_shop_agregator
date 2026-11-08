"""Keep independently tracked item cards under a shared Telegram publication.

Revision ID: d2f86b4a7591
Revises: c1e75a3f6480
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "d2f86b4a7591"
down_revision = "c1e75a3f6480"
branch_labels = None
depends_on = None


def _pricing_indexes(*, items):
    for name, column in (("source", "message_id"), ("grouped", "grouped_id")):
        op.drop_index(f"ix_telegram_pricing_events_{name}", table_name="telegram_pricing_events")
        options = {
            "sqlite_where": sa.text("kind != 'original'"),
            "postgresql_where": sa.text("kind != 'original'"),
        } if items else {}
        op.create_index(
            f"ix_telegram_pricing_events_{name}", "telegram_pricing_events",
            ["channel_id", column], unique=True, **options,
        )


def upgrade():
    with op.batch_alter_table("telegram_posts") as batch:
        batch.add_column(sa.Column("parent_id", sa.Uuid()))
        batch.add_column(sa.Column("item_number", sa.Integer()))
        batch.add_column(sa.Column("item", sa.JSON(none_as_null=True).with_variant(
            JSONB(none_as_null=True), "postgresql",
        )))
        batch.add_column(sa.Column(
            "is_container", sa.Boolean(), nullable=False, server_default=sa.false(),
        ))
        batch.add_column(sa.Column(
            "split_issues", sa.JSON().with_variant(JSONB(), "postgresql"),
            nullable=False, server_default="[]",
        ))
        batch.create_foreign_key(
            "fk_telegram_posts_parent", "telegram_posts", ["channel_id", "parent_id"],
            ["channel_id", "id"],
        )
        batch.drop_index("ix_telegram_posts_grouped")
        batch.create_index("ix_telegram_posts_grouped", ["channel_id", "grouped_id"], unique=True,
                           sqlite_where=sa.text("parent_id IS NULL"),
                           postgresql_where=sa.text("parent_id IS NULL"))
        batch.create_index("ix_telegram_posts_parent", ["parent_id"])
    op.add_column("telegram_pricing_events", sa.Column("target_item_number", sa.Integer()))
    _pricing_indexes(items=True)
    op.create_index(
        "ix_telegram_pricing_events_original", "telegram_pricing_events", ["post_id"], unique=True,
        sqlite_where=sa.text("kind = 'original'"), postgresql_where=sa.text("kind = 'original'"),
    )


def downgrade():
    posts = sa.table("telegram_posts", sa.column("parent_id"))
    if op.get_bind().scalar(sa.select(sa.func.count()).select_from(posts).where(
        posts.c.parent_id.is_not(None),
    )):
        raise RuntimeError("Cannot downgrade while independently tracked numbered items exist")
    op.drop_index("ix_telegram_pricing_events_original", table_name="telegram_pricing_events")
    _pricing_indexes(items=False)
    op.drop_column("telegram_pricing_events", "target_item_number")
    with op.batch_alter_table("telegram_posts") as batch:
        batch.drop_constraint("fk_telegram_posts_parent", type_="foreignkey")
        batch.drop_index("ix_telegram_posts_parent")
        batch.drop_index("ix_telegram_posts_grouped")
        for column in ("parent_id", "item_number", "item", "is_container", "split_issues"):
            batch.drop_column(column)
        batch.create_index("ix_telegram_posts_grouped", ["channel_id", "grouped_id"], unique=True)
