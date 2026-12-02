from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from songbirdcore.models.itunes_api import ItunesApiSongModel

from .. import albums, crud, itunes_lookup
from ..database import get_db
from ..dependencies import get_current_user
from ..models import User
from .songs import AlbumSummary, SongResponse

router = APIRouter(prefix="/albums", tags=["albums"])


class AlbumResult(AlbumSummary):
    # "in library X of Y": X = in_library_count, Y = track_count; with no
    # track_count the web shows "N songs", N = song_count.
    in_library_count: int
    song_count: int
    # "itunes" when the album has a provider id (missing tracks can be checked).
    provider: str | None = None


class AlbumSearchResponse(BaseModel):
    items: list[AlbumResult]
    has_more: bool


class CatalogSong(SongResponse):
    in_library: bool


class AlbumDetail(BaseModel):
    album: AlbumResult
    songs: list[CatalogSong]


class MissingTracksResponse(BaseModel):
    album: AlbumResult
    # The catalog list, so the page still has the server's tracks when iTunes fails.
    songs: list[CatalogSong]
    # iTunes tracks no catalog song stands for; null when not checked or failed.
    missing: list[ItunesApiSongModel] | None
    # True when iTunes couldn't be reached in time: the web says "couldn't check iTunes".
    error: bool


class AddedResponse(BaseModel):
    added: int


def _catalog_songs(listed) -> list[CatalogSong]:
    return [
        CatalogSong(**SongResponse.model_validate(s).model_dump(), in_library=had)
        for s, had in listed
    ]


def _result(album, listed) -> AlbumResult:
    return AlbumResult(
        **crud.album_summary(album),
        provider=album.provider,
        in_library_count=sum(1 for _, had in listed if had),
        song_count=len(listed),
    )


@router.get("", response_model=AlbumSearchResponse)
async def search_albums(
    q: str = Query("", max_length=200),
    limit: int = Query(10, ge=1, le=200),
    offset: int = Query(0, ge=0, le=10_000),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Albums the caller can see (a public song, or a song in their library)."""
    rows, has_more = await albums.search_visible(db, current_user.id, q, limit, offset)
    lists = await albums.catalog_lists(db, current_user.id, [a.id for a in rows])
    return AlbumSearchResponse(
        items=[_result(a, lists[a.id]) for a in rows],
        has_more=has_more,
    )


async def _visible_or_404(db, user_id: str, album_id: str):
    album = await albums.visible_album(db, user_id, album_id)
    if album is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="album not found"
        )
    return album


@router.get("/{album_id}", response_model=AlbumDetail)
async def get_album(
    album_id: str = Path(..., max_length=64),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The album's catalog list: your songs on it, then public ones you don't have."""
    album = await _visible_or_404(db, current_user.id, album_id)
    listed = (await albums.catalog_lists(db, current_user.id, [album.id]))[album.id]
    return AlbumDetail(
        album=_result(album, listed),
        songs=_catalog_songs(listed),
    )


@router.get("/{album_id}/missing", response_model=MissingTracksResponse)
async def get_missing_tracks(
    album_id: str = Path(..., max_length=64),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The album's iTunes tracks that no song on the server stands for."""
    album = await _visible_or_404(db, current_user.id, album_id)
    missing, error = None, False
    if album.provider == albums.ITUNES and album.provider_id:
        try:
            tracks, count = await itunes_lookup.album_tracks(album.provider_id)
        except itunes_lookup.LookupFailed:
            error = True
        else:
            await albums.set_track_count(db, album, count)
    listed = (await albums.catalog_lists(db, current_user.id, [album.id]))[album.id]
    if album.provider == albums.ITUNES and not error and album.provider_id:
        missing = albums.missing_tracks(
            [t.model_dump() for t in tracks], [s for s, _ in listed]
        )
    return MissingTracksResponse(
        album=_result(album, listed),
        songs=_catalog_songs(listed),
        missing=missing,
        error=error,
    )


@router.post("/{album_id}/library", response_model=AddedResponse)
async def add_album_to_library(
    album_id: str = Path(..., max_length=64),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Add the album's catalog songs you don't have to your library."""
    album = await _visible_or_404(db, current_user.id, album_id)
    added = await albums.add_to_library(db, current_user.id, album.id)
    return AddedResponse(added=added)
