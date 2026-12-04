"""Staged artwork: an image a user uploaded in the editor that no save has
used yet. It lives under `<staging_dir>/<user id>/<id>.jpg`, re-encoded as
JPEG, outside the artwork folder.

A staged file lives as long as one of its owner's drafts names it. One no
draft names is evicted when the owner stages a sixth, swept after seven
days, and deleted once a save has used it.
"""

import asyncio
import logging
import os
import time
import uuid as _uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import artwork
from .models import SongEditDraft
from .settings import SongbirdServerConfig

logger = logging.getLogger("uvicorn.error")

MAX_PER_USER = 5
MAX_AGE_SECONDS = 7 * 24 * 3600


class StagingFull(Exception):
    """Every staged file of the user is in a draft: nothing to evict."""


_config = SongbirdServerConfig()  # pyright: ignore
SWEEP_ALL_EVERY_SECONDS = 3600
_swept_all = float("-inf")


def staging_dir() -> str:
    return _config.staging_dir


def is_staged_id(value: str) -> bool:
    """A staged id is a UUID in its canonical form, so it can't name a path."""
    try:
        return str(_uuid.UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def path_of(user_id: str, staged_id: str) -> str:
    if not is_staged_id(staged_id) or not is_staged_id(user_id):
        raise ValueError("not a staged id")
    return os.path.join(staging_dir(), user_id, f"{staged_id}.jpg")


def exists(user_id: str, staged_id: str) -> bool:
    try:
        return os.path.isfile(path_of(user_id, staged_id))
    except ValueError:
        return False


def is_anothers(user_id: str, staged_id: str) -> bool:
    """Whether another user holds a staged file of this id."""
    if not is_staged_id(staged_id):
        return False
    try:
        users = os.listdir(staging_dir())
    except FileNotFoundError:
        return False
    return any(u != user_id and exists(u, staged_id) for u in users)


def staged_id_of(params: dict | None) -> str | None:
    choice = (params or {}).get("artwork")
    if isinstance(choice, dict) and choice.get("source") == "staged":
        value = choice.get("value")
        return value if isinstance(value, str) else None
    return None


async def referenced(db: AsyncSession, user_id: str | None = None) -> set[str]:
    """Staged ids that drafts name; one user's drafts, or everyone's."""
    stmt = select(SongEditDraft.params).where(
        SongEditDraft.params["artwork"]["source"].astext == "staged"
    )
    if user_id is not None:
        stmt = stmt.where(SongEditDraft.user_id == user_id)
    rows = (await db.execute(stmt)).scalars().all()
    return {sid for sid in (staged_id_of(p) for p in rows) if sid}


def _files(folder: str) -> list[tuple[float, str, str]]:
    """(mtime, staged id, path) of a user's staged files, oldest first."""
    out = []
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    for name in names:
        staged_id, ext = os.path.splitext(name)
        path = os.path.join(folder, name)
        if ext != ".jpg" or not is_staged_id(staged_id):
            continue
        try:
            out.append((os.path.getmtime(path), staged_id, path))
        except FileNotFoundError:
            continue
    return sorted(out)


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _sweep_folder(folder: str, keep: set[str], now: float) -> list:
    """Delete files older than MAX_AGE_SECONDS that `keep` doesn't name;
    returns the files left."""
    left = []
    for entry in _files(folder):
        mtime, staged_id, path = entry
        if staged_id not in keep and now - mtime > MAX_AGE_SECONDS:
            _remove(path)
        else:
            left.append(entry)
    return left


async def stage(db: AsyncSession, user_id: str, data: bytes) -> str:
    """Decode-check and store an upload; returns its staged id. Raises
    ArtworkError for a bad image and StagingFull when every one of the
    user's staged files is in a draft."""
    full, _thumb = await artwork.render_async(data)
    if time.monotonic() - _swept_all >= SWEEP_ALL_EVERY_SECONDS:
        await sweep_all(db)
    keep = await referenced(db, user_id)
    folder = os.path.join(staging_dir(), user_id)
    staged_id = str(_uuid.uuid4())

    def write() -> None:
        left = _sweep_folder(folder, keep, time.time())
        spare = [e for e in left if e[1] not in keep]
        while len(left) >= MAX_PER_USER:
            if not spare:
                raise StagingFull("too many staged images")
            oldest = spare.pop(0)
            _remove(oldest[2])
            left.remove(oldest)
        os.makedirs(folder, exist_ok=True)
        tmp = os.path.join(folder, f".{staged_id}.part")
        with open(tmp, "wb") as f:
            f.write(full)
        os.replace(tmp, path_of(user_id, staged_id))

    await asyncio.to_thread(write)
    return staged_id


async def sweep_all(db: AsyncSession) -> None:
    """Delete every user's unreferenced staged files older than
    MAX_AGE_SECONDS. Run at startup, and by `stage` at most once an hour."""
    global _swept_all
    _swept_all = time.monotonic()
    keep = await referenced(db)
    root = staging_dir()

    def work() -> None:
        now = time.time()
        try:
            users = os.listdir(root)
        except FileNotFoundError:
            return
        for user_id in users:
            if is_staged_id(user_id):
                _sweep_folder(os.path.join(root, user_id), keep, now)

    await asyncio.to_thread(work)


async def release(db: AsyncSession, user_id: str, staged_id: str) -> None:
    """A save used the file: delete it unless a draft still names it."""
    if staged_id in await referenced(db, user_id):
        return
    try:
        _remove(path_of(user_id, staged_id))
    except ValueError:
        pass
