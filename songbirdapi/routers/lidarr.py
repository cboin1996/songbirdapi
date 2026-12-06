"""Album requests through Lidarr: search, request, status, retry, webhook.

Every route but ``/enabled`` answers 404 unless ``lidarr_url`` is set.
"""

import hmac
import json
import logging
import re
import time
from collections import deque
from datetime import timedelta

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    status,
)
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import albums
from ..dependencies import get_current_user, get_db, load_settings
from ..lidarr import config as lidarr_config
from ..lidarr import importer, poller, service
from ..lidarr.client import (
    LidarrClient,
    LidarrError,
    LidarrUnavailable,
    album_term,
)
from ..lidarr.config import LidarrConfig
from ..lidarr.poller import IMPORT_STUCK
from ..lidarr.transmission import TransmissionClient, TransmissionUnavailable
from ..models import (
    Album,
    LidarrRequest,
    LidarrRequestEvent,
    Role,
    Song,
    User,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/lidarr", tags=["lidarr"])

RETRY_EVERY = timedelta(minutes=30)
# per user: searches reach Lidarr's shared, rate-limited metadata server
SEARCH_LIMIT, SEARCH_WINDOW_S = 30, 60
CHECK_EVERY = timedelta(minutes=30)
WEBHOOK_MAX_BYTES = 1_000_000
BUSY = "music search is busy, try again in a minute"
_MBID = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"

_cfg = lidarr_config.from_settings(load_settings())
_client: LidarrClient | None = None
_searches: dict[str, deque] = {}
_tx: TransmissionClient | None = None


def get_lidarr_config() -> LidarrConfig:
    if _cfg is None:
        raise HTTPException(status_code=404, detail="not found")
    return _cfg


def get_lidarr_client(cfg: LidarrConfig = Depends(get_lidarr_config)) -> LidarrClient:
    global _client
    if _client is None:
        _client = LidarrClient(cfg.url, cfg.api_key)
    return _client


def get_transmission(
    cfg: LidarrConfig = Depends(get_lidarr_config),
) -> TransmissionClient | None:
    global _tx
    if not cfg.transmission_url:
        return None
    if _tx is None:
        _tx = TransmissionClient(cfg.transmission_url)
    return _tx


def _unavailable(exc: Exception) -> HTTPException:
    logger.info("lidarr unavailable: %s", exc)
    return HTTPException(status_code=503, detail=BUSY)


def _year(item: dict) -> int | None:
    m = re.match(r"^(\d{4})", str(item.get("releaseDate") or ""))
    return int(m.group(1)) if m else None


def _cover(item: dict) -> str | None:
    for img in item.get("images") or []:
        if img.get("coverType") == "cover":
            url = img.get("remoteUrl") or img.get("url")
            if isinstance(url, str) and url.startswith("https://"):
                return url
    remote = item.get("remoteCover")
    return remote if isinstance(remote, str) and remote.startswith("https://") else None


def _track_count(item: dict) -> int | None:
    counts = [
        r.get("trackCount")
        for r in item.get("releases") or []
        if isinstance(r.get("trackCount"), int)
    ]
    monitored = [
        r.get("trackCount")
        for r in item.get("releases") or []
        if r.get("monitored") and isinstance(r.get("trackCount"), int)
    ]
    pick = monitored or counts
    return pick[0] if pick else None


async def _usernames(db: AsyncSession, reqs: list[LidarrRequest]) -> dict[str, str]:
    ids = {r.user_id for r in reqs if r.user_id}
    if not ids:
        return {}
    rows = await db.execute(select(User.id, User.username).where(User.id.in_(ids)))
    return dict(rows.all())


async def _load(db: AsyncSession, request_id: str) -> LidarrRequest:
    req = await db.get(LidarrRequest, request_id)
    if req is None:
        raise HTTPException(status_code=404, detail="request not found")
    return req


async def _out(
    db: AsyncSession,
    req: LidarrRequest,
    with_events: bool = False,
    viewer: User | None = None,
) -> dict:
    events = None
    if with_events:
        events = (
            (
                await db.execute(
                    select(LidarrRequestEvent)
                    .where(LidarrRequestEvent.request_id == req.id)
                    .order_by(LidarrRequestEvent.id)
                )
            )
            .scalars()
            .all()
        )
    names = await _usernames(db, [req])
    show = viewer is None or req.user_id == viewer.id or viewer.role == Role.admin
    return service.public(req, events, names.get(req.user_id), show_user=show)


# --- enabled --------------------------------------------------------------


@router.get("/enabled")
async def enabled(current_user: User = Depends(get_current_user)):
    """Whether album requests are on, so the web app can show them without a 404."""
    return {"enabled": _cfg is not None}


# --- search ---------------------------------------------------------------


@router.get("/search")
async def search(
    q: str = Query(..., min_length=2, max_length=200),
    cfg: LidarrConfig = Depends(get_lidarr_config),
    client: LidarrClient = Depends(get_lidarr_client),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    recent = _searches.setdefault(current_user.id, deque())
    now_s = time.monotonic()
    while recent and now_s - recent[0] > SEARCH_WINDOW_S:
        recent.popleft()
    if len(recent) >= SEARCH_LIMIT:
        raise HTTPException(status_code=429, detail="too many searches, wait a minute")
    recent.append(now_s)
    try:
        found = await client.lookup(album_term(q))
    except LidarrUnavailable as exc:
        raise _unavailable(exc)
    except LidarrError as exc:
        raise HTTPException(
            status_code=502, detail="lidarr refused the search"
        ) from exc
    found = [i for i in found if isinstance(i, dict) and i.get("foreignAlbumId")][:25]
    ids = [i["foreignAlbumId"] for i in found]
    reqs = (
        {
            r.foreign_album_id: r
            for r in (
                await db.execute(
                    select(LidarrRequest).where(LidarrRequest.foreign_album_id.in_(ids))
                )
            ).scalars()
        }
        if ids
        else {}
    )
    keys = {
        i["foreignAlbumId"]: albums.match_key(
            str(i.get("title") or ""),
            str((i.get("artist") or {}).get("artistName") or ""),
        )
        for i in found
    }
    have: dict[str, tuple[str, int]] = {}
    if keys:
        visible = or_(Song.owner_id.is_(None), Song.owner_id == current_user.id)
        rows = await db.execute(
            select(Album.match_key, Album.id, func.count(Song.uuid))
            .join(Song, Song.album_id == Album.id)
            .where(
                Album.match_key.in_(set(keys.values())),
                visible,
                Song.parent_song_id.is_(None),
            )
            .group_by(Album.match_key, Album.id)
        )
        for key, album_id, n in rows.all():
            if key not in have or n > have[key][1]:
                have[key] = (album_id, n)
    items = []
    for i in found:
        mbid = i["foreignAlbumId"]
        req = reqs.get(mbid)
        hit = have.get(keys[mbid])
        items.append(
            {
                "foreign_album_id": mbid,
                "title": i.get("title"),
                "artist": (i.get("artist") or {}).get("artistName"),
                "year": _year(i),
                "track_count": _track_count(i),
                "cover_url": _cover(i),
                "album_type": i.get("albumType"),
                "request": {"id": req.id, "status": req.status} if req else None,
                "in_songbird": {"album_id": hit[0], "songs": hit[1]} if hit else None,
            }
        )
    return {"items": items}


# --- requests -------------------------------------------------------------


class RequestBody(BaseModel):
    foreign_album_id: str = Field(..., pattern=_MBID)


@router.post("/requests")
async def create_request(
    body: RequestBody,
    response: Response,
    background: BackgroundTasks,
    cfg: LidarrConfig = Depends(get_lidarr_config),
    client: LidarrClient = Depends(get_lidarr_client),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    mbid = body.foreign_album_id.lower()
    existing = (
        await db.execute(
            select(LidarrRequest).where(LidarrRequest.foreign_album_id == mbid)
        )
    ).scalar_one_or_none()
    if existing:
        response.status_code = status.HTTP_200_OK
        return await _out(db, existing, viewer=current_user)
    await db.commit()  # no transaction held across Lidarr calls
    has_files = complete = False
    detail: dict = {}
    try:
        item = await client.lookup_mbid(mbid)
        if item is None:
            raise HTTPException(status_code=404, detail="album not found")
        if item.get("id"):
            lidarr_id = item["id"]
            album = await client.album(lidarr_id)
            has_files, complete = _on_disk(album)
            # Whole album on disk: just import it. Part of it: search for the
            # rest only if that can't replace the tracks Lidarr has; else
            # import what's there. No files: search.
            if (
                has_files
                and not complete
                and not await client.search_keeps_files(album)
            ):
                detail["search_blocked"] = UPGRADES
                complete = True  # import what's there, search nothing
            if not complete:
                await client.monitor([lidarr_id])
        else:
            added = await client.add_album(
                item,
                quality_profile_id=cfg.quality_profile_id,
                metadata_profile_id=cfg.metadata_profile_id,
                root_folder=cfg.root_folder,
            )
            lidarr_id = (added or {}).get("id")
            if not lidarr_id:
                raise HTTPException(
                    status_code=502, detail="lidarr did not add the album"
                )
            # Only an artist this request brought into Lidarr: one already
            # there may be unmonitored on purpose.
            new_artist = not item.get("artistId") and not (
                item.get("artist") or {}
            ).get("id")
            if new_artist and (added or {}).get("artistId"):
                await client.monitor_artist(added["artistId"])
                # Lidarr's refresh of a new artist can unmonitor it again; the
                # poller re-checks while the request is open.
                detail["artist_added"] = added["artistId"]
    except LidarrUnavailable as exc:
        raise _unavailable(exc)
    except LidarrError as exc:
        raise HTTPException(
            status_code=502, detail="lidarr refused the request"
        ) from exc

    req = LidarrRequest(
        id=service.new_id(),
        user_id=current_user.id,
        foreign_album_id=mbid,
        lidarr_album_id=lidarr_id,
        title=str(item.get("title") or "Unknown album"),
        artist=str((item.get("artist") or {}).get("artistName") or "Unknown artist"),
        year=_year(item),
        cover_url=_cover(item),
        tracks_total=_track_count(item) or 0,
        status="importing" if complete else "searching",
        detail=detail,
    )
    db.add(req)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raced = (
            await db.execute(
                select(LidarrRequest).where(LidarrRequest.foreign_album_id == mbid)
            )
        ).scalar_one()
        response.status_code = status.HTTP_200_OK
        return await _out(db, raced, viewer=current_user)
    service.add_event(db, req, "requested", "requested", {"by": current_user.username})
    if complete:
        service.add_event(
            db,
            req,
            "in_lidarr",
            (
                "Lidarr has part of this album; importing those tracks only: "
                + UPGRADES
                if detail.get("search_blocked")
                else "Lidarr already has this album; importing its files"
            ),
        )
        await db.commit()
        background.add_task(_import_from_lidarr, cfg, client, req.id)
    else:
        if has_files:
            service.add_event(
                db,
                req,
                "in_lidarr",
                "Lidarr has part of this album; importing those tracks and "
                "searching for the rest",
            )
            background.add_task(importer.import_from_lidarr, cfg, client, req.id, True)
        await db.commit()
        try:
            command = await client.album_search([lidarr_id])
        except LidarrError as exc:
            logger.info("lidarr search not started: %s", exc)
            service.set_detail(req, problem="search could not start yet; use retry")
        else:
            service.searched(db, req, command)
        await db.commit()
    response.status_code = status.HTTP_201_CREATED
    return await _out(db, req, viewer=current_user)


async def _import_from_lidarr(cfg: LidarrConfig, client: LidarrClient, request_id: str):
    """Background import of an album's files already in Lidarr."""
    try:
        if await importer.import_from_lidarr(cfg, client, request_id):
            return
        message = "Lidarr has no files for this album any more; retry to search"
    except Exception:
        logger.exception("lidarr import from library failed for %s", request_id)
        message = "Lidarr's files could not be read; retry to try again"
    async with service.locked(request_id, ("importing",)) as (db, req):
        if req is not None:
            service.fail(db, req, "import_failed", message)


@router.get("/requests")
async def list_requests(
    scope: str = Query("mine", pattern="^(mine|all)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    cfg: LidarrConfig = Depends(get_lidarr_config),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = select(LidarrRequest)
    if scope == "all":
        if current_user.role != Role.admin:
            raise HTTPException(status_code=403, detail="Admin access required")
    else:
        query = query.where(LidarrRequest.user_id == current_user.id)
    total = (
        await db.execute(select(func.count()).select_from(query.subquery()))
    ).scalar_one()
    reqs = (
        (
            await db.execute(
                query.order_by(LidarrRequest.created_at.desc(), LidarrRequest.id)
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    names = await _usernames(db, reqs)
    return {
        "total": total,
        "items": [service.public(r, None, names.get(r.user_id)) for r in reqs],
    }


@router.get("/requests/{request_id}")
async def get_request(
    request_id: str = Path(..., max_length=64),
    cfg: LidarrConfig = Depends(get_lidarr_config),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    req = await _load(db, request_id)
    return await _out(db, req, with_events=True, viewer=current_user)


def _on_disk(album: dict | None) -> tuple[bool, bool]:
    """(Lidarr has some of the album's files, has all of them).

    ``totalTrackCount`` is the monitored release's; ``trackCount`` counts only
    monitored tracks or ones with a file, so for an unmonitored album it
    equals the file count.
    """
    stats = (album or {}).get("statistics") or {}
    files = stats.get("trackFileCount") or 0
    tracks = stats.get("totalTrackCount") or stats.get("trackCount") or 0
    return files > 0, files > 0 and files >= tracks


UPGRADES = (
    "searching could make Lidarr replace the tracks it has (its quality "
    "profile allows upgrades, or it upgrades to PROPERs); an admin can turn "
    "those off in Lidarr to search for the rest"
)


def _owns(req: LidarrRequest, user: User) -> bool:
    return req.user_id == user.id or user.role == Role.admin


def _stuck_import(req: LidarrRequest) -> bool:
    return (
        req.status == "importing"
        and req.updated_at is not None
        and service.now() - req.updated_at >= IMPORT_STUCK
    )


async def _unclaim(db: AsyncSession, request_id: str, column: str, value) -> None:
    """Give the rate-limit stamp back when the action didn't happen."""
    await db.execute(
        update(LidarrRequest)
        .where(LidarrRequest.id == request_id)
        .values({column: value})
    )
    await db.commit()


# Lidarr queue states a retry may drop: still downloading, or already failed.
# Finished downloads waiting for (or blocked from) import are never dropped.
_DROPPABLE = {"downloading", "downloadFailed", "downloadFailedPending"}


async def _remove_if_empty(tx: TransmissionClient | None, download_id: str) -> None:
    """Take a dropped torrent with no data out of Transmission (files kept)."""
    if tx is None:
        return
    try:
        if await tx.remove_empty(download_id):
            logger.info(
                "lidarr: removed empty torrent %s from transmission", download_id
            )
    except TransmissionUnavailable as exc:
        logger.info(
            "lidarr: empty torrent %s left in transmission: %s", download_id, exc
        )


@router.post("/requests/{request_id}/retry")
async def retry_request(
    background: BackgroundTasks,
    request_id: str = Path(..., max_length=64),
    cfg: LidarrConfig = Depends(get_lidarr_config),
    client: LidarrClient = Depends(get_lidarr_client),
    tx: TransmissionClient | None = Depends(get_transmission),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    req = await _load(db, request_id)
    if not _owns(req, current_user):
        raise HTTPException(
            status_code=403, detail="only the requester or an admin can retry"
        )
    partial = bool((req.detail or {}).get("partial"))
    if (req.status == "imported" and not partial) or (
        req.status == "importing" and not _stuck_import(req)
    ):
        raise HTTPException(status_code=409, detail="already downloaded")
    album_id, download_id = req.lidarr_album_id, req.download_id
    previous = req.last_search_at
    if not await service.claim(db, req.id, "last_search_at", RETRY_EVERY):
        raise HTTPException(
            status_code=429, detail="searched recently, try again later"
        )
    try:
        album = await client.album(album_id)
        has_files, complete = _on_disk(album)
        if has_files and (
            complete or req.reason == "import_failed" or req.status == "importing"
        ):
            # Lidarr has the files (an import that failed or never finished)
            async with service.locked(req.id) as (ldb, locked_req):
                locked_req.status, locked_req.reason = "importing", None
                service.set_detail(locked_req, problem=None)
                service.add_event(
                    ldb,
                    locked_req,
                    "retried",
                    "retried: importing Lidarr's files again",
                    {"by": current_user.username},
                )
            background.add_task(_import_from_lidarr, cfg, client, req.id)
            await db.refresh(req)
            return await _out(db, req, viewer=current_user)
        if has_files and not await client.search_keeps_files(album):
            await _unclaim(db, req.id, "last_search_at", previous)
            raise HTTPException(status_code=409, detail=UPGRADES)
        dropping = False
        if download_id:
            mine = [
                q
                for q in await client.queue(None)
                if (q.get("downloadId") or "").lower() == download_id
            ]
            if any(q.get("albumId") != album_id for q in mine):
                await _unclaim(db, req.id, "last_search_at", previous)
                raise HTTPException(
                    status_code=409,
                    detail="this download also carries other albums; ask an admin",
                )
            if any(q.get("trackedDownloadState") not in _DROPPABLE for q in mine):
                await _unclaim(db, req.id, "last_search_at", previous)
                raise HTTPException(
                    status_code=409,
                    detail="the download finished but Lidarr hasn't imported it; "
                    "ask an admin to look in Lidarr",
                )
            if mine:
                # recorded first: removing it makes Lidarr send DownloadFailure
                async with service.locked(req.id) as (ldb, locked_req):
                    service.drop(locked_req, download_id)
                try:
                    for q in mine:
                        await client.remove_queue(q["id"])
                except LidarrError:
                    async with service.locked(req.id) as (ldb, locked_req):
                        service.undrop(locked_req, download_id)
                    raise
                dropping = True
                await _remove_if_empty(tx, download_id)
        # After dropping a download, pick the next release ourselves: Lidarr's
        # blocklist can miss a torrent and grab the same dead one again.
        command = None if dropping else await client.album_search([album_id])
    except LidarrUnavailable as exc:
        await _unclaim(db, req.id, "last_search_at", previous)
        raise _unavailable(exc)
    except LidarrError as exc:
        await _unclaim(db, req.id, "last_search_at", previous)
        raise HTTPException(status_code=502, detail="lidarr refused the retry") from exc
    async with service.locked(req.id) as (ldb, locked_req):
        locked_req.download_id = None
        service.searched(ldb, locked_req, command)
        if dropping:
            # the background pick is this search's check; if it's lost (a
            # restart), the poller's own check takes over once it's overdue
            service.set_detail(locked_req, picking_since=service.now().isoformat())
        service.add_event(
            ldb,
            locked_req,
            "retried",
            "retried: looking for a different release" if dropping else "retried",
            {"by": current_user.username},
        )
    if dropping:
        background.add_task(_grab_another, client, req.id)
    await db.refresh(req)
    return await _out(db, req, viewer=current_user)


@router.post("/requests/{request_id}/check")
async def check_request(
    request_id: str = Path(..., max_length=64),
    cfg: LidarrConfig = Depends(get_lidarr_config),
    client: LidarrClient = Depends(get_lidarr_client),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    req = await _load(db, request_id)
    if not _owns(req, current_user):
        raise HTTPException(
            status_code=403, detail="only the requester or an admin can check"
        )
    if req.status not in ("searching", "failed"):
        raise HTTPException(
            status_code=409,
            detail="only a request that is searching or failed can be checked",
        )
    previous = req.last_check_at
    if not await service.claim(db, req.id, "last_check_at", CHECK_EVERY):
        raise HTTPException(status_code=429, detail="checked recently, try again later")
    try:
        releases = await client.releases(req.lidarr_album_id)
    except LidarrUnavailable as exc:
        await _unclaim(db, req.id, "last_check_at", previous)
        raise _unavailable(exc)
    except LidarrError as exc:
        await _unclaim(db, req.id, "last_check_at", previous)
        raise HTTPException(status_code=502, detail="lidarr refused the check") from exc
    async with service.locked(req.id, ("searching", "failed")) as (ldb, locked_req):
        if locked_req is not None:
            service.apply_check(ldb, locked_req, releases)
    await db.refresh(req)
    return await _out(db, req, viewer=current_user)


async def _grab_another(client: LidarrClient, request_id: str) -> None:
    try:
        await poller.grab_another(client, request_id)
    except Exception:  # a background task has no caller to tell
        logger.exception("lidarr: picking a release for %s failed", request_id)


# --- webhook --------------------------------------------------------------


@router.post("/webhook")
async def webhook(
    request: Request,
    background: BackgroundTasks,
    x_songbird_token: str = Header(""),
    cfg: LidarrConfig = Depends(get_lidarr_config),
    client: LidarrClient = Depends(get_lidarr_client),
    db: AsyncSession = Depends(get_db),
):
    if not cfg.webhook_secret or not hmac.compare_digest(
        x_songbird_token.encode(), cfg.webhook_secret.encode()
    ):
        raise HTTPException(status_code=401, detail="bad webhook token")
    raw = await request.body()
    if len(raw) > WEBHOOK_MAX_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid json")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="invalid payload")
    event = payload.get("eventType")

    if event == "Grab":
        await _on_grab(db, payload)
        return Response(status_code=202)
    if event == "Download":
        background.add_task(importer.import_download, cfg, payload, client)
        return Response(status_code=202)
    if event in ("DownloadFailure", "ImportFailure"):
        download_id = str(payload.get("downloadId") or "").lower()
        req = await service.by_download_id(db, download_id)
        # a download the request dropped (its own retry removed it) is no news
        if (
            req
            and req.status in service.OPEN
            and download_id not in service.dropped(req)
        ):
            if event == "DownloadFailure":
                service.fail(
                    db,
                    req,
                    "download_failed",
                    "the download failed in the torrent client",
                )
            else:
                service.fail(
                    db, req, "import_failed", "Lidarr could not import the download"
                )
            await db.commit()
        return Response(status_code=202)
    return Response(status_code=204)  # Test and everything else


async def _on_grab(db: AsyncSession, payload: dict) -> None:
    release = payload.get("release") or {}
    download_id = str(payload.get("downloadId") or "").lower() or None
    for album in payload.get("albums") or []:
        if not isinstance(album, dict):
            continue
        req = await service.by_album(
            db,
            album.get("mbId"),
            album.get("id") if isinstance(album.get("id"), int) else None,
        )
        if req is None or req.status not in ("searching", "downloading", "failed"):
            continue
        if download_id and download_id in service.dropped(req):
            continue  # the torrent this request gave up on, grabbed again
        info = {
            "title": release.get("releaseTitle"),
            "indexer": release.get("indexer"),
            "size": (
                release.get("size") if isinstance(release.get("size"), int) else None
            ),
        }
        req.status, req.reason = "downloading", None
        req.download_id = download_id
        service.set_detail(req, release=info, problem=None, stalled=False, progress=0)
        service.add_event(db, req, "grabbed", f"grabbed {info['title']}", info)
    await db.commit()
