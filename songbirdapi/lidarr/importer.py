"""Import the tracks Lidarr just finished into Songbird.

Lidarr's files are never moved, changed or deleted: each one is copied into
``downloads_dir`` first and the normal import runs on the copy. A track that
already exists in Songbird (a shared song, or the importer's own, same
title and artist) is
skipped and counted; the existing song is never touched.

Each Lidarr path's outcome is kept in the request (``detail.files``), so a
repeated or partial import only works on paths not yet settled and the
counts always describe the whole album.
"""

import asyncio
import logging
import os
import shutil
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from songbirdcore import itunes

from .. import albums, crud, database, itunes_lookup
from ..dependencies import load_settings
from ..models import EditJobStatus, ImportJob, LidarrRequest, Song
from . import service
from .client import LidarrClient, LidarrError
from .config import LidarrConfig

logger = logging.getLogger(__name__)

AUDIO = (".mp3", ".m4a")
FILL_FIELDS = (
    "primaryGenreName",
    "releaseDate",
    "artworkUrl100",
    "collectionId",
    "trackCount",
)
# outcomes that are final for a path; anything else (a failed copy, a file
# that wasn't there, say while the music mount was missing) is tried again
SETTLED = ("shared", "private", "existing", "not_audio")
# one lock per request, with how many imports hold or wait for it
_locks: dict[str, asyncio.Lock] = {}
_lock_users: dict[str, int] = {}


def resolve_track_path(lidarr_path: str, prefix: str, music_dir: str) -> str | None:
    """Lidarr's path as a real file inside ``music_dir``, or None.

    Rewrites Lidarr's ``prefix`` to our mount, then resolves symlinks and
    ``..`` and refuses anything that lands outside the music dir.
    """
    if not lidarr_path or not isinstance(lidarr_path, str):
        return None
    prefix = prefix.rstrip("/")
    if lidarr_path != prefix and not lidarr_path.startswith(prefix + "/"):
        return None
    rel = lidarr_path[len(prefix) :].lstrip("/")
    root = os.path.realpath(music_dir)
    real = os.path.realpath(os.path.join(root, rel))
    if os.path.commonpath([root, real]) != root or real == root:
        return None
    if not os.path.isfile(real):
        return None
    return real


def fill_missing(props: dict, track: dict | None) -> dict:
    """Props with blanks filled from a matched iTunes track. Never overwrites."""
    out = dict(props)
    if not track:
        return out
    for field in FILL_FIELDS:
        if not out.get(field) and track.get(field):
            out[field] = track[field]
    return out


def _key(text) -> str:
    return " ".join(str(text or "").lower().split())


async def _itunes_tracks(title: str, artist: str) -> list[dict]:
    """Tracks of the one iTunes album with this album's name; [] if unsure."""
    try:
        found = await itunes_lookup.album_search(title, artist)
        want = albums.match_key(title, artist)
        ids = {
            a["provider_id"]
            for a in found
            if albums._store_key(a["name"], a["artist"]) == want
        }
        if len(ids) != 1:
            return []
        tracks, _ = await itunes_lookup.album_tracks(ids.pop())
        return [t.model_dump() for t in tracks or []]
    except Exception as exc:  # iTunes down or slow: import without filling
        logger.info("itunes fill skipped for %s - %s: %s", artist, title, exc)
        return []


def _match(props: dict, tracks: list[dict]) -> dict | None:
    if not tracks:
        return None
    num, disc = props.get("trackNumber"), props.get("discNumber") or 1
    if num:
        for t in tracks:
            if t.get("trackNumber") == num and (t.get("discNumber") or 1) == disc:
                if _key(t.get("trackName")) == _key(props.get("trackName")):
                    return t
    name = _key(props.get("trackName"))
    hits = [t for t in tracks if _key(t.get("trackName")) == name]
    return hits[0] if len(hits) == 1 else None


def _read_tags(path: str, ext: str) -> dict:
    try:
        reader = itunes.mp3_tag_reader if ext == ".mp3" else itunes.m4a_tag_reader
        model, _ = reader(path)
        return model.model_dump() if model else {}
    except Exception:
        return {}


async def _track_count(client: LidarrClient | None, album_id: int | None) -> int | None:
    """Tracks in the release Lidarr now monitors for the album, if it says.

    Lidarr can switch releases on import (the lookup's "Thriller 40", 34
    tracks; the download, the 9-track album), so the count at request time
    can be wrong.
    """
    if client is None or not album_id:
        return None
    try:
        album = await client.album(album_id)
    except LidarrError as exc:
        logger.info("lidarr: no track count for album %s: %s", album_id, exc)
        return None
    stats = (album or {}).get("statistics") or {}
    count = stats.get("totalTrackCount") or stats.get("trackCount")
    return count if isinstance(count, int) and count > 0 else None


async def import_download(
    cfg: LidarrConfig, payload: dict, client: LidarrClient | None = None
) -> None:
    """Webhook ``Download``: import the files Lidarr just put in its library."""
    album = payload.get("album") or {}
    artist = payload.get("artist") or {}
    mbid = album.get("mbId")
    lidarr_album_id = album.get("id") if isinstance(album.get("id"), int) else None
    title = str(album.get("title") or "").strip() or "Unknown album"
    artist_name = str(artist.get("name") or "").strip() or "Unknown artist"

    async with database.session_scope() as db:
        req = await service.by_album(db, mbid, lidarr_album_id)
        if req is None:
            if not mbid:
                logger.warning("lidarr import without album id ignored")
                return
            req = LidarrRequest(
                id=service.new_id(),
                user_id=None,
                foreign_album_id=mbid,
                lidarr_album_id=lidarr_album_id,
                title=title,
                artist=artist_name,
                status="importing",
                detail={},
            )
            db.add(req)
            service.add_event(db, req, "requested", "added in Lidarr")
            try:
                await db.commit()
            except IntegrityError:  # the same album's other event got here first
                await db.rollback()
                req = await service.by_album(db, mbid, lidarr_album_id)
                if req is None:
                    return
        request_id = req.id

    files = [
        f.get("path") for f in payload.get("trackFiles") or [] if isinstance(f, dict)
    ]
    await run_import(
        cfg,
        request_id,
        files,
        title,
        artist_name,
        payload.get("downloadId"),
        track_count=await _track_count(client, lidarr_album_id),
    )


async def import_from_lidarr(
    cfg: LidarrConfig,
    client: LidarrClient,
    request_id: str,
    keep_status: bool = False,
    only_from: tuple[str, ...] | None = None,
) -> bool:
    """Import whatever Lidarr has on disk for the request's album.

    For albums Lidarr already had, imports Lidarr did without telling us
    (manual import, a lost webhook) and interrupted imports. False when
    Lidarr has no files for it. ``keep_status``: bring in the tracks Lidarr
    has while a search for the rest goes on (a partial album).
    """
    async with database.session_scope() as db:
        req = await db.get(LidarrRequest, request_id)
        if req is None or not req.lidarr_album_id:
            return False
        album_id, title, artist = req.lidarr_album_id, req.title, req.artist
    found = await client.trackfiles(album_id)
    files = [f.get("path") for f in found if isinstance(f, dict) and f.get("path")]
    if not files:
        return False
    await run_import(
        cfg,
        request_id,
        files,
        title,
        artist,
        None,
        keep_status,
        track_count=await _track_count(client, album_id),
        only_from=only_from,
    )
    return True


async def run_import(
    cfg: LidarrConfig,
    request_id: str,
    files: list,
    title: str,
    artist_name: str,
    download_id=None,
    keep_status: bool = False,
    track_count: int | None = None,
    only_from: tuple[str, ...] | None = None,
) -> None:
    lock = _locks.setdefault(request_id, asyncio.Lock())
    _lock_users[request_id] = _lock_users.get(request_id, 0) + 1
    try:
        async with lock:
            try:
                await _import_locked(
                    cfg,
                    request_id,
                    files,
                    title,
                    artist_name,
                    download_id,
                    keep_status,
                    track_count,
                    only_from,
                )
            except Exception:
                logger.exception("lidarr import failed for request %s", request_id)
                async with service.locked(request_id) as (db, req):
                    if req is not None and keep_status:
                        service.add_event(
                            db,
                            req,
                            "import_error",
                            "the tracks Lidarr already had couldn't be imported yet",
                        )
                    elif req is not None:
                        service.fail(
                            db,
                            req,
                            "import_failed",
                            "the import stopped with an error; retry to try again",
                        )
    finally:
        _lock_users[request_id] -= 1
        if _lock_users[request_id] == 0:  # nobody holds or waits for it
            _lock_users.pop(request_id, None)
            _locks.pop(request_id, None)


def _counts(outcomes: dict) -> dict:
    values = list(outcomes.values())
    return {
        "imported": values.count("shared") + values.count("private"),
        "private": values.count("private"),
        "existing": values.count("existing"),
        "audio": sum(1 for v in values if v not in ("not_audio",)),
    }


async def _import_locked(
    cfg: LidarrConfig,
    request_id: str,
    files: list,
    title: str,
    artist_name: str,
    download_id,
    keep_status: bool = False,
    track_count: int | None = None,
    only_from: tuple[str, ...] | None = None,
) -> None:
    from ..routers.imports import _import_semaphore, import_file

    settings = load_settings()
    async with service.locked(request_id) as (db, req):
        if req is None:
            return
        if only_from and req.status not in only_from:
            return  # moved on (a retry) since the caller looked
        user_id = req.user_id
        if not user_id:
            user = (
                await crud.get_user_by_username(db, cfg.import_username)
                if cfg.import_username
                else None
            )
            user_id = user.id if user else None
        if not user_id:
            if not keep_status:
                service.fail(
                    db,
                    req,
                    "import_failed",
                    "no Songbird user to import as (set lidarr_import_user)",
                )
            return
        outcomes: dict = dict((req.detail or {}).get("files") or {})
        album_id = req.album_id
        if not keep_status:
            req.status, req.reason = "importing", None
            if download_id:
                req.download_id = str(download_id).lower()
            service.set_detail(req, problem=None, stalled=False)
            service.add_event(db, req, "import_started", "importing into Songbird")

    todo = [
        p
        for p in dict.fromkeys(str(f) for f in files if f)
        if outcomes.get(p) not in SETTLED
    ]
    tracks = await _itunes_tracks(title, artist_name) if todo else []
    run = {"shared": 0, "private": 0, "existing": 0, "failed": 0, "skipped": 0}
    new_album = None
    existing_album = None

    def fill(props):
        out = dict(props)
        # tags Lidarr knows even when the file doesn't
        if not out.get("artistName"):
            out["artistName"] = artist_name
        if not out.get("collectionName"):
            out["collectionName"] = title
        return fill_missing(out, _match(out, tracks))

    for lidarr_path in todo:
        ext = os.path.splitext(lidarr_path)[1].lower()
        if ext not in AUDIO:
            outcomes[lidarr_path] = "not_audio"
            run["skipped"] += 1
            continue
        source = resolve_track_path(lidarr_path, cfg.path_prefix, cfg.music_dir)
        if source is None:
            outcomes[lidarr_path] = "refused"
            run["skipped"] += 1
            logger.warning("lidarr import: refused path %s", lidarr_path)
            continue
        props = await asyncio.to_thread(_read_tags, source, ext)
        track = props.get("trackName") or ""
        artist = props.get("artistName") or artist_name
        async with database.session_scope() as db:
            if track and artist:
                have = await crud.find_visible_song_by_track_artist(
                    db, track, artist, user_id
                )
                if have:
                    outcomes[lidarr_path] = "existing"
                    run["existing"] += 1
                    if have.owner_id is None:  # never link a private album
                        existing_album = existing_album or have.album_id
                    continue
            dest = os.path.join(settings.downloads_dir, f"{uuid.uuid4()}{ext}")
            try:
                await asyncio.to_thread(shutil.copyfile, source, dest)
            except OSError as exc:
                outcomes[lidarr_path] = "failed"
                run["failed"] += 1
                logger.warning("lidarr import: copy failed for %s: %s", source, exc)
                continue
            job = await crud.create_import_job(db, user_id, os.path.basename(source))
            await crud.update_import_job(db, job.id, EditJobStatus.processing)
            async with _import_semaphore:
                song: Song | None = await import_file(
                    db,
                    job.id,
                    dest,
                    ext,
                    user_id,
                    as_original=True,
                    original_filename=os.path.basename(source),
                    fill=fill,
                    find_existing=lambda d, t, a: crud.find_visible_song_by_track_artist(
                        d, t, a, user_id
                    ),
                )
            if song is None:
                settled = await db.get(ImportJob, job.id, populate_existing=True)
                if settled is not None and settled.status == EditJobStatus.duplicate:
                    outcomes[lidarr_path] = "existing"
                    run["existing"] += 1
                else:
                    outcomes[lidarr_path] = "failed"
                    run["failed"] += 1
                continue
            kind = "private" if song.owner_id is not None else "shared"
            outcomes[lidarr_path] = kind
            run[kind] += 1
            new_album = new_album or song.album_id

    async with service.locked(request_id) as (db, req):
        if req is None:
            return
        total = _counts(outcomes)
        # Lidarr's count for the release it now has wins over the lookup's
        base = track_count if track_count else (req.tracks_total or 0)
        req.tracks_total = max(base, total["audio"])
        req.tracks_imported = total["imported"]
        req.tracks_existing = total["existing"]
        req.tracks_private = total["private"]
        req.album_id = new_album or album_id or existing_album
        service.set_detail(req, files=outcomes)
        have = total["imported"] + total["existing"]
        if keep_status:
            # a search for the rest is under way; status is the search's
            if have == 0 or req.status not in service.OPEN:
                return
            service.add_event(
                db,
                req,
                "imported",
                f"{have} tracks Lidarr already had are in Songbird; "
                "searching for the rest",
            )
            return
        if total["imported"] == 0 and total["existing"] == 0:
            service.fail(
                db,
                req,
                "import_failed",
                "no playable tracks (.mp3 or .m4a) could be imported",
            )
            return
        req.status, req.reason = "imported", None
        partial = (
            {"have": have, "of": req.tracks_total} if have < req.tracks_total else None
        )
        service.set_detail(req, partial=partial)
        parts = [f"{run['shared'] + run['private']} imported"]
        if run["existing"]:
            parts.append(f"{run['existing']} already in Songbird")
        if run["private"]:
            parts.append(f"{run['private']} need tags before they're shared")
        if run["failed"] or run["skipped"]:
            parts.append(f"{run['failed'] + run['skipped']} skipped")
        if not todo:
            parts = ["nothing new to import"]
        if partial:
            blocked = (req.detail or {}).get("search_blocked")
            parts.append(
                f"album incomplete: Lidarr has {have} of {req.tracks_total} tracks; "
                + (blocked or "retry to search for the rest")
            )
        service.set_detail(req, problem=None, stalled=False, progress=100)
        service.add_event(db, req, "imported", ", ".join(parts))
