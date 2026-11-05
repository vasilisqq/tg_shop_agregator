"""Keep normalized message state and derive publication metadata from membership.

Revision ID: c82f46a91d30
Revises: b17d942e6ac0
"""

from itertools import groupby

import sqlalchemy as sa
from alembic import op

revision = "c82f46a91d30"
down_revision = "b17d942e6ac0"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("telegram_messages", sa.Column("grouped_id", sa.BigInteger(), nullable=True))
    op.add_column("telegram_messages", sa.Column("text", sa.Text(), nullable=True))
    op.add_column("telegram_messages", sa.Column("photo_id", sa.BigInteger(), nullable=True))
    connection = op.get_bind()
    messages = sa.Table("telegram_messages", sa.MetaData(), autoload_with=connection)
    payload = messages.c.payload
    # Extract before dropping JSON; SQL casts preserve Telegram's 64-bit identifiers.
    connection.execute(messages.update().values(
        grouped_id=sa.cast(payload["grouped_id"].as_string(), sa.BigInteger()),
        text=sa.func.coalesce(payload["text"].as_string(), payload["message"].as_string(), ""),
        photo_id=sa.case((
            payload["media"]["kind"].as_string() == "photo",
            sa.cast(payload["media"]["id"].as_string(), sa.BigInteger()),
        )),
    ))
    with op.batch_alter_table("telegram_messages") as batch:
        batch.alter_column("text", existing_type=sa.Text(), nullable=False)
        for name in ("revision", "content_hash", "payload", "raw"):
            batch.drop_column(name)
        batch.create_index("ix_telegram_messages_grouped", ["channel_id", "grouped_id"])

    # The link table and UUIDs survive the SQLite table rebuilds as well as PostgreSQL ALTERs.
    with op.batch_alter_table("telegram_posts") as batch:
        batch.drop_constraint("uq_telegram_posts_channel_last_message", type_="unique")
        batch.drop_index("ix_telegram_posts_last_message_id")
        for name in ("last_message_id", "message_len", "photos", "source_url"):
            batch.drop_column(name)
    op.drop_table("telegram_events")


def _message_url(channel_id, message_id, username):
    real_id = -channel_id - 10**12 if channel_id < 0 else channel_id
    return f"https://t.me/{username or f'c/{real_id}'}/{message_id}"


def downgrade():
    # The old shape can be reconstructed, but discarded raw responses and event history cannot.
    op.add_column("telegram_messages", sa.Column("revision", sa.Integer(), nullable=True))
    op.add_column("telegram_messages", sa.Column("content_hash", sa.String(64), nullable=True))
    op.add_column("telegram_messages", sa.Column("payload", sa.JSON(none_as_null=True)))
    op.add_column("telegram_messages", sa.Column("raw", sa.JSON(none_as_null=True)))
    op.add_column("telegram_posts", sa.Column("last_message_id", sa.Integer(), nullable=True))
    op.add_column("telegram_posts", sa.Column("message_len", sa.Integer(), nullable=True))
    op.add_column("telegram_posts", sa.Column("photos", sa.JSON(), nullable=True))
    op.add_column("telegram_posts", sa.Column("source_url", sa.Text(), nullable=True))

    connection = op.get_bind()
    metadata = sa.MetaData()
    messages = sa.Table("telegram_messages", metadata, autoload_with=connection)
    posts = sa.Table("telegram_posts", metadata, autoload_with=connection)
    channels = metadata.tables["telegram_channels"]
    links = sa.Table("telegram_post_messages", metadata, autoload_with=connection)

    query = sa.select(messages, channels.c.username).join(
        channels, channels.c.id == messages.c.channel_id,
    )
    update_message = messages.update().where(
        messages.c.channel_id == sa.bindparam("source_channel"),
        messages.c.message_id == sa.bindparam("source_message"),
    )
    for batch in connection.execute(query).partitions(500):
        values = []
        for row in batch:
            payload = None
            if row.source_at is not None or row.text or row.photo_id is not None:
                payload = {
                    "channel_id": str(row.channel_id), "message_id": str(row.message_id),
                    "grouped_id": str(row.grouped_id) if row.grouped_id is not None else None,
                    "text": row.text, "message": row.text,
                    "media": {"kind": "photo", "id": str(row.photo_id), "sizes": []}
                    if row.photo_id is not None else None,
                    "source_url": _message_url(row.channel_id, row.message_id, row.username),
                }
            values.append({
                "source_channel": row.channel_id, "source_message": row.message_id,
                "revision": 1, "payload": payload,
            })
        connection.execute(update_message, values)

    query = sa.select(
        posts.c.id, posts.c.channel_id, posts.c.deleted, channels.c.username,
        links.c.message_id, messages.c.deleted.label("source_deleted"), messages.c.photo_id,
    ).select_from(posts.join(channels, posts.c.channel_id == channels.c.id).outerjoin(
        links, posts.c.id == links.c.post_id,
    ).outerjoin(messages, sa.and_(
        messages.c.channel_id == links.c.channel_id,
        messages.c.message_id == links.c.message_id,
    ))).order_by(posts.c.id, links.c.message_id)
    for post_id, members in groupby(connection.execute(query), key=lambda row: row.id):
        rows = list(members)
        active = [row for row in rows if row.message_id is not None and not row.source_deleted]
        known = [row for row in rows if row.message_id is not None]
        if not known:
            raise RuntimeError("Cannot restore a publication without source membership")
        selected = active or known
        connection.execute(posts.update().where(posts.c.id == post_id).values(
            last_message_id=selected[-1].message_id,
            message_len=len(active),
            photos=[
                {"photo_id": str(row.photo_id), "message_id": row.message_id, "url": None}
                for row in active if row.photo_id is not None
            ],
            source_url=_message_url(
                rows[0].channel_id, selected[0].message_id, rows[0].username,
            ),
        ))

    with op.batch_alter_table("telegram_messages") as batch:
        batch.alter_column("revision", existing_type=sa.Integer(), nullable=False)
        batch.drop_index("ix_telegram_messages_grouped")
        for name in ("grouped_id", "text", "photo_id"):
            batch.drop_column(name)
    with op.batch_alter_table("telegram_posts") as batch:
        for name, type_ in (
            ("last_message_id", sa.Integer()), ("message_len", sa.Integer()),
            ("photos", sa.JSON()), ("source_url", sa.Text()),
        ):
            batch.alter_column(name, existing_type=type_, nullable=False)
        batch.create_unique_constraint(
            "uq_telegram_posts_channel_last_message", ["channel_id", "last_message_id"],
        )
        batch.create_index("ix_telegram_posts_last_message_id", ["last_message_id"])

    op.create_table(
        "telegram_events",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("channel_id", sa.BigInteger(), sa.ForeignKey("telegram_channels.id"),
                  nullable=False),
        sa.Column("message_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("origin", sa.String(32), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("pts", sa.Integer()),
        sa.Column("applied", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.String(64)),
        sa.Column("payload", sa.JSON(none_as_null=True)),
        sa.Column("raw", sa.JSON(), nullable=False),
    )
    op.create_index("ix_telegram_events_message", "telegram_events", ["channel_id", "message_id"])
