"""Put every song that has an album name but no album on its album.

The albums migration does this once. Run it again after serving an older API
image against the migrated database (a rollback without a downgrade), because
that image writes tags without assigning albums:

    python -m songbirdapi.scripts.assign_albums
"""

import asyncio

from sqlalchemy import func, select

from .. import albums, database
from ..models import Song
from ..settings import SongbirdServerConfig


async def assign_missing() -> int:
    """Returns how many songs gained an album."""
    async with database.session_scope() as db:
        rows = await db.execute(
            select(Song)
            .where(
                Song.album_id.is_(None),
                func.coalesce(Song.properties["collectionName"].as_string(), "") != "",
            )
            .order_by(Song.created_at, Song.uuid)
        )
        assigned = 0
        for song in rows.scalars().all():
            await albums.assign_album(db, song)
            assigned += song.album_id is not None
            # One song's locks at a time.
            await db.commit()
        return assigned


async def main() -> None:
    database.init_engine(SongbirdServerConfig().postgres_dsn)  # pyright: ignore
    try:
        print(f"assigned {await assign_missing()} songs to albums")
    finally:
        await database.dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
