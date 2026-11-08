"""Keep LLM request limits in process memory.

Revision ID: a9c53e1d4268
Revises: f8a42d0b3157
"""

import sqlalchemy as sa
from alembic import op

revision = "a9c53e1d4268"
down_revision = "f8a42d0b3157"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_table("llm_request_budget")


def downgrade():
    op.create_table(
        "llm_request_budget",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("requests", sa.Integer(), nullable=False),
        sa.Column("next_request_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_llm_request_budget_singleton"),
        sa.CheckConstraint("requests >= 0", name="ck_llm_request_budget_requests"),
    )
