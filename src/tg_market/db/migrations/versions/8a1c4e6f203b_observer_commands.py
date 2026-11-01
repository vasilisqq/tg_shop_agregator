"""Persistent observer commands and PostgreSQL wake-up notifications.

Revision ID: 8a1c4e6f203b
Revises: 2c7d74797ead
"""

import sqlalchemy as sa
from alembic import op

revision = "8a1c4e6f203b"
down_revision = "2c7d74797ead"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "observer_commands",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("payload", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("status", sa.String(16), server_default="pending", nullable=False),
        sa.Column("result", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('pending', 'done', 'failed')",
                           name="ck_observer_commands_status"),
    )
    op.create_index("ix_observer_commands_pending", "observer_commands", ["status", "id"])

    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE FUNCTION tg_market_notify_observer_command() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM pg_notify('tg_market_commands', NEW.id::text);
                RETURN NEW;
            END;
            $$
        """)
        op.execute("""
            CREATE TRIGGER observer_commands_notify
            AFTER INSERT OR UPDATE OF status ON observer_commands
            FOR EACH ROW WHEN (NEW.status = 'pending')
            EXECUTE FUNCTION tg_market_notify_observer_command()
        """)


def downgrade():
    op.drop_table("observer_commands")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION tg_market_notify_observer_command()")
