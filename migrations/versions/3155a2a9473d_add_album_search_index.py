"""add trigram index for album search

Album search matches "name artist" with ILIKE. Like the song search index
(b3d4e5f6g7h8), this expression index is raw SQL: autogenerate can't model a
gin_trgm_ops expression index, and the models don't declare it.

Revision ID: 3155a2a9473d
Revises: e6dca15b60a0
Create Date: 2026-12-02 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3155a2a9473d"
down_revision: Union[str, Sequence[str], None] = "e6dca15b60a0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(
        "CREATE INDEX idx_albums_trgm_search ON albums"
        " USING gin ((name || ' ' || artist) gin_trgm_ops)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_albums_trgm_search")
