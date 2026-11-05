"""Remember the public URL of successfully uploaded Telegram photos.

Revision ID: d9e20a6b7134
Revises: c82f46a91d30
"""

import sqlalchemy as sa
from alembic import op

revision = "d9e20a6b7134"
down_revision = "c82f46a91d30"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("telegram_messages", sa.Column("photo_url", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("telegram_messages", "photo_url")
