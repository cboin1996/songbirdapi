"""Which album a song is on, decided by the server from the song's tags.

Every place that writes a song's tags calls assign_album before committing, and
every place that moves a song off an album or deletes a song calls prune_album
after committing. The migration that backfilled existing songs repeats the key
rules below in SQL; keep the two in step (the backfill parity test checks it).
Albums are matched on match_key, which a later migration filled in.
"""

import asyncio
import math
import re
import unicodedata
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, event, exists, func, literal_column, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from . import database
from .file_tags import write_album_tags
from .models import Album, AlbumMerge, ErrorLog, Song, SongShareToken, UserSong

ITUNES = "itunes"

_VALID_PROVIDER_ID = re.compile(r"^[1-9][0-9]*$")
# A featured-artist credit at the end of the track artist: "X feat. Y",
# "X ft. Y", "X featuring Y", or the same inside brackets. It must follow
# whitespace or an opening bracket, so "Daft Punk" keeps its "ft".
_FEATURE = re.compile(
    r"(?:\s+|\s*[(\[]\s*)(?:feat\.?|ft\.?|featuring)\s+.*$", re.IGNORECASE
)


# Joiners stay: emoji sequences and Persian words need them.
_KEPT_FORMAT = {"\u200c", "\u200d"}


def clean(value) -> str:
    """Trimmed, NFC-normalised text without invisible format characters
    (direction overrides, zero-width spaces); '' for anything empty or missing."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFC", str(value))
    text = "".join(
        c for c in text if c in _KEPT_FORMAT or unicodedata.category(c) != "Cf"
    )
    return text.strip()


def provider_id_of(properties: dict) -> str | None:
    """The iTunes album ID, or None when the tag holds no real ID ('' or '0')."""
    value = clean(properties.get("collectionId"))
    return value if _VALID_PROVIDER_ID.match(value) else None


_EP_SUFFIX = re.compile(r"\s*[-\u2013\u2014]\s*(?:ep|single)$")
_LEADING_THE = re.compile(r"^the\s+")


def _key_part(text: str) -> str:
    """Lower case, no leading "the", "&" as "and", letters and digits only.

    Accents go from Latin letters only: in other scripts a combining mark
    makes a different letter. A part with no letters or digits at all (an
    album called "+") is kept as written, so such names stay apart.
    """
    written = clean(text).casefold()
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


def match_key(name: str, artist: str) -> str:
    """What two spellings of one album share. Edition words stay in it, so a
    deluxe edition is another album. The albums migration holds a frozen copy."""
    written = clean(name).casefold()
    # "- EP" alone is the title, not a suffix.
    title = _EP_SUFFIX.sub("", written) or written
    return f"{_key_part(title)}\x1f{_key_part(artist)}"


def name_has_no_letters(name: str) -> bool:
    """A name of symbols only, which matches nothing but itself as written."""
    return not any(c.isalnum() for c in clean(name))


def set_names(album: Album, name: str, artist: str) -> None:
    """The one way to rename an album: its key follows."""
    album.name, album.artist = name, artist
    album.match_key = match_key(name, artist)


def album_artist_of(properties: dict) -> str:
    album_artist = clean(properties.get("collectionArtistName"))
    if album_artist:
        return album_artist
    return clean(_FEATURE.sub("", clean(properties.get("artistName"))))


_TRACK_COUNT_DIGITS = re.compile(r"[0-9]{1,4}")


def _track_count_of(properties: dict) -> int | None:
    """A positive whole number up to 9999: a JSON number with no fraction, or a
    string of digits (trimmed). Anything else is no count."""
    value = properties.get("trackCount")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        whole = math.isfinite(value) and value == int(value)
        count = int(value) if whole and value <= 9999 else 0
    elif isinstance(value, str) and _TRACK_COUNT_DIGITS.fullmatch(value.strip()):
        count = int(value.strip())
    else:
        count = 0
    return count if count > 0 else None


def _disc_count(properties: dict) -> int:
    return _int(properties.get("discCount"), 1)


def _on_multi_disc(properties: dict) -> bool:
    return _disc_count(properties) > 1 or _int(properties.get("discNumber"), 1) > 1


def tagged_track_count(songs: list[dict | None]) -> int | None:
    """How many tracks an album with no stored count has, going by the tags of the
    songs listed on it. Tag counts are per disc, so the discs' counts are added.
    None unless they can be trusted: the songs agree on how many discs there are,
    every disc has a song, a disc's counts are all the same, and it holds no more
    songs than that nor one twice, which would pass for a whole album."""
    tags = [p or {} for p in songs]
    disc_counts = {_disc_count(p) for p in tags}
    if len(disc_counts) != 1:
        return None
    discs: dict[int, list[dict]] = {}
    for p in tags:
        discs.setdefault(_int(p.get("discNumber"), 1), []).append(p)
    if set(discs) != set(range(1, max(disc_counts.pop(), 1) + 1)):
        return None
    total = 0
    for on_disc in discs.values():
        counts = {c for c in map(_track_count_of, on_disc) if c}
        if len(counts) != 1:
            return None
        count = counts.pop()
        names = {clean(p.get("trackName")).casefold() for p in on_disc}
        if not len(names) == len(on_disc) <= count:
            return None
        total += count
    return total


async def _find(db: AsyncSession, provider_id: str | None, key: str):
    """The album's id, locked against deletion until this transaction ends.
    Of several plain albums sharing a key, the oldest."""
    stmt = select(Album.id).with_for_update(key_share=True)
    if provider_id:
        stmt = stmt.where(Album.provider == ITUNES, Album.provider_id == provider_id)
    else:
        stmt = (
            stmt.where(Album.provider.is_(None), Album.match_key == key)
            .order_by(Album.created_at, Album.id)
            .limit(1)
        )
    return (await db.execute(stmt)).scalar_one_or_none()


# A chain longer than this is not followed. There are no cycles: a merged album
# is deleted and ids are never reused.
_MAX_MERGE_CHAIN = 10


async def resolve_id(db: AsyncSession, album_id: str) -> str:
    """The id of the album this one lives on in, through the merge records.
    Everything that takes an album id goes through here."""
    for _ in range(_MAX_MERGE_CHAIN):
        survivor = (
            await db.execute(
                select(AlbumMerge.survivor_id).where(AlbumMerge.merged_id == album_id)
            )
        ).scalar_one_or_none()
        if survivor is None:
            break
        album_id = survivor
    return album_id


async def _locked(db: AsyncSession, album_id: str) -> Album | None:
    """The album, locked against deletion until this transaction ends."""
    result = await db.execute(
        select(Album).where(Album.id == album_id).with_for_update(key_share=True)
    )
    return result.scalar_one_or_none()


def _seen_by(owner_id: str | None):
    """The albums a song's owner may join or take over: for a public song
    (no owner), those with a public song; otherwise those its owner can see."""
    if owner_id is None:
        return exists().where(Song.album_id == Album.id, Song.owner_id.is_(None))
    return _visible_to(owner_id)


async def _merged(db: AsyncSession, where, owner_id: str | None) -> str | None:
    """The survivor of the latest merge record matching `where`, locked, if the
    song's owner can see it; None otherwise (the song gets an album of its own)."""
    merged = await db.execute(
        select(AlbumMerge.merged_id)
        .where(where)
        .order_by(AlbumMerge.merged_at.desc())
        .limit(1)
    )
    merged_id = merged.scalar_one_or_none()
    if merged_id is None:
        return None
    survivor = await _locked(db, await resolve_id(db, merged_id))
    if survivor is None:
        return None
    seen = await db.execute(
        select(Album.id).where(Album.id == survivor.id, _seen_by(owner_id))
    )
    return survivor.id if seen.scalar_one_or_none() else None


async def _merged_itunes(
    db: AsyncSession, provider_id: str, owner_id: str | None
) -> str | None:
    """Where the songs of a merged-away iTunes album now go."""
    where = (AlbumMerge.merged_provider == ITUNES) & (
        AlbumMerge.merged_provider_id == provider_id
    )
    return await _merged(db, where, owner_id)


async def _merged_key(db: AsyncSession, key: str, owner_id: str | None) -> str | None:
    """Where songs spelled like a merged-away album now go, so a merge also
    catches the spelling it removed."""
    return await _merged(db, AlbumMerge.merged_match_key == key, owner_id)


async def lock_key(db: AsyncSession, key: str) -> None:
    """Held until the transaction ends: one creator per key at a time."""
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))


async def _promote(
    db: AsyncSession,
    provider_id: str,
    key: str,
    count: int | None,
    owner_id: str | None,
) -> str | None:
    """The plain album with this key becomes the iTunes album, keeping its
    songs and its name, so tagging one of them from iTunes makes no twin. Only
    one the song's owner can see: nobody takes over another's private album.
    The oldest, if several. Held under the key's lock."""
    album = (
        await db.execute(
            select(Album)
            .where(Album.provider.is_(None), Album.match_key == key, _seen_by(owner_id))
            .order_by(Album.created_at, Album.id)
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if album is None:
        return None
    album.provider, album.provider_id, album.track_count = ITUNES, provider_id, count
    return album.id


async def _itunes_by_key(db: AsyncSession, song: Song) -> Album | None:
    """The oldest iTunes album matching the song's names, among those its owner
    can see: for a shared song, ones with a shared song,
    so nobody's private album names or numbers another's."""
    properties = song.properties or {}
    name = clean(properties.get("collectionName"))
    result = await db.execute(
        select(Album)
        .where(
            Album.provider == ITUNES,
            Album.match_key == match_key(name, album_artist_of(properties)),
            _seen_by(song.owner_id),
        )
        .order_by(Album.created_at, Album.id)
        .limit(1)
        .with_for_update(key_share=True, of=Album)
    )
    return result.scalar_one_or_none()


async def find_or_create_album(
    db: AsyncSession, properties: dict, owner_id: str | None = None
) -> str | None:
    """The album these tags put a song on, created if new. None: no album name.
    `owner_id` is the song's owner (None: a public song); it limits which
    albums the song may take over or follow a merge to.

    Two songs of a new album tagged at once: the lock on its key lets one
    create it while the other waits, then finds it. The row is locked
    (KEY SHARE) so prune_album can't delete it before this transaction's song
    points at it. Must run inside the caller's transaction, before its commit.
    """
    name = clean(properties.get("collectionName"))
    if not name:
        return None
    provider_id = provider_id_of(properties)
    artist = album_artist_of(properties)
    key = match_key(name, artist)
    # A multi-disc song counts only its disc: the album page asks iTunes instead.
    track_count = None
    if provider_id and not _on_multi_disc(properties):
        track_count = _track_count_of(properties)
    # An album already there needs no lock; creating or promoting one does.
    found = await _find(db, provider_id, key)
    if found:
        return found
    await lock_key(db, key)
    for _ in range(3):
        found = await _find(db, provider_id, key)
        if found:
            return found
        if provider_id:
            survivor = await _merged_itunes(db, provider_id, owner_id)
            if survivor:
                return survivor
            promoted = await _promote(db, provider_id, key, track_count, owner_id)
            if promoted:
                return promoted
        else:
            survivor = await _merged_key(db, key, owner_id)
            if survivor:
                return survivor
        inserted = await db.execute(
            insert(Album)
            .values(
                id=str(uuid.uuid4()),
                name=name,
                artist=artist,
                match_key=key,
                provider=ITUNES if provider_id else None,
                provider_id=provider_id,
                track_count=track_count,
            )
            .on_conflict_do_nothing()
            .returning(Album.id)
        )
        if inserted.scalar_one_or_none() is None and not provider_id:
            stale = await _rekey_same_name(db, name, artist, key)
            if stale:
                return stale
    raise RuntimeError(f"could not find or create album {name!r}")


async def _rekey_same_name(
    db: AsyncSession, name: str, artist: str, key: str
) -> str | None:
    """The plain album the exact-name index says already exists, its key
    brought up to date. An older API writes albums with no key (''), and an
    album the key lookup can't see would otherwise block every insert."""
    album = (
        await db.execute(
            select(Album)
            .where(
                Album.provider.is_(None),
                func.lower(Album.name) == name.lower(),
                func.lower(Album.artist) == artist.lower(),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if album is None:
        return None
    album.match_key = key
    return album.id


async def _join_itunes(db: AsyncSession, song: Song) -> str | None:
    """Put a song with no iTunes id on the iTunes album its names match, if
    there is one, and stamp that album's tags on it. Holds the key's lock either
    way, so an iTunes album being made for these names right now is seen."""
    properties = song.properties or {}
    name = clean(properties.get("collectionName"))
    if not name or provider_id_of(properties):
        return None
    # Found: its row lock holds it. Missed: wait out anyone making it now.
    album = await _itunes_by_key(db, song)
    if album is None:
        await lock_key(db, match_key(name, album_artist_of(properties)))
        album = await _itunes_by_key(db, song)
    if album is None:
        return None
    _stamp(db, song, album)
    return album.id


def _stamp(db: AsyncSession, song: Song, album: Album) -> None:
    """Write the album's tags on the song, so later edits keep it there. The
    file gets the name and artist (it has no place for the iTunes id) once the
    transaction commits: not under the locks, and not at all on a rollback."""
    before = song.properties or {}
    after = {**before, **tags_for_album(album)}
    song.properties = after
    renamed = any(
        clean(before.get(k)) != after[k]
        for k in ("collectionName", "collectionArtistName")
    )
    if renamed and song.file_path:
        writes = db.sync_session.info.setdefault(_FILE_WRITES, [])
        writes.append((song.file_path, album.name, album.artist))


# Album tags owed to files by a transaction, written when it commits.
_FILE_WRITES = "album_file_writes"
_writing: set[asyncio.Task] = set()


@event.listens_for(Session, "after_commit")
def _write_after_commit(session: Session) -> None:
    owed = session.info.pop(_FILE_WRITES, None)
    if owed:
        task = asyncio.get_running_loop().create_task(
            _write_files(owed, "albums/stamp")
        )
        _writing.add(task)
        task.add_done_callback(_writing.discard)


@event.listens_for(Session, "after_rollback")
def _forget_after_rollback(session: Session) -> None:
    session.info.pop(_FILE_WRITES, None)


async def file_writes_done() -> None:
    """Wait for album tags owed to files (tests, and shutdown)."""
    while _writing:
        await asyncio.gather(*list(_writing), return_exceptions=True)


async def _write_files(owed: list[tuple[str, str, str]], where: str) -> list[str]:
    """Write (file, album, album artist) into each file. Returns the files that
    couldn't be written, each also put in the error log."""
    failed = [
        path
        for path, name, artist in owed
        if not await asyncio.to_thread(write_album_tags, path, name, artist)
    ]
    if failed:
        async with database.session_scope() as db:
            for path in failed:
                db.add(
                    ErrorLog(
                        id=str(uuid.uuid4()),
                        level="error",
                        path=where,
                        message=f"could not write album tags to {path}",
                    )
                )
            await db.commit()
    return failed


async def assign_album(
    db: AsyncSession, song: Song, pinned: str | None = None
) -> str | None:
    """Point the song at the album its tags name. Returns the album it left.

    `pinned` is an album the editor picked: the song goes on exactly that
    album while it exists (its tags were written from it, so they name it
    too, except for an old album whose stored artist the tags can't
    reproduce). Call before committing the song; call prune_album on the
    returned id after.
    """
    previous = song.album_id
    # The song's row is written at commit, after every lock is held: a merge
    # takes the album locks first and then writes its songs.
    with db.no_autoflush:
        song.album_id, chosen = await _resolve(db, song, pinned)
    if song.owner_id is None and song.album_id and not chosen:
        await name_from_public(db, song.album_id, [song])
    return previous if previous != song.album_id else None


async def _resolve(
    db: AsyncSession, song: Song, pinned: str | None
) -> tuple[str | None, str | None]:
    """(the album the song goes on, the pinned one if it was used)."""
    if pinned:
        album = await _locked(db, pinned)
        if album:
            return album.id, album.id
        # Merged away since it was picked (or being merged just now, which the
        # lock above waited for): its songs' tags are the survivor's.
        survivor = await resolve_id(db, pinned)
        album = await _locked(db, survivor) if survivor != pinned else None
        if album:
            _stamp(db, song, album)
            return album.id, album.id
    joined = await _join_itunes(db, song)
    if joined:
        return joined, None
    properties = song.properties or {}
    album_id = await find_or_create_album(db, properties, song.owner_id)
    if album_id:
        album = await _locked(db, album_id)
        # It was merged into this one: the song takes the survivor's tags.
        if album and _merged_from(properties, album):
            _stamp(db, song, album)
    return album_id, None


def _merged_from(properties: dict, album: Album) -> bool:
    """The song's tags name another album than the one it landed on."""
    wanted = provider_id_of(properties)
    if wanted:
        return album.provider_id != wanted
    name = clean(properties.get("collectionName"))
    return album.match_key != match_key(name, album_artist_of(properties))


async def name_from_public(db: AsyncSession, album_id: str, joined: list[Song]) -> None:
    """When `joined` are the only public songs on a provider album, the album
    takes the oldest one's name and artist. A provider album is keyed by its ID
    alone, so until then whoever tagged first (maybe privately) named it.
    The caller commits."""
    if not joined:
        return
    others = (
        select(Song.uuid)
        .where(
            Song.album_id == album_id,
            Song.owner_id.is_(None),
            Song.uuid.not_in([s.uuid for s in joined]),
        )
        .exists()
    )
    album = (
        await db.execute(
            select(Album).where(Album.id == album_id, Album.provider == ITUNES, ~others)
        )
    ).scalar_one_or_none()
    if album is None:
        return
    first = min(joined, key=lambda s: (s.created_at is None, s.created_at, s.uuid))
    properties = first.properties or {}
    name = clean(properties.get("collectionName"))
    if name:
        set_names(album, name, album_artist_of(properties))


def tags_for_album(album: Album) -> dict:
    """The three album tags, written as a set, that put a song on `album`."""
    return {
        "collectionName": album.name,
        "collectionArtistName": album.artist,
        "collectionId": album.provider_id or "",
    }


def tags_for_new_album(name: str, artist: str, provider_id: str | None = None) -> dict:
    """A new album's tags; an album picked from iTunes keeps its collection id."""
    return {
        "collectionName": clean(name),
        "collectionArtistName": clean(artist),
        "collectionId": provider_id or "",
    }


def _visible_to(user_id: str):
    """An album is visible with a public song on it, or a song in the user's library."""
    in_library = exists().where(
        UserSong.song_id == Song.uuid, UserSong.user_id == user_id
    )
    return exists().where(
        Song.album_id == Album.id, or_(Song.owner_id.is_(None), in_library)
    )


async def visible_album(db: AsyncSession, user_id: str, album_id: str) -> Album | None:
    """The album at this id, or the one it was merged into, if you can see it."""
    album_id = await resolve_id(db, album_id)
    result = await db.execute(
        select(Album).where(Album.id == album_id, _visible_to(user_id))
    )
    return result.scalar_one_or_none()


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# Matches the trigram index's expression exactly, so the planner can use it.
_SEARCH_TEXT = Album.name.op("||")(literal_column("' '")).op("||")(Album.artist)


async def search_visible(
    db: AsyncSession, user_id: str, query: str, limit: int, offset: int
) -> tuple[list[Album], bool]:
    """Visible albums whose "name artist" contains the query, by name.

    Returns one page and whether more follow.
    """
    stmt = select(Album).where(_visible_to(user_id))
    q = clean(query)
    if q:
        stmt = stmt.where(_SEARCH_TEXT.ilike(f"%{_like_escape(q)}%", escape="\\"))
    stmt = (
        stmt.order_by(func.lower(Album.name), func.lower(Album.artist), Album.id)
        .offset(offset)
        .limit(limit + 1)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return rows[:limit], len(rows) > limit


def _store_key(name: str, artist: str) -> str:
    """The key an iTunes search result would have as a songbird album."""
    return match_key(name, album_artist_of({"artistName": artist}))


# Which of several albums sharing a key answers: an iTunes one, then the oldest.
_KEY_ORDER = (Album.provider.is_(None), Album.created_at, Album.id)


async def match_visible(
    db: AsyncSession, user_id: str, wanted: list[tuple[str, str, str]]
) -> dict[str, str]:
    """Which store albums are on songbird: (provider_id, name, artist) each,
    answered as {provider_id: album id} for those you can see. By iTunes ID,
    else by match key. One query."""
    if not wanted:
        return {}
    keys = {pid: _store_key(name, artist) for pid, name, artist in wanted}
    rows = (
        (
            await db.execute(
                select(Album)
                .where(
                    _visible_to(user_id),
                    or_(
                        Album.provider_id.in_(list(keys)),
                        Album.match_key.in_(list(keys.values())),
                    ),
                )
                .order_by(*_KEY_ORDER)
            )
        )
        .scalars()
        .all()
    )
    by_id = {a.provider_id: a.id for a in rows if a.provider == ITUNES}
    by_key: dict[str, str] = {}
    for a in rows:
        by_key.setdefault(a.match_key, a.id)
    found = {}
    for pid, key in keys.items():
        album_id = by_id.get(pid) or by_key.get(key)
        if album_id:
            found[pid] = album_id
    return found


async def visible_by_key(
    db: AsyncSession, user_id: str, name: str, album_artist: str, track_artist: str
) -> Album | None:
    """The album you can see that a song tagged with these names would match."""
    if not clean(name):
        return None
    artist = album_artist_of(
        {"collectionArtistName": album_artist, "artistName": track_artist}
    )
    result = await db.execute(
        select(Album)
        .where(Album.match_key == match_key(name, artist), _visible_to(user_id))
        .order_by(*_KEY_ORDER)
        .limit(1)
    )
    return result.scalar_one_or_none()


def same_name(a: Album, name: str, artist: str) -> bool:
    """Whether a store album's names are this album's, however they're spelled."""
    return _store_key(name, artist) == match_key(a.name, a.artist)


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


# --- merging ------------------------------------------------------------------


class MergeRefused(ValueError):
    """The two are the same album."""


class AlbumGone(LookupError):
    """One of the two albums doesn't exist."""


@dataclass
class Merged:
    survivor_id: str
    name: str
    artist: str
    song_ids: list[str]
    share_links: int


def check_pair(merged_id: str, survivor_id: str) -> str | None:
    """Why this pair can't be merged, before looking at the albums; None if it may."""
    if merged_id == survivor_id:
        return "an album can't be merged into itself"
    return None


async def merge(
    db: AsyncSession, merged_id: str, survivor_id: str, user_id: str | None
) -> Merged:
    """Move everything on one album to another and delete it. Commits.

    The songs' files still name the old album: call retag_files after.
    """
    refusal = check_pair(merged_id, survivor_id)
    if refusal:
        raise MergeRefused(refusal)
    both = Album.id.in_([merged_id, survivor_id])
    # Keys in order, then rows by id: the order assignment locks in too. A
    # rename between reading the keys and locking the rows means the wrong key
    # is held: let go and start again.
    for _ in range(3):
        keys = set((await db.execute(select(Album.match_key).where(both))).scalars())
        for key in sorted(keys):
            await lock_key(db, key)
        rows = await db.execute(
            select(Album).where(both).order_by(Album.id).with_for_update()
        )
        found = {a.id: a for a in rows.scalars().all()}
        if {a.match_key for a in found.values()} <= keys:
            break
        await db.rollback()
    else:
        raise RuntimeError("album names kept changing during the merge")
    if len(found) != 2:
        raise AlbumGone("album not found")
    gone, survivor = found[merged_id], found[survivor_id]

    # Every song, the editor's hidden last saves too. Read after the album is
    # locked, so one assigned to it a moment ago is here.
    songs = (
        (
            await db.execute(
                select(Song)
                .where(Song.album_id == gone.id)
                .order_by(Song.uuid)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for song in songs:
        song.properties = {**(song.properties or {}), **tags_for_album(survivor)}
        song.album_id = survivor.id
    # Before the delete, which would take the links with it.
    links = await db.execute(
        update(SongShareToken)
        .where(SongShareToken.album_id == gone.id)
        .values(album_id=survivor.id)
    )
    db.add(
        AlbumMerge(
            id=str(uuid.uuid4()),
            merged_id=gone.id,
            merged_name=gone.name,
            merged_artist=gone.artist,
            merged_provider=gone.provider,
            merged_provider_id=gone.provider_id,
            merged_match_key=gone.match_key,
            survivor_id=survivor.id,
            merged_by=user_id,
        )
    )
    # Earlier merges into the one going away now point at the survivor, so an
    # old id is always one step from its album.
    await db.execute(
        update(AlbumMerge)
        .where(AlbumMerge.survivor_id == gone.id)
        .values(survivor_id=survivor.id)
    )
    await db.flush()
    await db.execute(delete(Album).where(Album.id == gone.id))
    await db.commit()
    return Merged(
        survivor.id,
        survivor.name,
        survivor.artist,
        [s.uuid for s in songs],
        links.rowcount,
    )


async def retag_files(song_ids: list[str]) -> list[str]:
    """Write each song's album, as it is now, into its audio file. Returns the
    files that couldn't be written, each also put in the error log."""
    if not song_ids:
        return []
    async with database.session_scope() as db:
        rows = await db.execute(
            select(Song.file_path, Album.name, Album.artist)
            .join(Album, Album.id == Song.album_id)
            .where(Song.uuid.in_(song_ids), Song.file_path.is_not(None))
        )
        owed = [tuple(row) for row in rows.all()]
    return await _write_files(owed, "albums/merge")


# --- the catalog list: what album search and an opened search result show ---------


def _int(value, default: int) -> int:
    try:
        return int(str(value).split("/")[0])
    except (TypeError, ValueError):
        return default


def _track_key(song: Song) -> tuple:
    """Disc, then track, with untagged tracks last by title (as the web sorts)."""
    p = song.properties or {}
    track = _int(p.get("trackNumber"), 0)
    return (
        _int(p.get("discNumber"), 1),
        0 if track > 0 else 1,
        track,
        clean(p.get("trackName")).lower(),
        song.uuid,
    )


def _root(song: Song) -> str:
    return song.root_song_id or song.uuid


async def catalog_lists(
    db: AsyncSession, user_id: str, album_ids: list[str]
) -> dict[str, list[tuple[Song, bool]]]:
    """Each album's catalog list as (song, in the caller's library).

    1. the caller's library songs on the album;
    2. then public songs not in their library, skipping one when their library
       holds an edit of it (same root); the editor's hidden copies are never
       public, so they never show;
    3. public duplicates (an original and a published edit) collapse to one per
       (disc, track, lower-cased name), keeping the oldest.

    Two queries for any number of albums.
    """
    if not album_ids:
        return {}
    mine = (
        select(UserSong.song_id)
        .where(UserSong.song_id == Song.uuid, UserSong.user_id == user_id)
        .exists()
    )
    rows = (
        await db.execute(
            select(Song, mine.label("in_library")).where(
                Song.album_id.in_(album_ids), or_(Song.owner_id.is_(None), mine)
            )
        )
    ).all()
    public_roots = {_root(s) for s, had in rows if not had}
    had_roots: set[str] = set()
    if public_roots:
        root = func.coalesce(Song.root_song_id, Song.uuid)
        had_roots = set(
            (
                await db.execute(
                    select(root)
                    .join(UserSong, UserSong.song_id == Song.uuid)
                    .where(UserSong.user_id == user_id, root.in_(public_roots))
                )
            )
            .scalars()
            .all()
        )

    by_album: dict[str, list[tuple[Song, bool]]] = {}
    for s, had in rows:
        by_album.setdefault(s.album_id, []).append((s, had))
    lists: dict[str, list[tuple[Song, bool]]] = {}
    for album_id in album_ids:
        on_album = by_album.get(album_id, [])
        library = sorted((s for s, had in on_album if had), key=_track_key)
        public = [s for s, had in on_album if not had and _root(s) not in had_roots]
        lists[album_id] = [(s, True) for s in library] + [
            (s, False) for s in _collapse(public)
        ]
    return lists


def _collapse(public: list[Song]) -> list[Song]:
    """One song per (disc, track, lower-cased name), the oldest, in track order."""
    kept: dict[tuple, Song] = {}
    for s in sorted(public, key=lambda s: (s.created_at, s.uuid)):
        kept.setdefault(_number_and_name(s.properties or {}), s)
    return sorted(kept.values(), key=_track_key)


async def public_songs(db: AsyncSession, album_id: str) -> list[Song]:
    """What an album share link holds: every public song on it, duplicates collapsed."""
    rows = await db.execute(
        select(Song).where(Song.album_id == album_id, Song.owner_id.is_(None))
    )
    return _collapse(list(rows.scalars().all()))


async def add_songs_to_library(
    db: AsyncSession, user_id: str, song_ids: list[str]
) -> int:
    """Adds the songs the user doesn't have yet; returns how many were new.
    The caller commits."""
    if not song_ids:
        return 0
    result = await db.execute(
        insert(UserSong)
        .values([{"user_id": user_id, "song_id": sid} for sid in song_ids])
        .on_conflict_do_nothing()
        .returning(UserSong.song_id)
    )
    return len(result.all())


async def add_to_library(db: AsyncSession, user_id: str, album_id: str) -> int:
    """Adds the album's catalog songs the caller doesn't have. Returns how many."""
    listed = (await catalog_lists(db, user_id, [album_id]))[album_id]
    added = await add_songs_to_library(
        db, user_id, [s.uuid for s, had in listed if not had]
    )
    await db.commit()
    return added


def _number_and_name(p: dict) -> tuple[int, int, str]:
    return (
        _int(p.get("discNumber"), 1),
        _int(p.get("trackNumber"), 0),
        clean(p.get("trackName")).lower(),
    )


def _number_and_key(p: dict) -> tuple[int, int, str]:
    disc, number, name = _number_and_name(p)
    return disc, number, _key_part(name)


def missing_tracks(provider_tracks: list[dict], catalog: list[Song]) -> list[dict]:
    """Provider tracks no catalog song stands for.

    A track is there when a catalog song has its (disc, track); when either
    side's track number is 0, a song whose name matches as album names do.
    """
    have = [_number_and_key(s.properties or {}) for s in catalog]
    numbered = {(d, t) for d, t, _ in have if t > 0}
    names_any = {n for _, _, n in have}
    names_unnumbered = {n for _, t, n in have if t == 0}
    missing = []
    for track in provider_tracks:
        disc, number, name = _number_and_key(track)
        if number > 0 and (disc, number) in numbered:
            continue
        if number == 0 and name in names_any:
            continue
        if number > 0 and name in names_unnumbered:
            continue
        missing.append(track)
    return missing


async def set_track_count(db: AsyncSession, album: Album, count: int | None) -> None:
    """The provider's count wins over the tags'. Commits when it changes."""
    if count and album.track_count != count:
        album.track_count = count
        await db.commit()


async def get_album(db: AsyncSession, album_id: str) -> Album | None:
    return (
        await db.execute(select(Album).where(Album.id == album_id))
    ).scalar_one_or_none()
