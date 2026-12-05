import asyncio
import functools
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, List, Literal, Optional, Union

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.logger import logger
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession
from songbirdcore import itunes
from songbirdcore.models.itunes_api import ItunesApiAlbumKeys, ItunesApiSongModel
from songbirdcore.models.modes import Modes

from songbirdapi import crud, file_tags
from ..artwork import UnsafeUrl, check_url, is_api_art_url
from ..crud import _is_publish_eligible
from .edit import draft_missing_fields
from ..database import session_scope
from ..dependencies import get_current_user, get_db, load_settings
from ..models import Role, User

uvicorn_logger = logging.getLogger("uvicorn.error")
logger.handlers = uvicorn_logger.handlers
logger.setLevel(uvicorn_logger.level)

config = load_settings()

ITUNES_TIMEOUT_S = 10
# A search that never returns holds one of these, not the threads logins use.
_itunes_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="itunes")

ROUTE_NAME = "properties"
router = APIRouter(
    prefix=f"/{ROUTE_NAME}",
    tags=[ROUTE_NAME],
    dependencies=[Depends(get_current_user)],
)


class SongResponse(BaseModel):
    uuid: str
    url: str
    file_path: str
    properties: Optional[ItunesApiSongModel]
    owner_id: Optional[str] = None
    source: Optional[str] = None
    artwork_cached: bool = False
    artwork_updated_at: int | None = None
    album_id: Optional[str] = None

    model_config = {"from_attributes": True}

    @model_validator(mode="before")
    @classmethod
    def _compute(cls, data):
        if hasattr(data, "artwork_thumb"):
            return {
                "uuid": data.uuid,
                "url": data.url,
                "file_path": data.file_path,
                "properties": data.properties,
                "owner_id": data.owner_id,
                "source": getattr(data, "source", None),
                "artwork_cached": data.artwork_thumb is not None,
                "artwork_updated_at": data.artwork_updated_at,
                "album_id": data.album_id,
            }
        return data


class TaggedCachedSong(BaseModel):
    uuid: str
    properties: ItunesApiSongModel
    url: str
    file_path: str


class TagResponse(BaseModel):
    song_id: str


class ItunesFilterParams(BaseModel):
    limit: int = Field(10, gt=0, le=200)
    """limit of values to return (iTunes allows up to 200)"""
    query: str
    """value to search itunes for"""
    mode: Modes = Modes.SONG
    """the mode to choose from"""
    lookup: bool = False
    """whether to perform an itunes general search, or a focused search with an id"""


@router.get("/itunes")
async def get_properties_itunes(
    filter_query: Annotated[ItunesFilterParams, Query()],
) -> List[Union[ItunesApiSongModel, ItunesApiAlbumKeys]]:
    """
    Query the itunes earch api
    """
    search = functools.partial(
        itunes.query_api,
        search_variable=filter_query.query,
        limit=filter_query.limit,
        mode=filter_query.mode,
        lookup=filter_query.lookup,
    )
    try:
        # query_api blocks and sets no timeout of its own.
        return await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(_itunes_pool, search),
            ITUNES_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail="iTunes did not answer"
        )


class FilterParams(BaseModel):
    query: str
    limit: int = Field(50, ge=1, le=200)
    offset: int = Field(0, ge=0)
    """results are in a stable order, so pages don't overlap"""


@router.get("", response_model=List[SongResponse])
async def get_properties(
    filter_query: Annotated[FilterParams, Query()],
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await crud.search_songs(
        db,
        filter_query.query,
        user_id=current_user.id,
        limit=filter_query.limit,
        offset=filter_query.offset,
    )


class SuggestionParams(BaseModel):
    field: Literal["artistName", "primaryGenreName"]
    query: str = Field("", max_length=200)


class Suggestion(BaseModel):
    value: str
    count: int


@router.get("/suggestions", response_model=List[Suggestion])
async def get_suggestions(
    params: Annotated[SuggestionParams, Query()],
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Values already on songbird for a field, over songs the caller can see."""
    rows = await crud.suggest_property(db, current_user.id, params.field, params.query)
    return [Suggestion(value=value, count=count) for value, count in rows]


class EligibilityResponse(BaseModel):
    eligible: bool
    missing_fields: list[str]


@router.get("/{song_id}/eligible", response_model=EligibilityResponse)
async def get_song_eligibility(
    song_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: AsyncSession = Depends(get_db),
) -> EligibilityResponse:
    """The editor's badge: what the song would lack for publishing once the
    caller's draft of it is saved. Publishing itself goes by the saved song."""
    song = await crud.get_song(db, song_id)
    if not song or not crud.can_edit(song, current_user.id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Song not found"
        )
    missing = await draft_missing_fields(db, current_user.id, song)
    return EligibilityResponse(eligible=len(missing) == 0, missing_fields=missing)


@router.get("/{id}")
async def get_properties_id(
    id: str, db: AsyncSession = Depends(get_db)
) -> ItunesApiSongModel:
    """Get song properties for a given URL"""
    song = await crud.get_song(db, id)
    if not song:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No song downloaded for url {id}",
        )
    if not song.properties:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Song exists, but no properties found. Use PUT /{ROUTE_NAME} to set them.",
        )
    return ItunesApiSongModel.model_validate(song.properties)


class TagBody(BaseModel):
    properties: ItunesApiSongModel
    song_id: str
    as_original: bool = False


async def _cache_artwork(
    song_id: str, itunes_url: str, file_path: str, held_url: str | None = None
) -> None:
    """Fetch the tagged art, store it as the song's art and embed it in the
    file. A failure leaves the song as it was. `held_url` is the
    `artworkUrl100` the song kept while the new art was fetched: it changes
    only once that art is stored."""
    from .. import artwork

    try:
        full, thumb = await artwork.fetch_and_render(itunes_url)
        paths = await asyncio.to_thread(
            artwork.write_art, song_id, full, thumb, config.artwork_dir
        )
        async with session_scope() as db:
            await crud.update_song_artwork(db, song_id, *paths)
            if held_url is not None:
                await crud.replace_art_url(db, song_id, held_url, itunes_url)
    except Exception:
        logger.exception("could not cache artwork for %s", song_id)
        return
    try:
        await asyncio.to_thread(artwork.embed, file_path, full)
    except Exception:
        logger.exception("could not embed artwork for %s", song_id)


@router.put("")
async def put_properties(
    body: TagBody,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
) -> TagResponse:
    # Open session only for the initial read, release before sync file
    # tagging (the taggers are blocking IO), then re-open for
    # the writes. Holding a session across blocking tagger calls pins a
    # pool connection for hundreds of ms per save and exhausts the pool
    # under concurrent edits.
    claimed = False
    had_art = False
    async with session_scope() as db:
        song = await crud.get_song(db, body.song_id)
        if not song:
            msg = (
                f"Cannot tag song w/ id {body.song_id}, it has not been downloaded yet!"
            )
            logger.error(msg)
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=msg)
        if not os.path.exists(song.file_path):
            msg = f"Cannot tag file {song.file_path}, file does not exist"
            logger.error(msg)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=msg
            )
        existing_artwork_url = (song.properties or {}).get("artworkUrl100") or ""
        artwork_url = body.properties.artworkUrl100 or ""
        if is_api_art_url(artwork_url):
            # The API's own art URL, as an old client sends it: unchanged.
            artwork_url = existing_artwork_url
        fetch_art = artwork_url.startswith("https") and (
            artwork_url != existing_artwork_url or song.artwork_thumb is None
        )
        if artwork_url and artwork_url != existing_artwork_url:
            try:
                check_url(artwork_url)
            except UnsafeUrl as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
                )
        # A shared song (no owner) is open to its first tag; after that, and for
        # any song owned by someone else, only an admin may change it. The same
        # rule guards the art, which a tag can replace.
        if current_user.role != Role.admin:
            if song.owner_id and song.owner_id != current_user.id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden"
                )
            if not song.owner_id:
                # Check and claim in one statement, so two first tags racing
                # cannot both pass.
                claimed = await crud.claim_first_tag(db, body.song_id)
                if not claimed:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Only an admin can retag a shared song",
                    )
        file_path = song.file_path
        had_art = song.artwork_thumb is not None

    try:
        # The taggers never fetch art: the art is fetched safely below and
        # embedded once it is stored.
        result = await asyncio.to_thread(
            file_tags.tagger_for(file_path), file_path, body.properties
        )

        if not result:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Could not tag file with properties from body {body.properties.model_dump_json()}",
            )
    except BaseException:
        # The tag failed: hand the first-tag claim back.
        if claimed:
            async with session_scope() as db:
                await crud.release_tag_claim(db, body.song_id)
        raise

    props = body.properties.model_dump()
    props["collectionId"] = str(props["collectionId"])
    if body.properties.artworkUrl100 and is_api_art_url(body.properties.artworkUrl100):
        props["artworkUrl100"] = existing_artwork_url
    # A song that has art keeps naming it until the new art is stored.
    held_url = existing_artwork_url if fetch_art and had_art else None
    if held_url is not None:
        props["artworkUrl100"] = held_url

    async with session_scope() as db:
        await crud.update_song_properties(db, body.song_id, props, mark_tagged=True)
        song = await crud.get_song(db, body.song_id)
        if (
            song
            and song.owner_id == current_user.id
            and _is_publish_eligible(
                props, artwork_cached=song.artwork_thumb is not None
            )
        ):
            as_original = body.as_original and current_user.role == Role.admin
            await crud.publish_song(db, body.song_id, as_original=as_original)

    if fetch_art:
        background_tasks.add_task(
            _cache_artwork,
            body.song_id,
            artwork_url,
            file_path,
            held_url,
        )

    return TagResponse(song_id=body.song_id)
