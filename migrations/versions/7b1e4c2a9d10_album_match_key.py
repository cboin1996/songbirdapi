"""album match key

Albums gain match_key, what two spellings of one album share, so a song can
find its album despite them. The key function below is a frozen copy of
albums.match_key: a migration must not import app code that later changes.

Revision ID: 7b1e4c2a9d10
Revises: 383f81162757
Create Date: 2026-12-03

"""

import re
import unicodedata
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "7b1e4c2a9d10"
down_revision: Union[str, Sequence[str], None] = "383f81162757"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_EP_SUFFIX = re.compile(r"\s*-\s*(?:ep|single)$")
_LEADING_THE = re.compile(r"^the\s+")


def _clean(text: str) -> str:
    return unicodedata.normalize("NFC", text or "").strip()


def _key_part(text: str) -> str:
    written = _clean(text).lower()
    kept: list[str] = []
    base = ""
    for char in unicodedata.normalize("NFKD", written):
        if unicodedata.combining(char) and base.isascii():
            continue
        if not unicodedata.combining(char):
            base = char
        kept.append(char)
    folded = _LEADING_THE.sub("", "".join(kept)).replace("&", " and ")
    plain = "".join(
        c for c in folded if c.isalnum() or unicodedata.category(c).startswith("M")
    )
    return unicodedata.normalize("NFC", plain) if plain else written


def _match_key(name: str, artist: str) -> str:
    title = _EP_SUFFIX.sub("", _clean(name).lower())
    return f"{_key_part(title)}\x1f{_key_part(artist)}"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "albums", sa.Column("match_key", sa.Text(), server_default="", nullable=False)
    )
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, name, artist FROM albums")).fetchall()
    if rows:
        bind.execute(
            sa.text("UPDATE albums SET match_key = :key WHERE id = :id"),
            [{"id": r.id, "key": _match_key(r.name, r.artist)} for r in rows],
        )
    op.create_index("ix_albums_match_key", "albums", ["match_key"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_albums_match_key", table_name="albums")
    op.drop_column("albums", "match_key")
