"""Which album a song is on, decided by the server from the song's tags.

Every place that writes a song's tags calls assign_album before committing, and
every place that moves a song off an album or deletes a song calls prune_album
after committing. The migration that backfilled existing songs repeats the key
rules below in SQL; keep the two in step (the backfill parity test checks it).
"""

import re
import unicodedata
import uuid

from sqlalchemy import delete, exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Album, Song

ITUNES = "itunes"

_VALID_PROVIDER_ID = re.compile(r"^[1-9][0-9]*$")
# A featured-artist credit at the end of the track artist: "X feat. Y",
# "X ft. Y", "X featuring Y", or the same inside brackets. It must follow
# whitespace or an opening bracket, so "Daft Punk" keeps its "ft".
_FEATURE = re.compile(
    r"(?:\s+|\s*[(\[]\s*)(?:feat\.?|ft\.?|featuring)\s+.*$", re.IGNORECASE
)


def clean(value) -> str:
    """Trimmed, NFC-normalised text; '' for anything empty or missing."""
    if value is None:
        return ""
    return unicodedata.normalize("NFC", str(value)).strip()


def provider_id_of(properties: dict) -> str | None:
    """The iTunes album ID, or None when the tag holds no real ID ('' or '0')."""
    value = clean(properties.get("collectionId"))
    return value if _VALID_PROVIDER_ID.match(value) else None


def album_artist_of(properties: dict) -> str:
    album_artist = clean(properties.get("collectionArtistName"))
    if album_artist:
        return album_artist
    return clean(_FEATURE.sub("", clean(properties.get("artistName"))))


def _track_count_of(properties: dict) -> int | None:
    try:
        count = int(properties.get("trackCount") or 0)
    except (TypeError, ValueError):
        return None
    return count if count > 0 else None


async def _find(db: AsyncSession, provider_id: str | None, name: str, artist: str):
    """The album's id, locked against deletion until this transaction ends."""
    stmt = select(Album.id).with_for_update(key_share=True)
    if provider_id:
        stmt = stmt.where(Album.provider == ITUNES, Album.provider_id == provider_id)
    else:
        stmt = stmt.where(
            Album.provider.is_(None),
            func.lower(Album.name) == func.lower(name),
            func.lower(Album.artist) == func.lower(artist),
        )
    return (await db.execute(stmt)).scalar_one_or_none()


async def find_or_create_album(db: AsyncSession, properties: dict) -> str | None:
    """The album these tags put a song on, created if new. None: no album name.

    Two songs of a new album tagged at once both try to insert; the unique
    indexes let one win and the other reads its row. The row is locked
    (KEY SHARE) so prune_album can't delete it before this transaction's song
    points at it. Must run inside the caller's transaction, before its commit.
    """
    name = clean(properties.get("collectionName"))
    if not name:
        return None
    provider_id = provider_id_of(properties)
    artist = album_artist_of(properties)
    for _ in range(3):
        found = await _find(db, provider_id, name, artist)
        if found:
            return found
        await db.execute(
            insert(Album)
            .values(
                id=str(uuid.uuid4()),
                name=name,
                artist=artist,
                provider=ITUNES if provider_id else None,
                provider_id=provider_id,
                track_count=_track_count_of(properties) if provider_id else None,
            )
            .on_conflict_do_nothing()
        )
    raise RuntimeError(f"could not find or create album {name!r}")


async def assign_album(db: AsyncSession, song: Song) -> str | None:
    """Point the song at the album its tags name. Returns the album it left.

    Call before committing the song; call prune_album on the returned id after.
    """
    previous = song.album_id
    song.album_id = await find_or_create_album(db, song.properties or {})
    return previous if previous != song.album_id else None


async def prune_album(db: AsyncSession, album_id: str | None) -> None:
    """Delete the album if no song points at it any more. Commits.

    Counts every song, including ones in no library (the editor's hidden
    copies), so an album is never deleted while a row still references it.
    The row lock waits for any transaction that just assigned a song to the
    album; the delete then runs with a fresh snapshot that sees that song.
    """
    if not album_id:
        return
    locked = await db.execute(
        select(Album.id).where(Album.id == album_id).with_for_update()
    )
    if locked.scalar_one_or_none() is None:
        await db.commit()
        return
    await db.execute(
        delete(Album).where(
            Album.id == album_id,
            ~exists().where(Song.album_id == album_id),
        )
    )
    await db.commit()
