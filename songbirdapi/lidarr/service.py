"""Request state changes shared by the routes, webhook and poller.

Each function takes a session and a loaded ``LidarrRequest``; callers commit.
"""

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import LidarrRequest, LidarrRequestEvent
from . import status as st
from .client import LidarrClient

logger = logging.getLogger(__name__)

OPEN = ("searching", "downloading", "importing")
# detail keys kept for the server only
INTERNAL = ("progress_at", "command_id", "auto_checked")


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


async def start_search(
    db: AsyncSession, req: LidarrRequest, client: LidarrClient
) -> None:
    cmd = await client.album_search([req.lidarr_album_id])
    req.status, req.reason = "searching", None
    req.last_search_at = now()
    detail = {k: v for k, v in (req.detail or {}).items() if k in ("release",)}
    req.detail = {
        **detail,
        "command_id": (cmd or {}).get("id"),
        "auto_checked": False,
        "problem": None,
        "rejections": [],
        "stalled": False,
    }
    add_event(db, req, "searched", "searching the indexers")


async def release_check(
    db: AsyncSession, req: LidarrRequest, client: LidarrClient
) -> None:
    """Live search of every indexer, to say why nothing was grabbed."""
    releases = await client.releases(req.lidarr_album_id)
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
        msg = f"{summary['approved']} usable releases found; Lidarr will grab one"
        add_event(db, req, "checked", msg, summary)
        set_detail(req, problem=None)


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
    set_detail(req, **snap)
    if failed:
        fail(db, req, failed, snap.get("problem") or "download failed")


def public(
    req: LidarrRequest,
    events: list[LidarrRequestEvent] | None = None,
    username: str | None = None,
) -> dict:
    out = {
        "id": req.id,
        "foreign_album_id": req.foreign_album_id,
        "title": req.title,
        "artist": req.artist,
        "year": req.year,
        "cover_url": req.cover_url,
        "status": req.status,
        "reason": req.reason,
        "requested_by": username,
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
                "data": e.data,
            }
            for e in events
        ]
    return out
