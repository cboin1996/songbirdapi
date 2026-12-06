"""Album requests through Lidarr: search, request, status, retry, webhook.

Every route answers 404 unless ``lidarr_url`` is set.
"""

import hmac
import json
import logging
import re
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
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import albums
from ..dependencies import get_current_user, get_db, load_settings
from ..lidarr import config as lidarr_config
from ..lidarr import importer, service
from ..lidarr.client import LidarrClient, LidarrError, LidarrUnavailable
from ..lidarr.config import LidarrConfig
from ..lidarr.transmission import TransmissionClient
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
CHECK_EVERY = timedelta(minutes=30)
WEBHOOK_MAX_BYTES = 1_000_000
BUSY = "music search is busy, try again in a minute"
_MBID = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"

_cfg = lidarr_config.from_settings(load_settings())
_client: LidarrClient | None = None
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


async def _out(db: AsyncSession, req: LidarrRequest, with_events: bool = False) -> dict:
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
    return service.public(req, events, names.get(req.user_id))


# --- search ---------------------------------------------------------------


@router.get("/search")
async def search(
    q: str = Query(..., min_length=2, max_length=200),
    cfg: LidarrConfig = Depends(get_lidarr_config),
    client: LidarrClient = Depends(get_lidarr_client),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        found = await client.lookup(q)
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
        return await _out(db, existing)
    try:
        item = await client.lookup_mbid(mbid)
        if item is None:
            raise HTTPException(status_code=404, detail="album not found")
        if item.get("id"):
            lidarr_id = item["id"]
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
            if (added or {}).get("artistId"):
                await client.monitor_artist(added["artistId"])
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
        status="searching",
        detail={},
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
        return await _out(db, raced)
    service.add_event(db, req, "requested", f"requested by {current_user.username}")
    try:
        await service.start_search(db, req, client)
    except LidarrError as exc:
        service.set_detail(req, problem="search could not start yet; use retry")
        logger.info("lidarr search not started: %s", exc)
    await db.commit()
    response.status_code = status.HTTP_201_CREATED
    return await _out(db, req)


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
    return await _out(db, await _load(db, request_id), with_events=True)


def _too_soon(last, every: timedelta) -> bool:
    return bool(last) and service.now() - last < every


@router.post("/requests/{request_id}/retry")
async def retry_request(
    request_id: str = Path(..., max_length=64),
    cfg: LidarrConfig = Depends(get_lidarr_config),
    client: LidarrClient = Depends(get_lidarr_client),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    req = await _load(db, request_id)
    if req.user_id != current_user.id and current_user.role != Role.admin:
        raise HTTPException(
            status_code=403, detail="only the requester or an admin can retry"
        )
    if req.status in ("importing", "imported"):
        raise HTTPException(status_code=409, detail="already downloaded")
    if _too_soon(req.last_search_at, RETRY_EVERY):
        raise HTTPException(
            status_code=429, detail="searched recently, try again later"
        )
    try:
        if req.status == "downloading" or req.download_id:
            for rec in await client.queue([req.lidarr_album_id]):
                await client.remove_queue(rec["id"])
            req.download_id = None
        await service.start_search(db, req, client)
    except LidarrUnavailable as exc:
        raise _unavailable(exc)
    except LidarrError as exc:
        raise HTTPException(status_code=502, detail="lidarr refused the retry") from exc
    service.add_event(db, req, "retried", f"retried by {current_user.username}")
    await db.commit()
    return await _out(db, req)


@router.post("/requests/{request_id}/check")
async def check_request(
    request_id: str = Path(..., max_length=64),
    cfg: LidarrConfig = Depends(get_lidarr_config),
    client: LidarrClient = Depends(get_lidarr_client),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    req = await _load(db, request_id)
    if req.status in ("importing", "imported"):
        raise HTTPException(status_code=409, detail="already downloaded")
    if _too_soon(req.last_check_at, CHECK_EVERY):
        raise HTTPException(status_code=429, detail="checked recently, try again later")
    try:
        await service.release_check(db, req, client)
    except LidarrUnavailable as exc:
        raise _unavailable(exc)
    except LidarrError as exc:
        raise HTTPException(status_code=502, detail="lidarr refused the check") from exc
    await db.commit()
    return await _out(db, req)


# --- webhook --------------------------------------------------------------


@router.post("/webhook")
async def webhook(
    request: Request,
    background: BackgroundTasks,
    x_songbird_token: str = Header(""),
    cfg: LidarrConfig = Depends(get_lidarr_config),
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
        background.add_task(importer.import_download, cfg, payload)
        return Response(status_code=202)
    if event in ("DownloadFailure", "ImportFailure"):
        req = await service.by_download_id(db, str(payload.get("downloadId") or ""))
        if req and req.status in service.OPEN:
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
