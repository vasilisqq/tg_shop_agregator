"""Remove the observer command journal; replies now go through RabbitMQ.

Revision ID: f53a20c7d914
Revises: e42d91b8a603
"""

import sqlalchemy as sa
from alembic import op

revision = "f53a20c7d914"
down_revision = "e42d91b8a603"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_table("observer_commands")


def downgrade():
    op.create_table(
        "observer_commands",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column("command_id", sa.Uuid(), nullable=False),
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
        sa.UniqueConstraint("command_id", name="uq_observer_commands_command_id"),
    )
