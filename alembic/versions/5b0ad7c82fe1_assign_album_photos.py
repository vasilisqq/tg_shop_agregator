"""Associate ordered album photos with individual lots.

Revision ID: 5b0ad7c82fe1
Revises: 7c3b0e5d964a
"""

import sqlalchemy as sa

from alembic import op

revision = "5b0ad7c82fe1"  # pragma: allowlist secret
down_revision = "7c3b0e5d964a"  # pragma: allowlist secret
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("publication_photos", sa.Column("post_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_publication_photos_post",
        "publication_photos",
        "posts",
        ["post_id"],
        ["id"],
        ondelete="SET NULL",
    )
    # Seed only the cover; after an earlier deletion, position 1 may no longer be it.
    op.execute(
        """
        UPDATE publication_photos AS photo
        SET post_id = lot.id
        FROM posts AS lot JOIN publications AS pub ON pub.id = lot.publication_id
        WHERE pub.text_type = 'multiple_clothes' AND photo.publication_id = pub.id
          AND lot.position = 1 AND photo.position = 1
          AND NOT EXISTS (
              SELECT 1 FROM messages AS msg
              WHERE msg.publication_id = pub.id AND msg.deleted AND msg.id <= photo.message_id
          )
        """
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_publication_photos_post", "publication_photos", type_="foreignkey"
    )
    op.drop_column("publication_photos", "post_id")
