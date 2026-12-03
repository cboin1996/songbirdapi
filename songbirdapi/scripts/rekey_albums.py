"""Bring every album's match key up to date.

The albums migration fills the keys once. An older API image (a rollback
without a downgrade, or the old container still serving while the migration
runs) writes albums with no key, so run this after rolling forward:

    python -m songbirdapi.scripts.rekey_albums
"""

import asyncio

from sqlalchemy import select

from .. import albums, database
from ..models import Album
from ..settings import SongbirdServerConfig


async def rekey() -> int:
    """Returns how many albums got a new key."""
    async with database.session_scope() as db:
        rows = await db.execute(select(Album).order_by(Album.id).with_for_update())
        changed = 0
        for album in rows.scalars().all():
            key = albums.match_key(album.name, album.artist)
            if album.match_key != key:
                album.match_key = key
                changed += 1
        await db.commit()
        return changed


async def main() -> None:
    database.init_engine(SongbirdServerConfig().postgres_dsn)  # pyright: ignore
    try:
        print(f"rekeyed {await rekey()} albums")
    finally:
        await database.dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
