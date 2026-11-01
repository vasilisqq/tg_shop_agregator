"""Replace command notifications with polling, keeping the command queue.

Revision ID: c31f6b7a902d
Revises: 8a1c4e6f203b
"""

from alembic import op

revision = "c31f6b7a902d"
down_revision = "8a1c4e6f203b"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS observer_commands_notify ON observer_commands")
        op.execute("DROP FUNCTION IF EXISTS tg_market_notify_observer_command()")


def downgrade():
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
