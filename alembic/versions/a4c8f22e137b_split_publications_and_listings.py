"""Split Telegram publications from listings and store ordered photos.

Revision ID: a4c8f22e137b
Revises: 3da1969af021
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY

from alembic import op

revision = "a4c8f22e137b"  # pragma: allowlist secret
down_revision = "3da1969af021"  # pragma: allowlist secret
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "publications",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "channel_id", sa.BigInteger(), sa.ForeignKey("channels.id"), nullable=False
        ),
        sa.Column("first_message_id", sa.BigInteger(), nullable=True),
        sa.Column("grouped_id", sa.BigInteger(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("text_type", sa.Text(), nullable=True),
        sa.UniqueConstraint("id", "channel_id", name="uq_publications_id_channel"),
        sa.UniqueConstraint(
            "channel_id", "first_message_id", name="uq_publications_first_message"
        ),
        sa.UniqueConstraint(
            "channel_id", "grouped_id", name="uq_publications_grouped_id"
        ),
    )
    op.add_column("posts", sa.Column("publication_id", sa.Uuid(), nullable=True))
    op.add_column("posts", sa.Column("position", sa.Integer(), nullable=True))
    op.add_column(
        "posts",
        sa.Column("active", sa.Boolean(), server_default=sa.true(), nullable=False),
    )
    op.add_column("posts", sa.Column("measures", sa.Text(), nullable=True))
    op.add_column("messages", sa.Column("publication_id", sa.Uuid(), nullable=True))
    op.add_column("messages", sa.Column("text", sa.Text(), nullable=True))
    op.add_column(
        "messages", sa.Column("reply_to_message_id", sa.BigInteger(), nullable=True)
    )

    # Existing cards came from single-lot publications. Keep their IDs and message links.
    op.execute("""
        INSERT INTO publications (id, channel_id, first_message_id, text_type)
        SELECT p.id, p.channel_id, m.first_message_id, 'cloth_description'
        FROM posts p
        LEFT JOIN (
            SELECT post_id, min(id) AS first_message_id
            FROM messages WHERE post_id IS NOT NULL GROUP BY post_id
        ) m ON m.post_id = p.id
    """)
    op.execute("UPDATE posts SET publication_id = id, position = 1")
    op.execute("UPDATE messages SET publication_id = post_id WHERE post_id IS NOT NULL")
    # The previous FK was nullable; preserve unattached messages as standalone publications.
    op.execute("""
        INSERT INTO publications (id, channel_id, first_message_id)
        SELECT gen_random_uuid(), channel_id, id FROM messages WHERE post_id IS NULL
    """)
    op.execute("""
        UPDATE messages m SET publication_id = p.id
        FROM publications p
        WHERE m.post_id IS NULL AND p.channel_id = m.channel_id AND p.first_message_id = m.id
    """)

    op.alter_column("posts", "publication_id", nullable=False)
    op.alter_column("posts", "position", nullable=False)
    op.alter_column("posts", "name", nullable=True)
    op.alter_column("posts", "kind", nullable=True)
    # The preceding revision was a no-op; some databases may have been fixed manually.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_attribute
                WHERE attrelid = 'posts'::regclass AND attname = 'size'
                  AND atttypid = 'text'::regtype
            ) THEN
                ALTER TABLE posts ALTER COLUMN size TYPE text[]
                    USING CASE WHEN size IS NOT NULL THEN ARRAY[size] END;
            END IF;
        END $$
    """)
    op.create_foreign_key(
        "fk_posts_publication", "posts", "publications", ["publication_id"], ["id"]
    )
    op.create_unique_constraint(
        "uq_posts_publication_position", "posts", ["publication_id", "position"]
    )
    op.create_check_constraint("ck_posts_position", "posts", "position > 0")

    op.alter_column("messages", "publication_id", nullable=False)
    op.create_foreign_key(
        "fk_messages_publication_channel",
        "messages",
        "publications",
        ["publication_id", "channel_id"],
        ["id", "channel_id"],
    )
    op.create_unique_constraint(
        "uq_messages_publication_id", "messages", ["publication_id", "id"]
    )
    op.create_table(
        "publication_photos",
        sa.Column("publication_id", sa.Uuid(), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("telegram_photo_id", sa.BigInteger(), nullable=True),
        sa.Column("s3_key", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["publication_id"],
            ["publications.id"],
            name="fk_publication_photos_publication",
        ),
        sa.ForeignKeyConstraint(
            ["publication_id", "message_id"],
            ["messages.publication_id", "messages.id"],
            name="fk_publication_photos_message",
        ),
        sa.CheckConstraint("position > 0", name="ck_publication_photos_position"),
    )
    op.execute("""
        INSERT INTO publication_photos (publication_id, position, message_id, s3_key)
        SELECT publication_id, row_number() OVER (PARTITION BY publication_id ORDER BY id), id, photo
        FROM messages WHERE photo IS NOT NULL
    """)
    op.drop_column("messages", "photo")
    op.drop_column("messages", "post_id")
    op.drop_column("posts", "channel_id")


def downgrade() -> None:
    # An old database cannot represent ordered lots/photos, captured text, or inventory status.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM posts WHERE position <> 1 OR NOT active OR measures IS NOT NULL
                    OR name IS NULL OR kind IS NULL
                    OR (size IS NOT NULL AND (cardinality(size) <> 1 OR size[1] IS NULL))
            ) OR EXISTS (
                SELECT 1 FROM publications p
                WHERE p.grouped_id IS NOT NULL OR p.published_at IS NOT NULL
                    OR (p.text_type IS NOT NULL AND (
                        p.text_type <> 'cloth_description'
                        OR NOT EXISTS (SELECT 1 FROM posts WHERE publication_id = p.id)
                    ))
                    OR (NOT EXISTS (SELECT 1 FROM posts WHERE publication_id = p.id)
                        AND NOT EXISTS (SELECT 1 FROM messages WHERE publication_id = p.id))
            ) OR EXISTS (
                SELECT 1 FROM messages WHERE text IS NOT NULL OR reply_to_message_id IS NOT NULL
            ) OR EXISTS (
                SELECT 1 FROM publication_photos WHERE telegram_photo_id IS NOT NULL
            ) OR EXISTS (
                SELECT 1 FROM publication_photos GROUP BY publication_id, message_id HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'New publication data cannot be downgraded without data loss';
            END IF;
        END $$
    """)
    op.add_column("posts", sa.Column("channel_id", sa.BigInteger(), nullable=True))
    op.add_column("messages", sa.Column("post_id", sa.Uuid(), nullable=True))
    op.add_column("messages", sa.Column("photo", sa.Text(), nullable=True))
    op.execute("""
        UPDATE posts l SET channel_id = p.channel_id FROM publications p WHERE l.publication_id = p.id
    """)
    op.execute("""
        UPDATE messages m SET post_id = p.id FROM posts p WHERE m.publication_id = p.publication_id
    """)
    op.execute("""
        UPDATE messages m SET photo = p.s3_key FROM publication_photos p
        WHERE m.publication_id = p.publication_id AND m.id = p.message_id
    """)
    op.alter_column("posts", "channel_id", nullable=False)
    op.create_foreign_key(
        "posts_channel_id_fkey", "posts", "channels", ["channel_id"], ["id"]
    )
    op.create_foreign_key(
        "messages_post_id_fkey", "messages", "posts", ["post_id"], ["id"]
    )
    op.alter_column(
        "posts",
        "size",
        existing_type=ARRAY(sa.Text()),
        type_=sa.Text(),
        postgresql_using="size[1]",
    )
    op.alter_column("posts", "name", nullable=False)
    op.alter_column("posts", "kind", nullable=False)
    op.drop_table("publication_photos")
    for column in ("publication_id", "text", "reply_to_message_id"):
        op.drop_column("messages", column)
    for column in ("publication_id", "position", "active", "measures"):
        op.drop_column("posts", column)
    op.drop_table("publications")
