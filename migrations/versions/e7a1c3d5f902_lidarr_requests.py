"""lidarr requests

Album requests sent to Lidarr and their status timeline. Only new tables:
downgrade drops them and touches nothing else.

Revision ID: e7a1c3d5f902
Revises: b4e2a7c9d311
Create Date: 2026-12-05 23:52:32.165020

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "e7a1c3d5f902"
down_revision: Union[str, Sequence[str], None] = "b4e2a7c9d311"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "lidarr_requests",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=True),
        sa.Column("foreign_album_id", sa.Text(), nullable=False),
        sa.Column("lidarr_album_id", sa.Integer(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("artist", sa.Text(), nullable=False),
        sa.Column("year", sa.Integer(), nullable=True),
        sa.Column("cover_url", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "detail",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("download_id", sa.Text(), nullable=True),
        sa.Column("album_id", sa.Text(), nullable=True),
        sa.Column("tracks_total", sa.Integer(), server_default="0", nullable=False),
        sa.Column("tracks_imported", sa.Integer(), server_default="0", nullable=False),
        sa.Column("tracks_existing", sa.Integer(), server_default="0", nullable=False),
        sa.Column("tracks_private", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_search_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('searching','downloading','importing','imported','failed')",
            name="ck_lidarr_requests_status",
        ),
        sa.ForeignKeyConstraint(["album_id"], ["albums.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("foreign_album_id"),
    )
    op.create_index(
        op.f("ix_lidarr_requests_download_id"),
        "lidarr_requests",
        ["download_id"],
        unique=False,
    )
    op.create_index(
        "ix_lidarr_requests_status", "lidarr_requests", ["status"], unique=False
    )
    op.create_index(
        "ix_lidarr_requests_user_created",
        "lidarr_requests",
        ["user_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "lidarr_request_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column(
            "at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("message", sa.Text(), server_default="", nullable=False),
        sa.Column(
            "data",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["request_id"], ["lidarr_requests.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_lidarr_request_events_request_id"),
        "lidarr_request_events",
        ["request_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        op.f("ix_lidarr_request_events_request_id"), table_name="lidarr_request_events"
    )
    op.drop_table("lidarr_request_events")
    op.drop_index("ix_lidarr_requests_user_created", table_name="lidarr_requests")
    op.drop_index("ix_lidarr_requests_status", table_name="lidarr_requests")
    op.drop_index(op.f("ix_lidarr_requests_download_id"), table_name="lidarr_requests")
    op.drop_table("lidarr_requests")
