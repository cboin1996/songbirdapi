from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from songbirdcore.models.itunes_api import ItunesApiSongModel

from .schemas import AddedResponse
from .. import albums, crud, itunes_lookup
from ..database import get_db
from ..dependencies import get_current_user
from ..models import User
from .songs import AlbumSummary, SongResponse

router = APIRouter(prefix="/albums", tags=["albums"])


class AlbumResult(AlbumSummary):
    # "in library X of Y": X = in_library_count, Y = track_count. An album with no
    # iTunes ID has no stored count: its songs' tags give one when they agree, else
    # it is null and the web shows no total.
    in_library_count: int
    song_count: int
    # "itunes" when the album has a provider id (missing tracks can be checked).
    provider: str | None = None
    # Every song you can see on it is private.
    private: bool = False


class AlbumSearchResponse(BaseModel):
    items: list[AlbumResult]
    has_more: bool
    # With album_artist or track_artist given: the album you can see that a song
    # tagged album `q` by that artist would match, however either is spelled.
    key_match: AlbumResult | None = None


class CatalogSong(SongResponse):
    in_library: bool


class AlbumDetail(BaseModel):
    album: AlbumResult
    songs: list[CatalogSong]


class StoreAlbum(BaseModel):
    """An iTunes album."""

    provider_id: str
    name: str
    artist: str
    track_count: int | None = None


class StoreAlbumRef(BaseModel):
    provider_id: str = Field(max_length=32)
    name: str = Field(max_length=500)
    artist: str = Field(max_length=500)


class MatchRequest(BaseModel):
    items: list[StoreAlbumRef] = Field(max_length=200)


class StoreMatch(BaseModel):
    provider_id: str
    album_id: str
    song_count: int
    in_library_count: int


class MatchResponse(BaseModel):
    matches: list[StoreMatch]


class MissingTracksResponse(BaseModel):
    album: AlbumResult
    # The catalog list, so the page still has the server's tracks when iTunes fails.
    songs: list[CatalogSong]
    # iTunes tracks no catalog song stands for; null when not checked or failed.
    missing: list[ItunesApiSongModel] | None
    # True when iTunes couldn't be reached in time: the web says "couldn't check iTunes".
    error: bool
    # The iTunes album the tracks were checked against; null when none is settled.
    match: StoreAlbum | None = None


def _catalog_songs(listed) -> list[CatalogSong]:
    return [
        CatalogSong(**SongResponse.model_validate(s).model_dump(), in_library=had)
        for s, had in listed
    ]


def _result(album, listed) -> AlbumResult:
    summary = crud.album_summary(album)
    # Never stored: it follows the tags, and only those of songs the caller sees.
    if summary["track_count"] is None and album.provider is None:
        summary["track_count"] = albums.tagged_track_count(
            [s.properties for s, _ in listed]
        )
    return AlbumResult(
        **summary,
        provider=album.provider,
        in_library_count=sum(1 for _, had in listed if had),
        song_count=len(listed),
        private=bool(listed) and all(s.owner_id or s.parent_song_id for s, _ in listed),
    )


@router.get("", response_model=AlbumSearchResponse)
async def search_albums(
    q: str = Query("", max_length=200),
    limit: int = Query(10, ge=1, le=200),
    offset: int = Query(0, ge=0, le=10_000),
    album_artist: str | None = Query(None, max_length=500),
    track_artist: str | None = Query(None, max_length=500),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Albums the caller can see (a public song, or a song in their library)."""
    rows, has_more = await albums.search_visible(db, current_user.id, q, limit, offset)
    match = None
    if album_artist is not None or track_artist is not None:
        match = await albums.visible_by_key(
            db, current_user.id, q, album_artist or "", track_artist or ""
        )
    ids = [a.id for a in rows] + ([match.id] if match else [])
    lists = await albums.catalog_lists(db, current_user.id, list(set(ids)))
    return AlbumSearchResponse(
        items=[_result(a, lists[a.id]) for a in rows],
        has_more=has_more,
        key_match=_result(match, lists[match.id]) if match else None,
    )


@router.post("/match", response_model=MatchResponse)
async def match_store_albums(
    body: MatchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Which of these iTunes albums have songs on songbird that you can see."""
    found = await albums.match_visible(
        db, current_user.id, [(i.provider_id, i.name, i.artist) for i in body.items]
    )
    lists = await albums.catalog_lists(db, current_user.id, list(set(found.values())))
    return MatchResponse(
        matches=[
            StoreMatch(
                provider_id=pid,
                album_id=album_id,
                song_count=len(lists[album_id]),
                in_library_count=sum(1 for _, had in lists[album_id] if had),
            )
            for pid, album_id in found.items()
        ]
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
    provider_id: str | None = Query(None, pattern=r"^[1-9][0-9]{0,19}$"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The tracks of the album's iTunes album that no song on the server stands for.

    The iTunes album is the album's own, else one whose name and artist match
    its own by key: `provider_id` says which when several do. Nothing
    looser, so another album's tracks are never offered for this one. Only the
    album's own is stored (its track count).
    """
    album = await _visible_or_404(db, current_user.id, album_id)
    own = album.provider_id if album.provider == albums.ITUNES else None
    chosen, found = own, None
    match, tracks, count, missing, error = None, None, None, None, False
    try:
        if not own:
            exact = [
                a
                for a in await itunes_lookup.album_search(album.name, album.artist)
                if albums.same_name(album, a["name"], a["artist"])
            ]
            found = next(
                (a for a in exact if a["provider_id"] == provider_id),
                exact[0] if exact else None,
            )
            chosen = found["provider_id"] if found else None
        if chosen:
            tracks, count = await itunes_lookup.album_tracks(chosen)
    except itunes_lookup.LookupFailed:
        error = True
    if tracks is not None:
        if own:
            await albums.set_track_count(db, album, count)
        match = found or {
            "provider_id": chosen,
            "name": tracks[0].collectionName if tracks else album.name,
            "artist": tracks[0].artistName if tracks else album.artist,
        }
        match = {**match, "track_count": count or match.get("track_count")}
    listed = (await albums.catalog_lists(db, current_user.id, [album.id]))[album.id]
    if tracks is not None:
        missing = albums.missing_tracks(
            [t.model_dump() for t in tracks], [s for s, _ in listed]
        )
        # Another iTunes album stands in: a download of one of its tracks must
        # still join this album.
        if not own:
            missing = [{**t, **albums.tags_for_album(album)} for t in missing]
    return MissingTracksResponse(
        album=_result(album, listed),
        songs=_catalog_songs(listed),
        missing=missing,
        error=error,
        match=match,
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
