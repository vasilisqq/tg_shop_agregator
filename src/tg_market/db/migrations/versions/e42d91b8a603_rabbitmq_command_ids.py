"""Keep command results with unique RabbitMQ message identifiers.

Revision ID: e42d91b8a603
Revises: c31f6b7a902d
"""

from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa
from alembic import op

revision = "e42d91b8a603"
down_revision = "c31f6b7a902d"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("observer_commands", sa.Column("command_id", sa.Uuid(), nullable=True))
    commands = sa.table(
        "observer_commands", sa.column("id", sa.BigInteger()), sa.column("command_id", sa.Uuid()),
    )
    connection = op.get_bind()
    for command_id in connection.scalars(sa.select(commands.c.id)):
        connection.execute(
            commands.update().where(commands.c.id == command_id).values(
                command_id=uuid5(NAMESPACE_URL, f"tg-market:observer-command:{command_id}"),
            ),
        )

    with op.batch_alter_table("observer_commands") as batch:
        batch.alter_column("command_id", existing_type=sa.Uuid(), nullable=False)
        batch.create_unique_constraint("uq_observer_commands_command_id", ["command_id"])
        batch.drop_index("ix_observer_commands_pending")


def downgrade():
    with op.batch_alter_table("observer_commands") as batch:
        batch.create_index("ix_observer_commands_pending", ["status", "id"])
        batch.drop_constraint("uq_observer_commands_command_id", type_="unique")
        batch.drop_column("command_id")
