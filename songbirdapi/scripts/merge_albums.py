"""Merge a reviewed list of albums, one pair per line:

    <id of the album to merge away> <id of the album that survives>

Blank lines and lines starting with # are ignored. Look first, then run:

    python -m songbirdapi.scripts.merge_albums pairs.txt --dry-run
    python -m songbirdapi.scripts.merge_albums pairs.txt

Each pair goes through the same merge as the admin action. A pair whose albums
are gone (merged on an earlier run, say) is skipped, so a rerun is safe.
"""

import argparse
import asyncio
from collections.abc import Callable
from pathlib import Path

from sqlalchemy import func, select

from .. import albums, database
from ..models import Album, Song, SongShareToken
from ..settings import SongbirdServerConfig


def read_pairs(text: str) -> list[tuple[str, str]]:
    pairs = []
    for number, line in enumerate(text.splitlines(), 1):
        words = line.split()
        if not words or words[0].startswith("#"):
            continue
        if len(words) != 2:
            raise ValueError(f"line {number}: expected two album ids, got {line!r}")
        pairs.append((words[0], words[1]))
    return pairs


def _title(song: Song) -> str:
    return albums.clean((song.properties or {}).get("trackName")) or song.uuid


def _describe(label: str, album: Album) -> str:
    return (
        f"  {label}: {album.name!r} by {album.artist!r}"
        f" ({album.provider or 'no provider'}, {album.id})"
    )


async def _preview(merged_id: str, survivor_id: str, say: Callable) -> int | None:
    """Print what merging the pair would do. Returns the songs it would move,
    or None when it would be skipped. Changes nothing."""
    async with database.session_scope() as db:
        gone = await albums.get_album(db, merged_id)
        survivor = await albums.get_album(db, survivor_id)
        if gone is None or survivor is None or merged_id == survivor_id:
            say(f"skip {merged_id} -> {survivor_id}: not two existing albums")
            return None
        say(f"merge {merged_id} -> {survivor_id}")
        say(_describe("away", gone))
        say(_describe("keep", survivor))
        songs = {}
        for album_id in (merged_id, survivor_id):
            rows = await db.execute(
                select(Song).where(Song.album_id == album_id).order_by(Song.uuid)
            )
            songs[album_id] = list(rows.scalars().all())
        links = await db.scalar(
            select(func.count()).where(SongShareToken.album_id == merged_id)
        )
        say(f"  songs to move: {len(songs[merged_id])}")
        for song in songs[merged_id]:
            say(f"    {_title(song)}")
        say(f"  share links to move: {links}")
        both = {_title(s).lower() for s in songs[merged_id]} & {
            _title(s).lower() for s in songs[survivor_id]
        }
        if both:
            say(f"  same title on both: {', '.join(sorted(both))}")
        for album in (gone, survivor):
            if albums.name_has_no_letters(album.name):
                say(f"  matched by its name as written only: {album.name!r}")
        return len(songs[merged_id])


async def run(
    pairs: list[tuple[str, str]], dry_run: bool, say: Callable = print
) -> tuple[int, int, int]:
    """Returns (pairs merged, or that would be; pairs skipped; songs moved)."""
    merged = skipped = moved = 0
    for merged_id, survivor_id in pairs:
        if dry_run:
            count = await _preview(merged_id, survivor_id, say)
        else:
            count = None
            try:
                async with database.session_scope() as db:
                    done = await albums.merge(db, merged_id, survivor_id, None)
            except (albums.MergeRefused, albums.AlbumGone) as e:
                say(f"skip {merged_id} -> {survivor_id}: {e}")
            else:
                count = len(done.song_ids)
                say(
                    f"merged {merged_id} -> {survivor_id}: {count} songs,"
                    f" {done.share_links} share links"
                )
                for path in await albums.retag_files(done.song_ids):
                    say(f"  could not retag {path}")
        if count is None:
            skipped += 1
        else:
            merged += 1
            moved += count
    verb = "would merge" if dry_run else "merged"
    say(f"{verb} {merged} pairs ({moved} songs), skipped {skipped}")
    return merged, skipped, moved


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pairs", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    pairs = read_pairs(args.pairs.read_text())
    database.init_engine(SongbirdServerConfig().postgres_dsn)  # pyright: ignore
    try:
        await run(pairs, args.dry_run)
    finally:
        await database.dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
