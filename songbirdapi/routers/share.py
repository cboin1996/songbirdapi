import html
import logging
import mimetypes
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import AsyncGenerator, Literal
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    FileResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.concurrency import iterate_in_threadpool
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from .. import albums, crud, share_zip
from ..database import session_scope
from ..dependencies import get_current_user, get_db
from ..filenames import content_disposition, song_filename
from .schemas import AddedResponse
from ..models import Song, SongShareToken, User, UserSong

router = APIRouter(prefix="/share", tags=["share"])
logger = logging.getLogger("uvicorn.error")


class ShareTokenResponse(BaseModel):
    token: str
    expires_at: str


class SharedSong(BaseModel):
    song_id: str
    properties: dict | None
    artwork_updated_at: int | None = None
    # True when the server holds the art, so a player asks it rather than iTunes.
    artwork_cached: bool = False


class ShareInfoResponse(BaseModel):
    token: str
    expires_at: str
    kind: Literal["song", "album", "playlist"] = "song"
    # A song link: the song, as before.
    song_id: str | None = None
    properties: dict | None = None
    artwork_updated_at: int | None = None
    artwork_cached: bool = False
    # An album or playlist link: its name (and an album's artist), and its
    # public songs as they are now.
    name: str | None = None
    artist: str | None = None
    songs: list[SharedSong] | None = None


@router.post("/songs/{song_id}", response_model=ShareTokenResponse)
async def create_share_link(
    song_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    song = await crud.get_song(db, song_id)
    if not song:
        raise HTTPException(status_code=404, detail="Song not found")
    entry = await crud.create_share_token(db, song_id, current_user.id)
    return ShareTokenResponse(
        token=entry.token, expires_at=entry.expires_at.isoformat()
    )


async def _collection_link(
    db: AsyncSession, user_id: str, **target: str
) -> "ShareTokenResponse":
    # A link that would show nothing is refused up front.
    try:
        await _collection(db, SongShareToken(**target))
    except HTTPException:
        raise HTTPException(status_code=409, detail="nothing public to share")
    entry = await crud.create_share_token(
        db, None, user_id, ttl_days=crud.COLLECTION_SHARE_DAYS, **target
    )
    return ShareTokenResponse(
        token=entry.token, expires_at=entry.expires_at.isoformat()
    )


@router.post("/albums/{album_id}", response_model=ShareTokenResponse)
async def create_album_share_link(
    album_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Anyone who can see the album may share it; the link holds its public songs."""
    album = await albums.visible_album(db, current_user.id, album_id)
    if album is None:
        raise HTTPException(status_code=404, detail="Album not found")
    return await _collection_link(db, current_user.id, album_id=album.id)


@router.post("/playlists/{playlist_id}", response_model=ShareTokenResponse)
async def create_playlist_share_link(
    playlist_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Only the playlist's owner may share it."""
    playlist = await crud.get_playlist(db, playlist_id)
    if playlist is None or playlist.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return await _collection_link(db, current_user.id, playlist_id=playlist.id)


def _validate_token(entry, token: str):
    if not entry:
        raise HTTPException(status_code=404, detail="Share link not found or expired")
    if entry.expires_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="Share link has expired")


async def _valid_entry(db: AsyncSession, token: str) -> SongShareToken:
    entry = await crud.get_share_token(db, token)
    _validate_token(entry, token)
    return entry


@dataclass
class _Collection:
    name: str
    artist: str | None
    songs: list[Song]


async def _collection(db: AsyncSession, entry: SongShareToken) -> _Collection:
    """What a collection link holds now (public songs only); 410 when none are left."""
    if entry.album_id:
        album = await albums.get_album(db, entry.album_id)
        name, artist = (album.name, album.artist) if album else ("", "")
        songs = await albums.public_songs(db, entry.album_id) if album else []
    else:
        playlist = await crud.get_playlist(db, entry.playlist_id)
        name, artist = (playlist.name, None) if playlist else ("", None)
        songs = (
            [
                s
                for s in await crud.get_playlist_songs(db, entry.playlist_id)
                if s.owner_id is None
            ]
            if playlist
            else []
        )
    if not songs:
        raise HTTPException(status_code=410, detail="Nothing left to share")
    return _Collection(name, artist, songs)


async def _song_link_song(db: AsyncSession, token: str) -> Song:
    """The song of a song link. A collection link gets 404 here."""
    entry = await _valid_entry(db, token)
    song = await crud.get_song(db, entry.song_id) if entry.song_id else None
    if not song:
        raise HTTPException(status_code=404, detail="Song not found")
    return song


async def _collection_song(
    db: AsyncSession, token: str, song_id: str, *, exact: bool = True
) -> Song:
    """A song through a collection link: 404 unless it is in the link's set now.
    A song link gets 404 here.

    One song and one membership check, not the whole set: a collection page
    asks for every row's artwork. `exact=False` (artwork) skips the album's
    duplicate collapse, which only picks between public songs.
    """
    entry = await _valid_entry(db, token)
    if entry.song_id:
        raise HTTPException(status_code=404, detail="Song not found")
    song = await crud.get_song(db, song_id)
    if song is None or song.owner_id is not None:
        raise HTTPException(status_code=404, detail="Song not found")
    if entry.album_id:
        member = song.album_id == entry.album_id and (
            not exact
            or any(
                s.uuid == song_id for s in await albums.public_songs(db, entry.album_id)
            )
        )
    else:
        member = await crud.playlist_has_song(db, entry.playlist_id, song_id)
    if not member:
        raise HTTPException(status_code=404, detail="Song not found")
    return song


@router.get("/{token}/info", response_model=ShareInfoResponse)
async def get_share_info(token: str, db: AsyncSession = Depends(get_db)):
    entry = await _valid_entry(db, token)
    if entry.song_id is None:
        found = await _collection(db, entry)
        return ShareInfoResponse(
            token=token,
            expires_at=entry.expires_at.isoformat(),
            kind="album" if entry.album_id else "playlist",
            name=found.name,
            artist=found.artist,
            songs=[
                SharedSong(
                    song_id=s.uuid,
                    properties=s.properties,
                    artwork_updated_at=s.artwork_updated_at,
                    artwork_cached=s.artwork_thumb is not None,
                )
                for s in found.songs
            ],
        )
    song = await crud.get_song(db, entry.song_id)
    if not song:
        raise HTTPException(status_code=404, detail="Song not found")
    return ShareInfoResponse(
        token=token,
        expires_at=entry.expires_at.isoformat(),
        song_id=song.uuid,
        properties=song.properties,
        artwork_updated_at=song.artwork_updated_at,
        artwork_cached=song.artwork_thumb is not None,
    )


async def _serve_share_artwork(
    token: str, size: str, headers: dict | None = None, song_id: str | None = None
):
    # Release session before serving the file — see get_download.
    async with session_scope() as db:
        if song_id is None:
            song = await _song_link_song(db, token)
        else:
            song = await _collection_song(db, token, song_id, exact=False)
        path = (
            song.artwork_thumb
            if size == "thumb"
            else (song.artwork_full or song.artwork_thumb)
        )
        itunes_url = (song.properties or {}).get("artworkUrl100", "")

    if path and os.path.exists(path):
        return FileResponse(path, media_type="image/jpeg", headers=headers)
    if itunes_url:
        target_size = "200x200bb" if size == "thumb" else "600x600bb"
        return RedirectResponse(
            url=itunes_url.replace("100x100bb", target_size), status_code=302
        )
    raise HTTPException(status_code=404, detail="Artwork not cached")


@router.get("/{token}/artwork/{size}")
async def get_share_artwork(
    token: str,
    size: Literal["thumb", "full"] = "full",
):
    return await _serve_share_artwork(token, size)


# Versioned like the song route: see songs.get_artwork_versioned.
@router.get("/{token}/artwork/{size}/{version}")
async def get_share_artwork_versioned(
    token: str,
    size: Literal["thumb", "full"],
    version: int,
):
    return await _serve_share_artwork(
        token, size, headers={"Cache-Control": "private, max-age=31536000, immutable"}
    )


@router.get("/{token}/songs/{song_id}/artwork/{size}")
async def get_collection_song_artwork(
    token: str, song_id: str, size: Literal["thumb", "full"] = "full"
):
    return await _serve_share_artwork(token, size, song_id=song_id)


@router.get("/{token}/songs/{song_id}/artwork/{size}/{version}")
async def get_collection_song_artwork_versioned(
    token: str, song_id: str, size: Literal["thumb", "full"], version: int
):
    return await _serve_share_artwork(
        token,
        size,
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
        song_id=song_id,
    )


@router.get("/{token}/download")
async def download_shared(token: str, request: Request):
    # Release session before streaming — see get_download.
    async with session_scope() as db:
        song = await _song_link_song(db, token)
        file_path, properties = song.file_path, song.properties
    return _serve_file(file_path, properties, request)


@router.get("/{token}/songs/{song_id}/download")
async def download_collection_song(token: str, song_id: str, request: Request):
    """One song of an album or playlist link."""
    async with session_scope() as db:
        song = await _collection_song(db, token, song_id)
        file_path, properties = song.file_path, song.properties
    return _serve_file(file_path, properties, request)


class SavedPlaylistResponse(BaseModel):
    id: str
    name: str


def _free_name(name: str, taken: set[str]) -> str:
    """`name`, or 'name (2)', 'name (3)' … whichever isn't taken (ignoring case)."""
    lowered = {t.lower() for t in taken}
    candidate, n = name, 1
    while candidate.lower() in lowered:
        n += 1
        candidate = f"{name} ({n})"
    return candidate


@router.post("/{token}/library", response_model=AddedResponse)
async def add_shared_to_library(
    token: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """A collection link's public songs into the visitor's library."""
    entry = await _valid_entry(db, token)
    if entry.song_id:
        raise HTTPException(status_code=404, detail="Not a collection link")
    songs = (await _collection(db, entry)).songs
    added = await albums.add_songs_to_library(
        db, current_user.id, [s.uuid for s in songs]
    )
    await db.commit()
    return AddedResponse(added=added)


@router.post("/{token}/playlist", response_model=SavedPlaylistResponse)
async def save_shared_playlist(
    token: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """A one-time copy of a playlist link: a playlist of the visitor's own with
    the same name (numbered on a clash) and songs in the same order, each also
    added to their library."""
    entry = await _valid_entry(db, token)
    if not entry.playlist_id:
        raise HTTPException(status_code=404, detail="Not a playlist link")
    found = await _collection(db, entry)
    name, songs = found.name, found.songs
    taken = {p.name for p in await crud.list_playlists(db, current_user.id)}
    song_ids = [s.uuid for s in songs]
    await albums.add_songs_to_library(db, current_user.id, song_ids)
    playlist = await crud.create_playlist(
        db, current_user.id, _free_name(name or "Shared playlist", taken)
    )
    await crud.bulk_add_songs_to_playlist(db, playlist.id, song_ids)
    return SavedPlaylistResponse(id=playlist.id, name=playlist.name)


BUSY = "busy, try again in a minute"
TOO_LARGE = "too large, download per song"


async def _zip_plan(token: str):
    """(name, entries) for a collection link, in a short session released before
    any streaming. 404 for a song link, 410 when nothing is left, 413 when the
    files on disk add up to more than the limit."""
    async with session_scope() as db:
        entry = await _valid_entry(db, token)
        if entry.song_id:
            raise HTTPException(status_code=404, detail="Not a collection link")
        found = await _collection(db, entry)
        name, songs = found.name, found.songs
        rows = [(s.properties, s.file_path) for s in songs]
    entries = share_zip.plan(rows)
    if sum(e.size for e in entries) > share_zip.MAX_BYTES:
        raise HTTPException(status_code=413, detail=TOO_LARGE)
    return name, entries


@router.get("/{token}/zip/check", status_code=204)
async def check_collection_zip(token: str):
    """Would a zip start now? 204, or 413 too large, or 429 busy. The page asks
    first, so it can say why instead of opening an error."""
    await _zip_plan(token)
    if not share_zip.has_slot():
        raise HTTPException(status_code=429, detail=BUSY)
    return Response(status_code=204)


_REFUSALS = {429: "busy", 413: "too-large"}


def _back_to_page(token: str, error: HTTPException) -> HTMLResponse:
    """A browser that followed the zip link sees the share page, with why, not
    raw JSON. A meta refresh, not a redirect: the web's proxy follows those."""
    target = html.escape(
        f"/share/{quote(token, safe='')}?zip={_REFUSALS[error.status_code]}"
    )
    return HTMLResponse(
        f'<!doctype html><meta http-equiv="refresh" content="0;url={target}">'
        f'<a href="{target}">{html.escape(error.detail)}</a>',
        status_code=error.status_code,
    )


@router.get("/{token}/zip")
async def download_collection_zip(token: str, request: Request):
    """Every song of an album or playlist link, as one zip streamed as it is built."""
    try:
        name, entries = await _zip_plan(token)
        if not share_zip.try_acquire():
            raise HTTPException(status_code=429, detail=BUSY)
    except HTTPException as error:
        if error.status_code in _REFUSALS and "text/html" in request.headers.get(
            "accept", ""
        ):
            return _back_to_page(token, error)
        raise
    stats = {"bytes": 0}
    started = time.monotonic()

    zip_bytes = share_zip.stream(entries, stats)

    def done(outcome: str) -> None:
        zip_bytes.close()  # its open file, if any; the thread has returned
        share_zip.release()
        logger.info(
            "share zip %s: %s, %d bytes in %.1fs",
            token[:8],
            outcome,
            stats["bytes"],
            time.monotonic() - started,
        )

    filename = f"{(name or 'songs')}.zip"
    return _ZipResponse(
        iterate_in_threadpool(zip_bytes),
        on_done=done,
        media_type="application/zip",
        headers={
            "Content-Disposition": content_disposition(
                share_zip.safe_name(filename[:-4])[:116] + ".zip"
            ),
            # Stream through a proxy as read, so the slot tracks the visitor.
            "X-Accel-Buffering": "no",
        },
    )


class _ZipResponse(StreamingResponse):
    """A zip that gives its slot back however the response ends: finished,
    failed, the visitor gone before the first byte (the body never starts, so
    a `finally` inside it would never run), or the visitor no longer reading
    (one chunk not taken within `share_zip.SEND_STALL_S`)."""

    def __init__(self, content, *, on_done, **kwargs) -> None:
        super().__init__(content, **kwargs)
        self._on_done = on_done

    async def __call__(self, scope, receive, send) -> None:
        finished = False

        async def send_or_give_up(message) -> None:
            nonlocal finished
            with anyio.fail_after(share_zip.SEND_STALL_S):
                await send(message)
            finished = message.get("more_body") is False

        outcome = "cancelled"
        try:
            await super().__call__(scope, receive, send_or_give_up)
            outcome = "done" if finished else "visitor left"
        except TimeoutError:
            outcome = "stalled"
        except Exception:
            outcome = "failed"
            raise
        finally:
            with anyio.CancelScope(shield=True):
                await self.body_iterator.aclose()
            self._on_done(outcome)


def _serve_file(file_path: str, properties: dict | None, request: Request):
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Song not found")
    file_size = os.path.getsize(file_path)
    media_type = mimetypes.guess_type(file_path)[0] or "audio/mpeg"
    disposition = content_disposition(song_filename(properties, file_path))
    range_header = request.headers.get("range")

    if not range_header:
        return FileResponse(
            file_path,
            media_type=media_type,
            headers={"Accept-Ranges": "bytes", "Content-Disposition": disposition},
        )

    match = re.match(r"bytes=(\d+)-(\d*)", range_header)
    if not match:
        raise HTTPException(status_code=416, detail="Invalid Range header")

    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else file_size - 1

    if start >= file_size or end >= file_size or start > end:
        raise HTTPException(
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}"},
            detail="Range Not Satisfiable",
        )

    chunk_size = end - start + 1

    async def stream() -> AsyncGenerator[bytes, None]:
        async with await anyio.open_file(file_path, "rb") as f:
            await f.seek(start)
            remaining = chunk_size
            while remaining > 0:
                data = await f.read(min(65536, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    return StreamingResponse(
        stream(),
        status_code=206,
        media_type=media_type,
        headers={
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(chunk_size),
            "Content-Disposition": disposition,
        },
    )
