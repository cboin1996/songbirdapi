"""Merge a reviewed list of albums, one pair per line:

    <id of the album to merge away> <id of the album that survives>

Blank lines and lines starting with # are ignored. Look first, then run:

    python -m songbirdapi.scripts.merge_albums pairs.txt --dry-run
    python -m songbirdapi.scripts.merge_albums pairs.txt

Each pair goes through the same merge as the admin action, and its songs' files
are retagged straight after. A pair already merged (on an earlier run, say) is
skipped, so a rerun is safe. A survivor merged away by an earlier pair means
the album it went into. The dry run counts as if the earlier pairs had run.

If a run stopped before its files were retagged, retag them:

    python -m songbirdapi.scripts.merge_albums pairs.txt --retag
"""

import argparse
import asyncio
import unicodedata
from collections.abc import Callable
from pathlib import Path

from sqlalchemy import func, select

from .. import albums, database
from ..models import Album, AlbumMerge, Song, SongShareToken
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


def _safe(text: str) -> str:
    """Printable as is: control and format characters (a terminal escape, a
    direction override) shown as their code instead."""
    return "".join(
        f"\\u{ord(c):04x}" if unicodedata.category(c).startswith("C") else c
        for c in text
    )


def _title(song: Song) -> str:
    return _safe(albums.clean((song.properties or {}).get("trackName")) or song.uuid)


def _describe(label: str, album: Album) -> str:
    return (
        f"  {label}: {_safe(album.name)!r} by {_safe(album.artist)!r}"
        f" ({album.provider or 'no provider'}, {album.id})"
    )


async def _already_merged(db, merged_id: str) -> str | None:
    """The album an earlier merge sent this one to, if any."""
    return await db.scalar(
        select(AlbumMerge.survivor_id).where(AlbumMerge.merged_id == merged_id)
    )


class _Plan:
    """The dry run's view: albums merged by earlier pairs of this run, and the
    songs that would have moved onto each album."""

    def __init__(self) -> None:
        self.merged_into: dict[str, str] = {}
        self.moved_onto: dict[str, list[str]] = {}

    def survivor(self, album_id: str) -> str:
        while album_id in self.merged_into:
            album_id = self.merged_into[album_id]
        return album_id


async def _preview(
    merged_id: str, survivor_id: str, plan: _Plan, say: Callable
) -> int | None:
    """Print what merging the pair would do, after the pairs before it. Returns
    the songs it would move, or None when it would be skipped. Changes nothing."""
    async with database.session_scope() as db:
        refusal = albums.check_pair(merged_id, survivor_id)
        earlier = plan.merged_into.get(merged_id) or await _already_merged(
            db, merged_id
        )
        survivor_id = plan.survivor(await albums.resolve_id(db, survivor_id))
        gone = await albums.get_album(db, merged_id)
        survivor = await albums.get_album(db, survivor_id)
        if refusal or earlier or merged_id == survivor_id:
            reason = refusal or f"already merged into {plan.survivor(earlier or '')}"
            say(f"skip {merged_id} -> {survivor_id}: {reason}")
            return None
        if gone is None or survivor is None:
            say(f"skip {merged_id} -> {survivor_id}: album not found")
            return None
        say(f"merge {merged_id} -> {survivor_id}")
        say(_describe("away", gone))
        say(_describe("keep", survivor))
        titles = {}
        for album_id in (merged_id, survivor_id):
            rows = await db.execute(
                select(Song).where(Song.album_id == album_id).order_by(Song.uuid)
            )
            titles[album_id] = [_title(s) for s in rows.scalars().all()]
            titles[album_id] += plan.moved_onto.get(album_id, [])
        links = (
            (
                await db.execute(
                    select(SongShareToken.token)
                    .where(SongShareToken.album_id == merged_id)
                    .order_by(SongShareToken.token)
                )
            )
            .scalars()
            .all()
        )
        say(f"  songs to move: {len(titles[merged_id])}")
        for title in titles[merged_id]:
            say(f"    {title}")
        # The start of each link only: a whole token opens the album.
        shown = ", ".join(f"{token[:6]}…" for token in links)
        say(f"  share links to move: {len(links)}" + (f" ({shown})" if links else ""))
        both = {t.lower() for t in titles[merged_id]} & {
            t.lower() for t in titles[survivor_id]
        }
        if both:
            say(f"  same title on both: {', '.join(sorted(both))}")
        for album in (gone, survivor):
            for part in (album.name, album.artist):
                if part and albums.name_has_no_letters(part):
                    say(f"  matched by {_safe(part)!r} as written only")
        plan.merged_into[merged_id] = survivor_id
        plan.moved_onto.setdefault(survivor_id, []).extend(titles[merged_id])
        plan.moved_onto.pop(merged_id, None)
        return len(titles[merged_id])


async def _merge(
    merged_id: str, survivor_id: str, say: Callable, unwritten: list[str]
) -> int | None:
    """Merge the pair and retag its files. Returns the songs moved, or None when
    skipped or failed; a failure is reported and the run carries on."""
    try:
        async with database.session_scope() as db:
            survivor_id = await albums.resolve_id(db, survivor_id)
            done = await albums.merge(db, merged_id, survivor_id, None)
    except (albums.MergeRefused, albums.AlbumGone) as e:
        say(f"skip {merged_id} -> {survivor_id}: {e}")
        return None
    except Exception as e:
        say(f"FAILED {merged_id} -> {survivor_id}: {_safe(repr(e))}")
        return None
    say(
        f"merged {merged_id} -> {survivor_id}: {len(done.song_ids)} songs,"
        f" {done.share_links} share links"
    )
    for path in await albums.retag_files(done.song_ids):
        say(f"  could not retag {_safe(path)}")
        unwritten.append(path)
    return len(done.song_ids)


async def _retag(merged_id: str, say: Callable, unwritten: list[str]) -> int | None:
    """Retag the files of the album an earlier run merged this one into."""
    async with database.session_scope() as db:
        if not await _already_merged(db, merged_id):
            say(f"skip {merged_id}: not merged yet")
            return None
        survivor_id = await albums.resolve_id(db, merged_id)
        song_ids = list(
            (
                await db.execute(select(Song.uuid).where(Song.album_id == survivor_id))
            ).scalars()
        )
    failed = await albums.retag_files(song_ids)
    say(f"retagged {survivor_id}: {len(song_ids) - len(failed)} of {len(song_ids)}")
    for path in failed:
        say(f"  could not retag {_safe(path)}")
        unwritten.append(path)
    return len(song_ids)


async def run(
    pairs: list[tuple[str, str]],
    dry_run: bool,
    say: Callable = print,
    retag: bool = False,
) -> tuple[int, int, int]:
    """Returns (pairs merged, or that would be, or retagged; pairs skipped;
    songs moved or retagged)."""
    merged = skipped = moved = 0
    plan = _Plan()
    unwritten: list[str] = []
    for merged_id, survivor_id in pairs:
        if retag:
            count = await _retag(merged_id, say, unwritten)
        elif dry_run:
            count = await _preview(merged_id, survivor_id, plan, say)
        else:
            count = await _merge(merged_id, survivor_id, say, unwritten)
        if count is None:
            skipped += 1
        else:
            merged += 1
            moved += count
    verb = "retagged" if retag else "would merge" if dry_run else "merged"
    summary = f"{verb} {merged} pairs ({moved} songs), skipped {skipped}"
    if unwritten:
        summary += f", {len(unwritten)} files not retagged"
    say(summary)
    return merged, skipped, moved


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pairs", type=Path)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true")
    action.add_argument(
        "--retag", action="store_true", help="retag the files of merged pairs"
    )
    args = parser.parse_args()
    pairs = read_pairs(args.pairs.read_text())
    database.init_engine(SongbirdServerConfig().postgres_dsn)  # pyright: ignore
    try:
        await run(pairs, args.dry_run, retag=args.retag)
    finally:
        await database.dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
