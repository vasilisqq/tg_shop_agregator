"""Store ordered photographs for rich messages as well as ordinary Telegram media.

Revision ID: e7f31c9a2046
Revises: d9e20a6b7134
"""

import sqlalchemy as sa
from alembic import op

revision = "e7f31c9a2046"
down_revision = "d9e20a6b7134"
branch_labels = None
depends_on = None


def upgrade():
    photos = op.create_table(
        "telegram_message_photos",
        sa.Column("channel_id", sa.BigInteger(), primary_key=True),
        sa.Column("message_id", sa.Integer(), primary_key=True),
        sa.Column("photo_id", sa.BigInteger(), primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("url", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["channel_id", "message_id"],
            ["telegram_messages.channel_id", "telegram_messages.message_id"],
            name="fk_telegram_message_photos_source", ondelete="CASCADE",
        ),
        sa.CheckConstraint("position >= 0", name="ck_telegram_message_photos_position"),
    )
    messages = sa.table(
        "telegram_messages", sa.column("channel_id"), sa.column("message_id"),
        sa.column("photo_id"), sa.column("photo_url"),
    )
    # Сохраняем и фотографии маркеров удаления: публикация фильтрует их при чтении.
    op.execute(photos.insert().from_select(
        ["channel_id", "message_id", "photo_id", "position", "url"],
        sa.select(
            messages.c.channel_id, messages.c.message_id, messages.c.photo_id,
            sa.literal(0), messages.c.photo_url,
        ).where(messages.c.photo_id.is_not(None)),
    ))
    with op.batch_alter_table("telegram_messages") as batch:
        batch.drop_column("photo_id")
        batch.drop_column("photo_url")


def downgrade():
    photos = sa.table(
        "telegram_message_photos", sa.column("channel_id"), sa.column("message_id"),
        sa.column("photo_id"), sa.column("url"),
    )
    multiple = sa.select(photos.c.message_id).group_by(
        photos.c.channel_id, photos.c.message_id,
    ).having(sa.func.count() > 1).limit(1)
    if op.get_bind().execute(multiple).first() is not None:
        raise RuntimeError("Cannot downgrade: some messages contain multiple photos")
    op.add_column("telegram_messages", sa.Column("photo_id", sa.BigInteger(), nullable=True))
    op.add_column("telegram_messages", sa.Column("photo_url", sa.Text(), nullable=True))
    messages = sa.table(
        "telegram_messages", sa.column("channel_id"), sa.column("message_id"),
        sa.column("photo_id"), sa.column("photo_url"),
    )
    own_photos = sa.select(photos).where(
        photos.c.channel_id == messages.c.channel_id,
        photos.c.message_id == messages.c.message_id,
    )
    op.execute(messages.update().values(
        photo_id=own_photos.with_only_columns(photos.c.photo_id).scalar_subquery(),
        photo_url=own_photos.with_only_columns(photos.c.url).scalar_subquery(),
    ))
    op.drop_table("telegram_message_photos")
