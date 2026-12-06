"""Request state changes shared by the routes, webhook, importer and poller.

Lidarr calls can take minutes (a live release search hits every indexer),
so no caller holds a database transaction across one: read what's needed,
close or commit, call Lidarr, then apply the result under ``locked``, which
re-reads the row with ``FOR UPDATE`` and skips it if its status moved on.
"""

import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .. import database
from ..models import LidarrRequest, LidarrRequestEvent
from . import status as st

logger = logging.getLogger(__name__)

OPEN = ("searching", "downloading", "importing")
# detail keys kept for the server only
INTERNAL = (
    "progress_at",
    "command_id",
    "auto_checked",
    "files",
    "dropped",
    "gone_since",
    "check_errors",
    "artist_added",
    "dropped_releases",
    "picking_since",
)


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid.uuid4())


def add_event(
    db: AsyncSession,
    req: LidarrRequest,
    kind: str,
    message: str,
    data: dict | None = None,
):
    db.add(
        LidarrRequestEvent(
            request_id=req.id, at=now(), kind=kind, message=message, data=data or {}
        )
    )


def set_detail(req: LidarrRequest, **changes) -> None:
    # reassign so SQLAlchemy sees the JSONB change
    req.detail = {**(req.detail or {}), **changes}
    req.updated_at = now()


def fail(
    db: AsyncSession, req: LidarrRequest, reason: str, message: str, **detail
) -> None:
    if req.status == "failed" and req.reason == reason:
        return
    req.status, req.reason = "failed", reason
    set_detail(req, problem=message, stalled=False, **detail)
    add_event(db, req, "failed", message, {"reason": reason})


@asynccontextmanager
async def locked(request_id: str, statuses: tuple[str, ...] | None = None):
    """A session and the request row locked for update, or None.

    None when the row is gone or its status is no longer one of ``statuses``
    (someone else moved it on while we were talking to Lidarr). Commits on
    a clean exit.
    """
    async with database.session_scope() as db:
        req = (
            await db.execute(
                select(LidarrRequest)
                .where(LidarrRequest.id == request_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if req is not None and statuses is not None and req.status not in statuses:
            req = None
        yield db, req
        await db.commit()


async def claim(
    db: AsyncSession, request_id: str, column: str, every: timedelta
) -> bool:
    """Atomically stamp ``column`` (last_search_at / last_check_at) unless it was
    stamped within ``every``. True when this caller won; commits."""
    col = getattr(LidarrRequest, column)
    stamped = (
        await db.execute(
            update(LidarrRequest)
            .where(
                LidarrRequest.id == request_id,
                or_(col.is_(None), col < now() - every),
            )
            .values({column: now()})
            .returning(LidarrRequest.id)
        )
    ).scalar_one_or_none()
    await db.commit()
    return stamped is not None


async def by_download_id(db: AsyncSession, download_id: str) -> LidarrRequest | None:
    if not download_id:
        return None
    return (
        await db.execute(
            select(LidarrRequest).where(
                LidarrRequest.download_id == download_id.lower()
            )
        )
    ).scalar_one_or_none()


async def by_album(
    db: AsyncSession, foreign_album_id: str | None, lidarr_album_id: int | None
) -> LidarrRequest | None:
    if foreign_album_id:
        hit = (
            await db.execute(
                select(LidarrRequest).where(
                    LidarrRequest.foreign_album_id == foreign_album_id
                )
            )
        ).scalar_one_or_none()
        if hit:
            return hit
    if lidarr_album_id:
        return (
            await db.execute(
                select(LidarrRequest)
                .where(LidarrRequest.lidarr_album_id == lidarr_album_id)
                .order_by(LidarrRequest.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    return None


def dropped(req: LidarrRequest) -> list[str]:
    """Download ids this request gave up on (lower case)."""
    return list((req.detail or {}).get("dropped") or [])


def drop(req: LidarrRequest, download_id: str) -> None:
    """Remember a download the request gives up on, and its release.

    Recorded before Lidarr is told to remove it, so the DownloadFailure (and
    any re-grab of the same torrent) Lidarr sends next is ignored.
    """
    ids = dropped(req)
    if download_id not in ids:
        ids.append(download_id)
    releases = list((req.detail or {}).get("dropped_releases") or [])
    rel = (req.detail or {}).get("release") or {}
    entry = {"title": rel.get("title"), "indexer": rel.get("indexer")}
    if entry["title"] and entry not in releases:
        releases.append(entry)
    set_detail(req, dropped=ids[-20:], dropped_releases=releases[-20:])


def undrop(req: LidarrRequest, download_id: str) -> None:
    """Take back a drop whose removal from Lidarr failed: it's still live."""
    rel = (req.detail or {}).get("release") or {}
    entry = {"title": rel.get("title"), "indexer": rel.get("indexer")}
    set_detail(
        req,
        dropped=[d for d in dropped(req) if d != download_id],
        dropped_releases=[
            r for r in (req.detail or {}).get("dropped_releases") or [] if r != entry
        ],
    )


def is_dropped_release(req: LidarrRequest, release: dict) -> bool:
    """A release from a live search that is one this request gave up on."""
    if (release.get("infoHash") or "").lower() in dropped(req):
        return True
    return any(
        r.get("title") == release.get("title")
        and (r.get("indexer") or "").lower() == (release.get("indexer") or "").lower()
        for r in (req.detail or {}).get("dropped_releases") or []
    )


def searched(db: AsyncSession, req: LidarrRequest, command: dict | None) -> None:
    """Record a search Lidarr just started (the caller already ran it)."""
    req.status, req.reason = "searching", None
    req.last_search_at = now()
    keep = {
        k: v
        for k, v in (req.detail or {}).items()
        if k
        in (
            "release",
            "dropped",
            "dropped_releases",
            "files",
            "artist_added",
            "search_blocked",
        )
    }
    req.detail = {
        **keep,
        "command_id": (command or {}).get("id"),
        "auto_checked": False,
        "problem": None,
        "rejections": [],
        "stalled": False,
    }
    req.updated_at = now()
    add_event(db, req, "searched", "searching the indexers")


def apply_check(db: AsyncSession, req: LidarrRequest, releases: list[dict]) -> None:
    """Record a live release search: why nothing was grabbed, if it can say."""
    reason, summary = st.check_outcome(releases)
    req.last_check_at = now()
    set_detail(
        req,
        auto_checked=True,
        releases_found=summary["releases_found"],
        rejections=summary["rejections"],
    )
    if reason == "no_releases":
        add_event(db, req, "checked", "no releases found on any indexer", summary)
        fail(db, req, reason, "no releases found on any indexer")
    elif reason == "all_rejected":
        top = ", ".join(f"{r['reason']} ({r['count']})" for r in summary["rejections"])
        msg = f"{summary['releases_found']} releases found, none usable: {top}"
        add_event(db, req, "checked", msg, summary)
        fail(db, req, reason, msg)
    else:
        msg = f"{summary['approved']} usable releases found; " + (
            "retry to search again"
            if req.status == "failed"
            else "Lidarr will grab one"
        )
        add_event(db, req, "checked", msg, summary)
        set_detail(req, problem=None)


def _when(value) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def current_grab(
    grabs: list[dict], since: datetime | None, dropped: list[str]
) -> dict | None:
    """The newest grab made for the current search, if any.

    Lidarr's history keeps every old grab; one from before the last search
    (or a download the user already dropped with retry) isn't this one.
    """
    for g in grabs:  # newest first
        if (g.get("downloadId") or "").lower() in dropped:
            continue
        when = _when(g.get("date"))
        if since is not None and (when is None or when < since - timedelta(seconds=5)):
            continue
        return g
    return None


def apply_grab(db: AsyncSession, req: LidarrRequest, grab: dict) -> None:
    data = grab.get("data") or {}
    size = data.get("size")
    release = {
        "title": grab.get("sourceTitle"),
        "indexer": data.get("indexer"),
        "size": int(size) if str(size or "").isdigit() else None,
    }
    req.status, req.reason = "downloading", None
    req.download_id = (grab.get("downloadId") or "").lower() or req.download_id
    set_detail(
        req,
        release=release,
        problem=None,
        stalled=False,
        progress=0,
        progress_at=None,
        gone_since=None,
    )
    add_event(db, req, "grabbed", f"grabbed {release['title']}", release)


def apply_snapshot(db: AsyncSession, req: LidarrRequest, snap: dict) -> None:
    prev = req.detail or {}
    milestone = st.progress_milestone(prev.get("progress"), snap.get("progress"))
    if milestone:
        add_event(
            db,
            req,
            "progress",
            f"{milestone}% downloaded",
            {"progress": snap["progress"]},
        )
    if snap["stalled"] and not prev.get("stalled"):
        add_event(db, req, "stalled", snap["problem"] or "download is stalled")
    elif prev.get("stalled") and not snap["stalled"]:
        add_event(db, req, "resumed", "download is moving again")
    failed = snap.pop("failed", None)
    set_detail(req, gone_since=None, **snap)
    if failed:
        fail(db, req, failed, snap.get("problem") or "download failed")


def public(
    req: LidarrRequest,
    events: list[LidarrRequestEvent] | None = None,
    username: str | None = None,
    show_user: bool = True,
) -> dict:
    """The API view. ``show_user`` False hides who asked (other users' view)."""
    out = {
        "id": req.id,
        "foreign_album_id": req.foreign_album_id,
        "title": req.title,
        "artist": req.artist,
        "year": req.year,
        "cover_url": req.cover_url,
        "status": req.status,
        "reason": req.reason,
        "requested_by": username if show_user else None,
        "from_lidarr": req.user_id is None,
        "detail": {k: v for k, v in (req.detail or {}).items() if k not in INTERNAL},
        "album_id": req.album_id,
        "tracks_total": req.tracks_total,
        "tracks_imported": req.tracks_imported,
        "tracks_existing": req.tracks_existing,
        "tracks_private": req.tracks_private,
        "last_search_at": (
            req.last_search_at.isoformat() if req.last_search_at else None
        ),
        "last_check_at": req.last_check_at.isoformat() if req.last_check_at else None,
        "created_at": req.created_at.isoformat() if req.created_at else None,
        "updated_at": req.updated_at.isoformat() if req.updated_at else None,
    }
    if events is not None:
        out["events"] = [
            {
                "at": e.at.isoformat() if e.at else None,
                "kind": e.kind,
                "message": e.message,
                "data": (
                    e.data
                    if show_user
                    else {k: v for k, v in (e.data or {}).items() if k != "by"}
                ),
            }
            for e in events
        ]
    return out
