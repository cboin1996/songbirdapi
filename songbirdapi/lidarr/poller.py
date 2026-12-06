"""Background status updates for open requests.

Runs only when Lidarr is configured. Each tick reads the open requests and
closes its session before talking to Lidarr; every result is applied to one
request at a time under ``service.locked``, so a slow Lidarr never holds a
transaction and a request that moved on meanwhile is left alone.

Per open request a tick makes a few calls: grab history and the search
command while searching, one queue read and one torrent read for all
downloads. It never starts a search: users retry. A Lidarr error on one
request skips that request; Lidarr being down skips the tick.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select

from .. import database
from ..models import LidarrRequest
from . import importer, service
from . import status as st
from .client import LidarrClient, LidarrError, LidarrUnavailable
from .config import LidarrConfig
from .transmission import TransmissionClient, TransmissionUnavailable

logger = logging.getLogger(__name__)

GRABBED = 1  # Lidarr history event type
# usable releases found but Lidarr grabbed none in this long: say so
GRAB_TIMEOUT = timedelta(hours=6)
# a download that left Lidarr's queue with no import and no files
GONE_GRACE = timedelta(minutes=10)
# an import that hasn't finished in this long was interrupted
IMPORT_STUCK = timedelta(minutes=30)
# automatic release checks that error before the request just waits
CHECK_TRIES = 3


@dataclass
class Open:
    id: str
    status: str
    album: int
    download_id: str | None
    detail: dict
    last_search_at: datetime | None
    updated_at: datetime | None


async def _open_requests() -> list[Open]:
    async with database.session_scope() as db:
        rows = (
            await db.execute(
                select(LidarrRequest).where(
                    LidarrRequest.status.in_(service.OPEN),
                    LidarrRequest.lidarr_album_id.is_not(None),
                )
            )
        ).scalars()
        return [
            Open(
                r.id,
                r.status,
                r.lidarr_album_id,
                r.download_id,
                dict(r.detail or {}),
                r.last_search_at,
                r.updated_at,
            )
            for r in rows
        ]


async def _guarded(coro, what: str) -> None:
    """Run one step; a Lidarr refusal only skips that step."""
    try:
        await coro
    except LidarrUnavailable:
        raise
    except (LidarrError, TransmissionUnavailable) as exc:
        logger.info("lidarr poll: %s skipped: %s", what, exc)


async def tick(
    cfg: LidarrConfig, client: LidarrClient, tx: TransmissionClient | None
) -> None:
    reqs = await _open_requests()
    if not reqs:
        return
    try:
        for r in reqs:
            if r.detail.get("artist_added"):
                await _guarded(_keep_artist_monitored(client, r), f"request {r.id}")
        for r in reqs:
            if r.status == "searching":
                await _guarded(_search_one(client, r), f"request {r.id}")
        downloading = [r for r in reqs if r.status == "downloading"]
        if downloading:
            await _guarded(_downloading(cfg, client, tx, downloading), "downloads")
        for r in reqs:
            if r.status == "importing":
                await _guarded(_importing_one(cfg, client, r), f"request {r.id}")
    except LidarrUnavailable as exc:
        logger.info("lidarr poll skipped: %s", exc)


async def _keep_artist_monitored(client: LidarrClient, r: Open) -> None:
    """Monitor the artist this request added, if Lidarr unmonitored it.

    Adding an artist with monitor "none" runs a refresh that can undo the
    monitor call made right after; RSS sync skips unmonitored artists. Only
    an artist the request added is touched, never one already in Lidarr.
    """
    artist_id = r.detail["artist_added"]
    album = await client.album(r.album)
    artist = album.get("artist") or {}
    if album.get("artistId") == artist_id and artist.get("monitored") is False:
        logger.info("lidarr: artist %s was unmonitored again; monitoring", artist_id)
        await client.monitor_artist(artist_id)


async def _search_one(client: LidarrClient, r: Open) -> None:
    grabs = await client.history(r.album, GRABBED)
    grab = service.current_grab(grabs, r.last_search_at, r.detail.get("dropped") or [])
    if grab:
        async with service.locked(r.id, ("searching",)) as (db, req):
            if req is not None:
                service.apply_grab(db, req, grab)
        return

    picking = r.detail.get("picking_since")
    if picking:
        # a retry's background pick is under way; if it was lost (a restart),
        # forget it and run the usual check below
        if service.now() - datetime.fromisoformat(picking) < PICK_OVERDUE:
            return
        async with service.locked(r.id, ("searching",)) as (db, req):
            if req is not None:
                service.set_detail(req, picking_since=None)

    if r.detail.get("auto_checked"):
        started = r.last_search_at
        if started and service.now() - started > GRAB_TIMEOUT:
            async with service.locked(r.id, ("searching",)) as (db, req):
                if req is not None:
                    message = (
                        "usable releases were found but Lidarr grabbed none; "
                        "check its download client"
                        if (req.detail or {}).get("releases_found")
                        else "nothing was grabbed and the indexers couldn't be "
                        "checked; use check to try again"
                    )
                    service.fail(db, req, "lidarr_error", message)
        return

    cmd_id = r.detail.get("command_id")
    if cmd_id:
        try:
            cmd = await client.command(cmd_id)
        except LidarrUnavailable:
            raise
        except LidarrError:
            cmd = {"status": "completed"}  # Lidarr forgets old commands
        state = (cmd or {}).get("status")
        if state == "failed":
            msg = (cmd or {}).get("message") or "Lidarr's search failed"
            async with service.locked(r.id, ("searching",)) as (db, req):
                if req is not None:
                    service.fail(db, req, "lidarr_error", f"search failed: {msg}")
            return
        if state not in ("completed", "aborted", "cancelled"):
            return

    # search finished and nothing was grabbed: say why, once. Mark it
    # checked first so a slow or failing release search isn't repeated.
    async with service.locked(r.id, ("searching",)) as (db, req):
        if req is None:
            return
        service.set_detail(req, auto_checked=True)
        req.last_check_at = service.now()
    try:
        releases = await client.releases(r.album)
    except LidarrError as exc:
        # try again next tick, a few times, before giving up on saying why
        async with service.locked(r.id, ("searching",)) as (db, req):
            if req is not None:
                errors = (req.detail or {}).get("check_errors", 0) + 1
                service.set_detail(
                    req, check_errors=errors, auto_checked=errors >= CHECK_TRIES
                )
                if errors >= CHECK_TRIES:
                    service.set_detail(
                        req, problem="Lidarr couldn't run the release check"
                    )
        if isinstance(exc, LidarrUnavailable):
            raise
        return
    async with service.locked(r.id, ("searching",)) as (db, req):
        if req is not None:
            service.apply_check(db, req, releases)


async def _downloading(
    cfg: LidarrConfig,
    client: LidarrClient,
    tx: TransmissionClient | None,
    reqs: list[Open],
) -> None:
    records = await client.queue([r.album for r in reqs])
    by_download: dict[str, dict] = {}
    by_album: dict[int, list[dict]] = {}
    for rec in records:
        by_download.setdefault((rec.get("downloadId") or "").lower(), rec)
        by_album.setdefault(rec.get("albumId"), []).append(rec)

    def record_for(r: Open) -> dict | None:
        # The request's own download. An album can have more than one in
        # the queue: a dropped torrent Lidarr grabbed again sits beside it.
        if r.download_id:
            return by_download.get(r.download_id)
        gone = set(r.detail.get("dropped") or [])
        return next(
            (
                q
                for q in by_album.get(r.album, [])
                if (q.get("downloadId") or "").lower() not in gone
            ),
            None,
        )

    torrents: dict[str, dict] = {}
    if tx is not None:
        try:
            torrents = await tx.torrents([r.download_id for r in reqs if r.download_id])
        except TransmissionUnavailable as exc:
            logger.info("transmission poll skipped: %s", exc)
    now = service.now()
    for r in reqs:
        rec = record_for(r)
        download_id = r.download_id or ((rec or {}).get("downloadId") or "").lower()
        torrent = torrents.get(download_id or "")
        if rec is None:
            # Left Lidarr's queue (the torrent may still be seeding): it was
            # imported, or removed in Lidarr. The webhook normally follows.
            await _guarded(_gone(cfg, client, r), f"request {r.id}")
            continue
        snap = st.download_snapshot(rec, torrent, r.detail, now, cfg.stall_minutes)
        async with service.locked(r.id, ("downloading",)) as (db, req):
            if req is None:
                continue
            if download_id and not req.download_id:
                req.download_id = download_id
            service.apply_snapshot(db, req, snap)


async def _gone(cfg: LidarrConfig, client: LidarrClient, r: Open) -> None:
    """The download left Lidarr's queue. Normally the import webhook follows;
    if Lidarr imported without telling us, import its files ourselves."""
    # Only files the request hasn't brought in yet mean an import happened;
    # a partial album's old files don't (its new download may not have
    # reached Lidarr's queue yet).
    stats = (await client.album(r.album)).get("statistics") or {}
    settled = sum(
        1 for v in (r.detail.get("files") or {}).values() if v in importer.SETTLED
    )
    if (
        stats.get("trackFileCount") or 0
    ) > settled and await importer.import_from_lidarr(
        cfg, client, r.id, only_from=("downloading",)
    ):
        return
    async with service.locked(r.id, ("downloading",)) as (db, req):
        if req is None:
            return
        since = (req.detail or {}).get("gone_since")
        if not since:
            service.set_detail(req, gone_since=service.now().isoformat())
            return
        if service.now() - datetime.fromisoformat(since) >= GONE_GRACE:
            service.fail(
                db,
                req,
                "download_failed",
                "the download left Lidarr's queue without being imported",
            )


async def _importing_one(cfg: LidarrConfig, client: LidarrClient, r: Open) -> None:
    """An import that never finished (restart mid-import): run it again.
    Settled tracks are skipped, so this only does what's left."""
    if r.updated_at and service.now() - r.updated_at < IMPORT_STUCK:
        return
    if r.id in importer._locks:
        return  # still running in this process
    if not await importer.import_from_lidarr(cfg, client, r.id):
        async with service.locked(r.id, ("importing",)) as (db, req):
            if req is not None:
                service.fail(
                    db,
                    req,
                    "import_failed",
                    "the import was interrupted and Lidarr has no files for it",
                )


async def run(
    cfg: LidarrConfig, client: LidarrClient, tx: TransmissionClient | None
) -> None:
    while True:
        try:
            await tick(cfg, client, tx)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("lidarr poll failed")
        await asyncio.sleep(cfg.poll_seconds)


WELL_SEEDED = 5
PICK_OVERDUE = timedelta(minutes=10)


async def grab_another(client: LidarrClient, request_id: str) -> None:
    """After a retry dropped a download: grab the best other usable release.

    Lidarr's blocklist can miss a torrent (some indexers give it a new
    publish date on every search), and its own search would grab the same
    dead torrent again. Releases are taken in Lidarr's order of preference,
    well-seeded (5+) first; the dropped ones are skipped by info hash and by title and indexer.
    """
    async with service.locked(request_id, ("searching",)) as (db, req):
        if req is None:
            return
        album = req.lidarr_album_id
    try:
        releases = await client.releases(album)
    except LidarrError as exc:
        async with service.locked(request_id, ("searching",)) as (db, req):
            if req is not None:
                service.set_detail(req, picking_since=None, auto_checked=True)
                service.fail(
                    db, req, "lidarr_error", f"Lidarr couldn't search again: {exc}"
                )
        return
    pick = None
    async with service.locked(request_id, ("searching",)) as (db, req):
        if req is None:
            return
        service.set_detail(req, picking_since=None, auto_checked=True)
        others = [r for r in releases if not service.is_dropped_release(req, r)]
        usable = [
            r
            for r in others
            if r.get("approved")
            and r.get("guid")
            and isinstance(r.get("indexerId"), int)
        ]
        if usable:
            # Lidarr ranks quality before seeders; a top pick with a couple of
            # seeders may never start. Take the first well-seeded one in its
            # order, else its first.
            well = [r for r in usable if (r.get("seeders") or 0) >= WELL_SEEDED]
            pick = (well or usable)[0]
            service.set_detail(req, releases_found=len(releases))
            service.add_event(
                db,
                req,
                "picked",
                f"asking Lidarr for {pick.get('title')}",
                {"title": pick.get("title"), "indexer": pick.get("indexer")},
            )
        elif len(others) < len(releases):
            summary = st.summarize_releases(others)
            msg = "the only usable release is the one that stalled"
            if summary["rejections"]:
                msg += "; the rest: " + ", ".join(
                    f"{r['reason']} ({r['count']})" for r in summary["rejections"]
                )
            req.last_check_at = service.now()
            service.set_detail(
                req,
                releases_found=len(releases),
                rejections=summary["rejections"],
            )
            service.add_event(db, req, "checked", msg, summary)
            service.fail(db, req, "all_rejected", msg)
        else:
            service.apply_check(db, req, others)
    if pick is None:
        return
    try:
        await client.grab_release(pick["guid"], pick["indexerId"])
    except LidarrError as exc:
        async with service.locked(request_id, ("searching",)) as (db, req):
            if req is not None:
                service.fail(
                    db,
                    req,
                    "lidarr_error",
                    f"Lidarr couldn't grab {pick.get('title')}: {exc}",
                )
