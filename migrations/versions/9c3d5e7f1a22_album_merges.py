"""album merges

A record of each album merged into another, so old album ids still resolve.

Revision ID: 9c3d5e7f1a22
Revises: 7b1e4c2a9d10
Create Date: 2026-12-03

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "9c3d5e7f1a22"
down_revision: Union[str, Sequence[str], None] = "7b1e4c2a9d10"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "album_merges",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("merged_id", sa.Text(), nullable=False),
        sa.Column("merged_name", sa.Text(), nullable=False),
        sa.Column("merged_artist", sa.Text(), nullable=False),
        sa.Column("merged_provider", sa.Text(), nullable=True),
        sa.Column("merged_provider_id", sa.Text(), nullable=True),
        sa.Column("survivor_id", sa.Text(), nullable=False),
        sa.Column("merged_by", sa.Text(), nullable=True),
        sa.Column(
            "merged_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["merged_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("merged_id"),
    )
    op.create_index(
        "ix_album_merges_provider",
        "album_merges",
        ["merged_provider", "merged_provider_id"],
    )


def downgrade() -> None:
    """Downgrade schema. The merge records are lost."""
    op.drop_table("album_merges")
