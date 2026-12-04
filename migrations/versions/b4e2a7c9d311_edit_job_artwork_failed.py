"""edit job artwork_failed

A save whose new art couldn't be fetched or decoded completes with the
previous art; the job says so.

Revision ID: b4e2a7c9d311
Revises: 9c3d5e7f1a22
Create Date: 2026-12-03 17:36:57.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "b4e2a7c9d311"
down_revision: Union[str, Sequence[str], None] = "9c3d5e7f1a22"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "edit_jobs",
        sa.Column(
            "artwork_failed",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("edit_jobs", "artwork_failed")
