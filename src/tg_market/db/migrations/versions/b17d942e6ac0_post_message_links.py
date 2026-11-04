"""Give publications stable IDs and store source membership in a relation.

Revision ID: b17d942e6ac0
Revises: a64b31d8e025
"""

from itertools import groupby
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "b17d942e6ac0"
down_revision = "a64b31d8e025"
branch_labels = None
depends_on = None

posts = sa.table(
    "telegram_posts",
    sa.column("id", sa.Uuid()),
    sa.column("channel_id", sa.BigInteger()),
    sa.column("last_message_id", sa.Integer()),
    sa.column("grouped_id", sa.BigInteger()),
    sa.column("message_ids", sa.JSON()),
    sa.column("message_len", sa.Integer()),
    sa.column("text", sa.Text()),
    sa.column("photos", sa.JSON()),
    sa.column("deleted", sa.Boolean()),
)
messages = sa.table(
    "telegram_messages",
    sa.column("channel_id", sa.BigInteger()),
    sa.column("message_id", sa.Integer()),
    sa.column("deleted", sa.Boolean()),
    sa.column("payload", sa.JSON()),
)
links = sa.table(
    "telegram_post_messages",
    sa.column("channel_id", sa.BigInteger()),
    sa.column("message_id", sa.Integer()),
    sa.column("post_id", sa.Uuid()),
)


def upgrade():
    connection = op.get_bind()
    op.add_column("telegram_posts", sa.Column("id", sa.Uuid(), nullable=True))
    assign_id = posts.update().where(
        posts.c.channel_id == sa.bindparam("source_channel"),
        posts.c.last_message_id == sa.bindparam("source_message"),
    ).values(id=sa.bindparam("post_id"))
    for batch in connection.execute(sa.select(
        posts.c.channel_id, posts.c.last_message_id,
    )).partitions(500):
        connection.execute(assign_id, [
            {"source_channel": row.channel_id, "source_message": row.last_message_id,
             "post_id": uuid4()}
            for row in batch
        ])

    # Add the FKs after rebuilding the parent table: SQLite must not cascade
    # away the backfilled links while batch_alter_table replaces telegram_posts.
    op.create_table(
        "telegram_post_messages",
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.Integer(), nullable=False),
        sa.Column("post_id", sa.Uuid(), nullable=False),
        sa.PrimaryKeyConstraint("channel_id", "message_id"),
    )
    op.create_index("ix_telegram_post_messages_post", "telegram_post_messages", ["post_id"])
    for batch in connection.execute(sa.select(
        posts.c.id, posts.c.channel_id, posts.c.message_ids,
    )).partitions(500):
        values = [
            {"channel_id": row.channel_id, "message_id": message_id, "post_id": row.id}
            for row in batch for message_id in row.message_ids
        ]
        if values:
            connection.execute(links.insert(), values)

    # Previous refreshes removed deleted album members from the JSON array.
    # Their retained source snapshots still identify the album, within a channel.
    connection.execute(links.insert().from_select(
        ["channel_id", "message_id", "post_id"],
        sa.select(messages.c.channel_id, messages.c.message_id, posts.c.id).select_from(
            messages.join(posts, sa.and_(
                messages.c.channel_id == posts.c.channel_id,
                posts.c.grouped_id.is_not(None),
                messages.c.payload["grouped_id"].as_string()
                == sa.cast(posts.c.grouped_id, sa.String()),
            )),
        ).where(~sa.exists(sa.select(1).where(
            links.c.channel_id == messages.c.channel_id,
            links.c.message_id == messages.c.message_id,
        ))),
    ))
    connection.execute(posts.update().where(posts.c.deleted.is_(True)).values(
        message_len=0, text="", photos=[],
    ))

    old_pk = sa.inspect(connection).get_pk_constraint("telegram_posts")["name"]
    with op.batch_alter_table(
        "telegram_posts", naming_convention={"pk": "pk_%(table_name)s"},
    ) as batch:
        batch.drop_constraint(old_pk or "pk_telegram_posts", type_="primary")
        batch.alter_column("id", existing_type=sa.Uuid(), nullable=False)
        batch.create_primary_key("pk_telegram_posts", ["id"])
        batch.create_unique_constraint("uq_telegram_posts_channel_id", ["channel_id", "id"])
        batch.create_unique_constraint(
            "uq_telegram_posts_channel_last_message", ["channel_id", "last_message_id"],
        )
        batch.drop_column("message_ids")
    with op.batch_alter_table("telegram_post_messages") as batch:
        batch.create_foreign_key(
            "fk_telegram_post_messages_source", "telegram_messages",
            ["channel_id", "message_id"], ["channel_id", "message_id"],
        )
        batch.create_foreign_key(
            "fk_telegram_post_messages_post", "telegram_posts",
            ["channel_id", "post_id"], ["channel_id", "id"], ondelete="CASCADE",
        )


def downgrade():
    connection = op.get_bind()
    op.add_column("telegram_posts", sa.Column("message_ids", sa.JSON(), nullable=True))
    query = sa.select(
        posts.c.id, posts.c.last_message_id, posts.c.deleted,
        links.c.message_id, messages.c.deleted.label("source_deleted"),
    ).select_from(posts.outerjoin(links, posts.c.id == links.c.post_id).outerjoin(
        messages, sa.and_(
            links.c.channel_id == messages.c.channel_id,
            links.c.message_id == messages.c.message_id,
        ),
    )).order_by(posts.c.id, links.c.message_id)
    for post_id, members in groupby(connection.execute(query), key=lambda row: row.id):
        rows = list(members)
        # The former schema requires at least one ID even for a deleted post.
        ids = [
            row.message_id for row in rows
            if row.message_id is not None and (row.deleted or not row.source_deleted)
        ] or [rows[0].last_message_id]
        connection.execute(posts.update().where(posts.c.id == post_id).values(
            message_ids=ids, message_len=len(ids), last_message_id=ids[-1],
        ))
    op.drop_table("telegram_post_messages")
    with op.batch_alter_table("telegram_posts") as batch:
        batch.drop_constraint("pk_telegram_posts", type_="primary")
        batch.drop_constraint("uq_telegram_posts_channel_id", type_="unique")
        batch.drop_constraint("uq_telegram_posts_channel_last_message", type_="unique")
        batch.create_primary_key("telegram_posts_pkey", ["channel_id", "last_message_id"])
        batch.alter_column("message_ids", existing_type=sa.JSON(), nullable=False)
        batch.drop_column("id")
