import os
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import session_scope
from ..dependencies import get_current_user, get_db, load_settings
from ..models import User
from .. import crud

_config = load_settings()

router = APIRouter(prefix="/songs", tags=["songs"])


class SongResponse(BaseModel):
    uuid: str
    url: str
    properties: dict | None
    artwork_cached: bool = False
    artwork_updated_at: int | None = None
    owner_id: str | None = None
    root_song_id: str | None = None
    parent_song_id: str | None = None
    source: str | None = None
    album_id: str | None = None

    model_config = {"from_attributes": True}

    @model_validator(mode="before")
    @classmethod
    def _compute_artwork_cached(cls, data):
        if hasattr(data, "artwork_thumb"):
            return {
                "uuid": data.uuid,
                "url": data.url,
                "properties": data.properties,
                "artwork_cached": data.artwork_thumb is not None,
                "artwork_updated_at": data.artwork_updated_at,
                "owner_id": data.owner_id,
                "root_song_id": getattr(data, "root_song_id", None),
                "parent_song_id": getattr(data, "parent_song_id", None),
                "source": getattr(data, "source", None),
                "album_id": getattr(data, "album_id", None),
            }
        return data


class AlbumSummary(BaseModel):
    id: str
    name: str
    artist: str
    track_count: int | None = None


class LibrarySongResponse(SongResponse):
    album: AlbumSummary | None = None
    added_at: str
    last_position: float
    last_played_at: str | None


class SongWithCount(BaseModel):
    uuid: str
    properties: dict | None
    count: int
    source: str | None = None
    artwork_cached: bool = False
    artwork_updated_at: int | None = None


class RecentlyPlayedSong(BaseModel):
    uuid: str
    properties: dict | None
    last_played_at: str
    artwork_cached: bool = False
    artwork_updated_at: int | None = None


class RecentlySavedSong(BaseModel):
    uuid: str
    properties: dict | None
    added_at: str
    artwork_cached: bool = False
    artwork_updated_at: int | None = None


class RecentlyAddedSong(BaseModel):
    uuid: str
    url: str
    properties: dict | None
    artwork_cached: bool = False
    artwork_updated_at: int | None = None
    added_at: str
    source: str | None = None


class ExploreResponse(BaseModel):
    most_played: list[SongWithCount]
    most_downloaded: list[SongWithCount]
    most_libraryed: list[SongWithCount]
    recently_added: list[RecentlyAddedSong]
    your_most_played: list[SongWithCount]
    your_most_downloaded: list[SongWithCount]
    your_recently_saved: list[RecentlySavedSong]
    your_recently_played: list[RecentlyPlayedSong]


@router.get("/", response_model=list[SongResponse])
async def list_songs(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await crud.list_songs(db, user_id=current_user.id)


@router.get("/library", response_model=list[LibrarySongResponse])
async def list_library(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await crud.list_library_with_songs(db, current_user.id)


@router.get("/explore", response_model=ExploreResponse)
async def explore(
    window: Literal["day", "week", "all"] = "week",
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    most_played = await crud.get_popular_songs(db, window, user_id=current_user.id)
    most_downloaded = await crud.get_popular_downloads(
        db, window, user_id=current_user.id
    )
    most_libraryed = await crud.get_most_libraryed(db, window, user_id=current_user.id)
    recently_added_songs = await crud.get_recently_added(
        db, user_id=current_user.id, window=window
    )
    your_most_played = await crud.get_user_most_played(db, current_user.id, window)
    your_most_downloaded = await crud.get_user_most_downloaded(
        db, current_user.id, window
    )
    your_recently_saved = await crud.get_user_recently_saved(
        db, current_user.id, window
    )
    your_recently_played = await crud.get_user_recently_played(
        db, current_user.id, window=window
    )
    recently_added = [
        RecentlyAddedSong(
            uuid=s.uuid,
            url=s.url,
            properties=s.properties,
            added_at=s.created_at.isoformat(),
            source=s.source,
            artwork_cached=s.artwork_thumb is not None,
            artwork_updated_at=s.artwork_updated_at,
        )
        for s in recently_added_songs
    ]
    return ExploreResponse(
        most_played=most_played,
        most_downloaded=most_downloaded,
        most_libraryed=most_libraryed,
        recently_added=recently_added,
        your_most_played=your_most_played,
        your_most_downloaded=your_most_downloaded,
        your_recently_saved=your_recently_saved,
        your_recently_played=your_recently_played,
    )


@router.get("/{id}", response_model=SongResponse)
async def get_song(
    id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    song = await crud.get_song(db, id)
    if not song:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="song not found"
        )
    return song


@router.post("/{id}/play", status_code=204)
async def record_play(
    id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await crud.record_play(db, id, current_user.id)


IMMUTABLE_ART = {"Cache-Control": "private, max-age=31536000, immutable"}


def _is_itunes_art(url: str | None) -> bool:
    """The art route redirects only to iTunes art, never to whatever URL a
    song's tags hold."""
    if not url:
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (
        host == "mzstatic.com" or host.endswith(".mzstatic.com")
    )


async def _serve_artwork(id: str, size: str, headers: dict | None = None):
    from fastapi.responses import RedirectResponse

    # Release the session before serving the file — see get_download in
    # downloads.py for why (avoid pinning a DB connection for the whole
    # streamed response, which exhausts the pool on a /library page that
    # fans out 50+ artwork fetches in parallel).
    async with session_scope() as db:
        song = await crud.get_song(db, id)
        if not song:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Song not found"
            )
        path = (
            song.artwork_thumb
            if size == "thumb"
            else (song.artwork_full or song.artwork_thumb)
        )
        itunes_url = (song.properties or {}).get("artworkUrl100", "")

    if path and os.path.exists(path):
        return FileResponse(path, media_type="image/jpeg", headers=headers)
    if _is_itunes_art(itunes_url):
        target_size = "200x200bb" if size == "thumb" else "600x600bb"
        return RedirectResponse(
            url=itunes_url.replace("100x100bb", target_size), status_code=302
        )
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Artwork not cached"
    )


@router.get("/{id}/artwork/{size}")
async def get_artwork(
    id: str,
    size: Literal["thumb", "full"] = "full",
):
    return await _serve_artwork(id, size)


# The version is only part of the URL: it changes when the art is replaced, so a
# cached copy of the old URL can never be mistaken for the new art. Whatever
# version is asked for, the current art is served, and a stale URL (old tab,
# saved copy) still shows a picture. A redirect to the iTunes art is not
# immutable: its target can change.
@router.get("/{id}/artwork/{size}/{version}")
async def get_artwork_versioned(
    id: str,
    size: Literal["thumb", "full"],
    version: int,
):
    resp = await _serve_artwork(id, size, headers=IMMUTABLE_ART)
    return resp


@router.post("/{id}/artwork", status_code=200)
async def upload_artwork(
    id: str,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    # Authorization check first, then release session before reading body and
    # storing artwork so we don't pin a pool connection during the upload.
    async with session_scope() as db:
        song = await crud.get_song(db, id)
        if not song:
            raise HTTPException(status_code=404, detail="Song not found")
        if (
            song.owner_id
            and song.owner_id != current_user.id
            and current_user.role.value != "admin"
        ):
            raise HTTPException(status_code=403, detail="Forbidden")
        # A shared song takes its first art from anyone; replacing it is for admins.
        if (
            not song.owner_id
            and (song.artwork_thumb or song.artwork_full)
            and current_user.role.value != "admin"
        ):
            raise HTTPException(
                status_code=403, detail="Only an admin can replace shared art"
            )

    from ..artwork import MAX_IMAGE_BYTES as MAX_ARTWORK_BYTES

    if file.size is not None and file.size > MAX_ARTWORK_BYTES:
        raise HTTPException(
            status_code=413, detail="Artwork file too large (max 10 MB)"
        )
    content = await file.read()
    if len(content) > MAX_ARTWORK_BYTES:
        raise HTTPException(
            status_code=413, detail="Artwork file too large (max 10 MB)"
        )

    from ..artwork import ArtworkError, UnsupportedFormat, store_artwork_from_bytes

    try:
        thumb_path, full_path = await store_artwork_from_bytes(
            id, content, _config.artwork_dir
        )
    except UnsupportedFormat as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ArtworkError as e:
        raise HTTPException(status_code=422, detail=str(e))

    async with session_scope() as db:
        await crud.update_song_artwork(db, id, thumb_path, full_path)

    return {"ok": True}
