import asyncio
import logging
import os
import uuid as _uuid
from typing import Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, model_validator
from songbirdcore.models.itunes_api import ItunesApiSongModel

from .. import database
from ..dependencies import get_current_user, get_db, load_settings
from ..models import EditJobStatus, Role, Song, User
from .. import albums, artwork, crud, file_tags, staging
from ..editor import apply_edits, _is_lossless_eligible
from sqlalchemy.ext.asyncio import AsyncSession

_config = load_settings()
logger = logging.getLogger("uvicorn.error")

router = APIRouter(prefix="/edit", tags=["edit"])


class CutRange(BaseModel):
    start: float = Field(ge=0)
    end: float = Field(ge=0)
    fade_in: float = Field(default=0.0, ge=0)
    fade_out: float = Field(default=0.0, ge=0)


class FadeRange(BaseModel):
    start: float = Field(ge=0)
    end: float = Field(ge=0)
    type: Literal["in", "out"]


class AlbumChoice(BaseModel):
    """The editor's album pick: an existing album, or a new one by name.
    A new one picked from iTunes carries its collection id."""

    id: str | None = Field(default=None, max_length=64)
    name: str | None = Field(default=None, max_length=500)
    artist: str = Field(default="", max_length=500)
    provider_id: str | None = Field(default=None, pattern=r"^\d{1,20}$")

    @model_validator(mode="after")
    def _id_or_name(self):
        if not self.id and not albums.clean(self.name):
            raise ValueError("an album pick needs an id or a name")
        return self


class ArtworkChoice(BaseModel):
    """The art a save gives the song: an https image URL, the art of a song
    the user can see, or an image the user staged."""

    source: Literal["url", "song", "staged"]
    value: str = Field(min_length=1, max_length=2048)

    @model_validator(mode="after")
    def _staged_is_a_uuid(self):
        if self.source == "staged" and not staging.is_staged_id(self.value):
            raise ValueError("a staged artwork id is a UUID")
        return self


class EditParams(BaseModel):
    trim_start: float = Field(default=0.0, ge=0)
    trim_end: float | None = Field(default=None, ge=0)
    volume: float = Field(default=1.0, ge=0.0, le=2.0)
    fades: list[FadeRange] = Field(default_factory=list)
    speed: float = Field(default=1.0, ge=0.25, le=4.0)
    normalize: bool = Field(default=False)
    cuts: list[CutRange] = Field(default_factory=list)
    properties_overrides: dict | None = None
    album: AlbumChoice | None = None
    artwork: ArtworkChoice | None = None


class EditRequest(BaseModel):
    params: EditParams
    overwrite: bool = False
    as_original: bool = False


class EditJobResponse(BaseModel):
    job_id: str
    status: str
    result_song_id: str | None = None
    error: str | None = None
    lossless: bool | None = None
    artwork_failed: bool = False


def _retag_file(
    file_path: str, props: dict | None, picture: bytes | None, strict: bool
) -> None:
    """Write the song's tags and picture into the file. ffmpeg drops both,
    so every save writes them back. Tags never fetch art: the picture is
    the song's stored art. A tag failure raises when `strict` (the user
    changed the tags), and is logged otherwise."""
    if props:
        try:
            model = ItunesApiSongModel.model_validate(props)
        except ValueError:
            if strict:
                raise
            logger.warning("not retagging %s: stored tags don't validate", file_path)
            model = None
        if model is not None:
            if not file_tags.tagger_for(file_path)(file_path, model):
                if strict:
                    raise RuntimeError("failed to tag file with merged properties")
                logger.warning("could not retag %s", file_path)
    if picture:
        artwork.embed(file_path, picture)


class _Art:
    def __init__(self, full: bytes, thumb: bytes, url: str):
        self.full = full
        self.thumb = thumb
        self.url = url


async def _resolve_art(choice: dict, user_id: str) -> _Art:
    """The chosen art as (full, thumb) JPEG and the artworkUrl100 that goes
    with it. Raises ArtworkError."""
    if choice["source"] == "url":
        full, thumb = await artwork.fetch_and_render(choice["value"])
        return _Art(full, thumb, artwork.canonical_url(choice["value"]))
    if choice["source"] == "staged":
        try:
            path = staging.path_of(user_id, choice["value"])
        except ValueError:
            raise artwork.ArtworkError("not a staged id")
        data = await asyncio.to_thread(artwork.read_art, path)
        if data is None:
            raise artwork.ArtworkError("staged artwork is gone")
        full, thumb = await artwork.render_async(data)
        return _Art(full, thumb, "")
    async with database.session_scope() as db:
        song = await crud.get_song_i_can_see(db, user_id, choice["value"])
        if song is None:
            raise artwork.ArtworkError("artwork song not found")
        path = song.artwork_full or song.artwork_thumb
        url = (song.properties or {}).get("artworkUrl100") or ""
    data = await asyncio.to_thread(artwork.read_art, path)
    if data is None:
        raise artwork.ArtworkError("artwork song has no art")
    full, thumb = await artwork.render_async(data)
    return _Art(full, thumb, url)


def _with_art_url(
    props: dict | None, art: _Art | None, failed: bool, overrides: dict | None, previous
) -> dict | None:
    """The result song's tags: artworkUrl100 names the art it ended up with."""
    if props is None:
        return None
    if art is not None:
        return {**props, "artworkUrl100": art.url}
    if failed and overrides and "artworkUrl100" in overrides:
        return {**props, "artworkUrl100": previous or ""}
    return props


async def _run_edit_job(
    job_id: str,
    source_song_id: str,
    user_id: str,
    params: dict,
    overwrite: bool,
    as_original: bool = False,
) -> None:
    # Sessions are scoped tightly here: setup-read → release → ffmpeg/tag IO →
    # finalize-write. Earlier this whole job ran inside one session_scope,
    # which pinned a pool connection for the entire ffmpeg duration
    # (seconds-minutes) and saturated the pool under concurrent edits.
    async with database.session_scope() as db:
        await crud.update_edit_job(db, job_id, EditJobStatus.processing)

        source = await crud.get_song(db, source_song_id)
        if not source or not crud.can_edit(source, user_id):
            await crud.update_edit_job(
                db, job_id, EditJobStatus.failed, error="source song not found"
            )
            return

        pinned_album = params.get("album_id")
        prop_overrides = params.get("properties_overrides") or None
        merged_props: dict | None = None
        if prop_overrides:
            merged_props = {**(source.properties or {}), **prop_overrides}
            if (
                "collectionId" in merged_props
                and merged_props["collectionId"] is not None
            ):
                merged_props["collectionId"] = str(merged_props["collectionId"])

        # Snapshot what we need post-IO so the session can be released.
        source_file_path = source.file_path
        source_uuid = source.uuid
        source_url = source.url
        source_owner_id = source.owner_id
        source_artwork_thumb = source.artwork_thumb
        source_artwork_updated_at = source.artwork_updated_at
        source_artwork_full = source.artwork_full
        source_parent_song_id = source.parent_song_id
        source_properties = source.properties
        source_art_url = (source.properties or {}).get("artworkUrl100")
        root_id = source.root_song_id or source.uuid
        if not overwrite and root_id != source_uuid:
            root = await crud.get_song(db, root_id)
            root_file_path = root.file_path if root else source_file_path
        else:
            root_file_path = source_file_path

    # The art step can fail on its own: the save then completes with the
    # previous art, and the job says so.
    art: _Art | None = None
    artwork_failed = False
    if params.get("artwork"):
        try:
            art = await _resolve_art(params["artwork"], user_id)
        except artwork.ArtworkError as exc:
            logger.warning("edit job %s: artwork failed: %s", job_id, exc)
            artwork_failed = True
        except Exception:
            # Whatever went wrong, the rest of the save still goes through.
            logger.exception("edit job %s: artwork failed", job_id)
            artwork_failed = True

    async def tag(path: str) -> dict | None:
        """The result's tags, written into `path` with its picture."""
        base_props = merged_props if merged_props is not None else source_properties
        final_props = _with_art_url(
            base_props, art, artwork_failed, prop_overrides, source_art_url
        )
        picture = (
            art.full
            if art
            else await asyncio.to_thread(
                artwork.read_art, source_artwork_full or source_artwork_thumb
            )
        )
        await asyncio.to_thread(
            _retag_file, path, final_props, picture, merged_props is not None
        )
        return final_props

    if overwrite:
        dest_path = source_file_path
        base, ext = os.path.splitext(dest_path)
        tmp_path = f"{base}_tmp_{job_id}{ext}"
        # Each job's own, so two saves of one song can't take each other's art.
        art_tmp = f".{job_id}.tmp"
        art_paths: tuple[str, str] | None = None
        try:
            await apply_edits(source_file_path, tmp_path, params)
            final_props = await tag(tmp_path)
            if art:
                art_paths = await asyncio.to_thread(
                    artwork.write_art,
                    source_uuid,
                    art.full,
                    art.thumb,
                    _config.artwork_dir,
                    art_tmp,
                )
            os.replace(tmp_path, dest_path)
            async with database.session_scope() as db:
                if final_props is not None and (merged_props is not None or art):
                    await crud.update_song_properties(
                        db, source_song_id, final_props, album_id=pinned_album
                    )
                if art_paths:
                    # Files first, then the version that art URLs carry.
                    artwork.swap_in(art_paths, art_tmp)
                    await crud.update_song_artwork(db, source_song_id, *art_paths)
                    art_paths = None
                if (
                    (merged_props is not None or art)
                    and source_owner_id == user_id
                    and final_props is not None
                    and crud._is_publish_eligible(
                        final_props,
                        artwork_cached=bool(art) or source_artwork_thumb is not None,
                    )
                ):
                    await crud.publish_song(db, source_song_id, as_original=as_original)
                if art:
                    await _release_staged(db, user_id, source_song_id, params)
                await crud.update_edit_job(
                    db,
                    job_id,
                    EditJobStatus.done,
                    result_song_id=source_song_id,
                    artwork_failed=artwork_failed,
                )
        except Exception as exc:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            if art_paths:
                artwork.discard(art_paths, art_tmp)
            async with database.session_scope() as db:
                await crud.update_edit_job(
                    db, job_id, EditJobStatus.failed, error=str(exc)
                )
    else:
        new_uuid = str(_uuid.uuid4())
        ext = os.path.splitext(root_file_path)[1] or ".mp3"
        dest_path = os.path.join(_config.downloads_dir, f"{new_uuid}{ext}")
        try:
            await apply_edits(root_file_path, dest_path, params)
            final_props = await tag(dest_path)
            if art:
                copy_thumb, copy_full = await asyncio.to_thread(
                    artwork.write_art,
                    new_uuid,
                    art.full,
                    art.thumb,
                    _config.artwork_dir,
                )
                art_version = artwork.next_version(source_artwork_updated_at)
            else:
                copy_thumb, copy_full = await asyncio.to_thread(
                    artwork.copy_artwork,
                    source_artwork_thumb,
                    source_artwork_full,
                    new_uuid,
                    _config.artwork_dir,
                )
                art_version = source_artwork_updated_at
            async with database.session_scope() as db:
                new_song = Song(
                    uuid=new_uuid,
                    url=source_url,
                    file_path=dest_path,
                    properties=final_props,
                    artwork_thumb=copy_thumb,
                    artwork_full=copy_full,
                    artwork_updated_at=art_version,
                    parent_song_id=source_song_id,
                    root_song_id=root_id,
                    owner_id=user_id,
                )
                db.add(new_song)
                await albums.assign_album(db, new_song, pinned=pinned_album)
                await db.commit()

                # Remove source from library — it becomes the hidden "last save"
                await crud.remove_from_library(db, user_id, source_song_id)

                # Enforce 2-edit cap: delete the old grandparent (pre-last-save) if it
                # is not the root and has no other library references.
                if source_parent_song_id and source_parent_song_id != root_id:
                    if (
                        await crud.library_ref_count(db, source_parent_song_id) == 0
                        and await crud.child_ref_count(
                            db, source_parent_song_id, exclude=source_song_id
                        )
                        == 0
                    ):
                        await crud.delete_song(db, source_parent_song_id)
                        source = await crud.get_song(db, source_song_id)
                        if source:
                            source.parent_song_id = root_id
                            await db.commit()

                await crud.add_to_library(db, user_id, new_uuid)
                if art:
                    await _release_staged(db, user_id, source_song_id, params)
                await crud.update_edit_job(
                    db,
                    job_id,
                    EditJobStatus.done,
                    result_song_id=new_uuid,
                    artwork_failed=artwork_failed,
                )
        except Exception as exc:
            if os.path.exists(dest_path):
                os.remove(dest_path)
            artwork.remove_art_dir(new_uuid, _config.artwork_dir)
            async with database.session_scope() as db:
                await crud.update_edit_job(
                    db, job_id, EditJobStatus.failed, error=str(exc)
                )


async def _release_staged(
    db: AsyncSession, user_id: str, source_song_id: str, params: dict
) -> None:
    """After a save used a staged image: the source's draft no longer offers
    it, and the file goes unless another draft names it."""
    staged_id = staging.staged_id_of(params)
    if not staged_id:
        return
    draft = await crud.get_edit_draft(db, user_id, source_song_id)
    if draft is not None and staging.staged_id_of(draft.params) == staged_id:
        draft.params = {k: v for k, v in draft.params.items() if k != "artwork"}
        await db.commit()
    await staging.release(db, user_id, staged_id)


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail
    )


async def _check_artwork(
    db: AsyncSession, user_id: str, song: Song, params: dict
) -> None:
    """Validate the save's art at request time, in place. A changed
    artworkUrl100 is a URL choice (unless one was made); the API's own art
    URL, as old drafts hold it, counts as unchanged."""
    overrides = params.get("properties_overrides")
    if overrides and "artworkUrl100" in overrides:
        new_url = overrides.get("artworkUrl100") or ""
        current = (song.properties or {}).get("artworkUrl100") or ""
        if artwork.is_api_art_url(new_url) or new_url == current:
            overrides.pop("artworkUrl100")
            params["properties_overrides"] = overrides or None
        elif new_url:
            try:
                artwork.check_url(new_url)
            except artwork.UnsafeUrl as exc:
                raise _unprocessable(str(exc))
            if not params.get("artwork"):
                params["artwork"] = {"source": "url", "value": new_url}
    await _check_choice(db, user_id, params.get("artwork"))


async def _album_pick(
    db: AsyncSession, user_id: str, choice: AlbumChoice
) -> tuple[dict, str | None] | None:
    """The three album tags a pick writes, as a set, and the picked album's
    id; None when the picked album is not one the user can see."""
    if not choice.id:
        tags = albums.tags_for_new_album(
            choice.name or "", choice.artist, choice.provider_id
        )
        return tags, None
    album = await albums.visible_album(db, user_id, choice.id)
    if album is None:
        return None
    return albums.tags_for_album(album), album.id


async def draft_missing_fields(db: AsyncSession, user_id: str, song: Song) -> list[str]:
    """What the song would still lack for publishing once the user's draft
    of it is saved: the draft's fields, album pick and artwork count. Without
    a draft, what the saved song lacks."""
    props = dict(song.properties or {})
    has_art = song.artwork_thumb is not None
    draft = await crud.get_edit_draft(db, user_id, song.uuid)
    if draft is not None:
        params = _draft_params(draft.params, user_id)
        overrides = dict(params.properties_overrides or {})
        # As a save does (_check_artwork): the API's own art URL is no new art.
        if artwork.is_api_art_url(overrides.get("artworkUrl100")):
            overrides.pop("artworkUrl100")
        props.update(overrides)
        if params.album is not None:
            pick = await _album_pick(db, user_id, params.album)
            if pick is not None:
                props.update(pick[0])
        if params.artwork is not None:
            has_art = True
    return crud._get_missing_fields(props, artwork_cached=has_art)


async def _check_choice(db: AsyncSession, user_id: str, choice: dict | None) -> None:
    if not choice:
        return
    if choice["source"] == "url":
        try:
            artwork.check_url(choice["value"])
        except artwork.UnsafeUrl as exc:
            raise _unprocessable(str(exc))
    elif choice["source"] == "staged":
        # The caller's own file that has since gone passes: the art step then
        # reports artwork_failed rather than losing the whole save.
        if staging.is_anothers(user_id, choice["value"]):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="staged artwork not found"
            )
    else:
        other = await crud.get_song_i_can_see(db, user_id, choice["value"])
        if other is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="artwork song not found"
            )
        if not (other.artwork_full or other.artwork_thumb):
            raise _unprocessable("that song has no artwork")


@router.post(
    "/songs/{id}", response_model=EditJobResponse, status_code=status.HTTP_202_ACCEPTED
)
async def create_edit_job(
    id: str,
    body: EditRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if body.overwrite and current_user.role != Role.admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="only admins can overwrite originals",
        )
    if body.as_original and current_user.role != Role.admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="only admins can publish as original",
        )

    song = await crud.get_song(db, id)
    if not song or not crud.can_edit(song, current_user.id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="song not found"
        )

    params = body.params.model_dump()
    await _check_artwork(db, current_user.id, song, params)
    choice = body.params.album
    if choice is not None:
        pick = await _album_pick(db, current_user.id, choice)
        if pick is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="album not found"
            )
        album_tags, album_id = pick
        if album_id:
            params["album_id"] = album_id
        params["properties_overrides"] = {
            **(params.get("properties_overrides") or {}),
            **album_tags,
        }

    job = await crud.create_edit_job(db, id, current_user.id, params)
    background_tasks.add_task(
        _run_edit_job,
        job.id,
        id,
        current_user.id,
        params,
        body.overwrite,
        body.as_original,
    )
    return EditJobResponse(job_id=job.id, status=job.status.value)


class DraftResponse(BaseModel):
    params: EditParams
    updated_at: str


class DraftSummaryResponse(BaseModel):
    song_id: str
    properties: dict | None
    artwork_cached: bool
    artwork_updated_at: int | None = None
    updated_at: str


@router.get("/drafts", response_model=list[DraftSummaryResponse])
async def list_drafts(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await crud.list_user_drafts(db, current_user.id)


@router.get("/songs/{id}/draft", response_model=DraftResponse)
async def get_draft(
    id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    draft = await crud.get_edit_draft(db, current_user.id, id)
    if not draft:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no draft")
    return DraftResponse(
        params=_draft_params(draft.params, current_user.id),
        updated_at=draft.updated_at.isoformat(),
    )


def _draft_params(params: dict, user_id: str) -> EditParams:
    """A stored draft, reading its artwork tolerantly: one that no longer
    parses, or a staged image whose file is gone, is dropped."""
    params = dict(params)
    choice = params.pop("artwork", None)
    parsed = EditParams(**params)
    if choice is None:
        return parsed
    try:
        parsed.artwork = ArtworkChoice.model_validate(choice)
    except ValueError:
        logger.warning("draft of %s: dropping unreadable artwork %r", user_id, choice)
        return parsed
    if parsed.artwork.source == "staged" and not staging.exists(
        user_id, parsed.artwork.value
    ):
        parsed.artwork = None
    return parsed


@router.put("/songs/{id}/draft", status_code=status.HTTP_204_NO_CONTENT)
async def save_draft(
    id: str,
    body: EditParams,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    song = await crud.get_song(db, id)
    if not song or not crud.can_edit(song, current_user.id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="song not found"
        )
    await _check_choice(
        db, current_user.id, body.artwork.model_dump() if body.artwork else None
    )
    await crud.upsert_edit_draft(db, current_user.id, id, body.model_dump())


@router.delete("/songs/{id}/draft", status_code=status.HTTP_204_NO_CONTENT)
async def delete_draft(
    id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await crud.delete_edit_draft(db, current_user.id, id)


@router.get("/jobs/{job_id}", response_model=EditJobResponse)
async def get_edit_job_status(
    job_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    job = await crud.get_edit_job(db, job_id)
    if not job or job.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="job not found"
        )
    params = job.params or {}
    lossless = _is_lossless_eligible(
        volume=params.get("volume") or 1.0,
        fades=[
            f
            for f in (params.get("fades") or [])
            if float(f.get("end", 0)) > float(f.get("start", 0))
        ],
        speed=params.get("speed") or 1.0,
        normalize=params.get("normalize") or False,
        cuts=[
            c
            for c in (params.get("cuts") or [])
            if float(c.get("end", 0)) > float(c.get("start", 0))
        ],
    )
    return EditJobResponse(
        job_id=job.id,
        status=job.status.value,
        result_song_id=job.result_song_id,
        error=job.error,
        lossless=lossless,
        artwork_failed=job.artwork_failed,
    )


MAX_STAGED_BYTES = artwork.MAX_IMAGE_BYTES


class StagedArtworkResponse(BaseModel):
    id: str


@router.post("/staged-artwork", response_model=StagedArtworkResponse)
async def stage_artwork(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Keep an image for a later save; nothing changes until a save uses it."""
    if file.size is not None and file.size > MAX_STAGED_BYTES:
        raise HTTPException(
            status_code=413, detail="Artwork file too large (max 10 MB)"
        )
    content = await file.read(MAX_STAGED_BYTES + 1)
    if len(content) > MAX_STAGED_BYTES:
        raise HTTPException(
            status_code=413, detail="Artwork file too large (max 10 MB)"
        )
    try:
        staged_id = await staging.stage(db, current_user.id, content)
    except artwork.UnsupportedFormat as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except artwork.ArtworkError as exc:
        raise _unprocessable(str(exc))
    except staging.StagingFull as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return StagedArtworkResponse(id=staged_id)


@router.get("/staged-artwork/{staged_id}")
async def preview_staged_artwork(
    staged_id: str,
    current_user: User = Depends(get_current_user),
):
    """The staged image, to its owner only."""
    if not staging.exists(current_user.id, staged_id):
        raise HTTPException(status_code=404, detail="staged artwork not found")
    return FileResponse(
        staging.path_of(current_user.id, staged_id),
        media_type="image/jpeg",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
