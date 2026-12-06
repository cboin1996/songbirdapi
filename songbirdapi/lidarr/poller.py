"""Background status updates for open requests.

Runs only when Lidarr is configured. Each tick makes a handful of calls
(command status, one queue read, one torrent read) for requests that are
still searching, downloading or importing; nothing when none are open.
Failures are logged and retried next tick; the loop never dies on them.
"""

import asyncio
import logging

from sqlalchemy import select

from .. import database
from ..models import LidarrRequest
from . import service
from . import status as st
from .client import LidarrClient, LidarrError, LidarrUnavailable
from .config import LidarrConfig
from .transmission import TransmissionClient, TransmissionUnavailable

logger = logging.getLogger(__name__)

GRABBED = 1  # Lidarr history event type


async def tick(
    cfg: LidarrConfig, client: LidarrClient, tx: TransmissionClient | None
) -> None:
    async with database.session_scope() as db:
        open_reqs = (
            (
                await db.execute(
                    select(LidarrRequest).where(
                        LidarrRequest.status.in_(service.OPEN),
                        LidarrRequest.lidarr_album_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        if not open_reqs:
            return
        try:
            await _searching(
                db, client, [r for r in open_reqs if r.status == "searching"]
            )
            await _downloading(
                db, cfg, client, tx, [r for r in open_reqs if r.status == "downloading"]
            )
        except LidarrUnavailable as exc:
            logger.info("lidarr poll skipped: %s", exc)
        await db.commit()


async def _searching(db, client: LidarrClient, reqs: list[LidarrRequest]) -> None:
    for req in reqs:
        try:
            await _search_one(db, client, req)
        except LidarrUnavailable:
            raise  # Lidarr is down: stop this tick, try again next one
        except LidarrError as exc:
            # this request only (e.g. its album was deleted in Lidarr)
            logger.info("lidarr poll: request %s skipped: %s", req.id, exc)


async def _search_one(db, client: LidarrClient, req: LidarrRequest) -> None:
    grabs = await client.history(req.lidarr_album_id, GRABBED)
    if grabs:
        g = grabs[0]
        data = g.get("data") or {}
        req.status = "downloading"
        req.download_id = (g.get("downloadId") or "").lower() or req.download_id
        release = {
            "title": g.get("sourceTitle"),
            "indexer": data.get("indexer"),
            "size": (
                int(data["size"]) if str(data.get("size", "")).isdigit() else None
            ),
        }
        service.set_detail(req, release=release, problem=None)
        service.add_event(db, req, "grabbed", f"grabbed {release['title']}", release)
        return
    detail = req.detail or {}
    if detail.get("auto_checked"):
        return
    cmd_id = detail.get("command_id")
    if cmd_id:
        try:
            cmd = await client.command(cmd_id)
        except LidarrUnavailable:
            raise
        except LidarrError:
            cmd = {"status": "completed"}  # Lidarr forgets old commands
        if (cmd or {}).get("status") not in ("completed", "failed", "aborted"):
            return
    # search finished and nothing was grabbed: say why, once
    await service.release_check(db, req, client)


async def _downloading(
    db, cfg: LidarrConfig, client: LidarrClient, tx, reqs: list[LidarrRequest]
) -> None:
    if not reqs:
        return
    records = await client.queue([r.lidarr_album_id for r in reqs])
    by_album: dict[int, dict] = {}
    for rec in records:
        by_album.setdefault(rec.get("albumId"), rec)
    torrents: dict[str, dict] = {}
    if tx is not None:
        try:
            torrents = await tx.torrents([r.download_id for r in reqs if r.download_id])
        except TransmissionUnavailable as exc:
            logger.info("transmission poll skipped: %s", exc)
    now = service.now()
    for req in reqs:
        rec = by_album.get(req.lidarr_album_id)
        if rec and rec.get("downloadId") and not req.download_id:
            req.download_id = rec["downloadId"].lower()
        torrent = torrents.get(req.download_id or "")
        if rec is None and torrent is None:
            continue  # finished and left the queue; the import webhook takes it from here
        snap = st.download_snapshot(
            rec, torrent, req.detail or {}, now, cfg.stall_minutes
        )
        service.apply_snapshot(db, req, snap)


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
