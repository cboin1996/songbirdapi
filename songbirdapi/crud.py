import functools
import time
import uuid as _uuid
from bisect import bisect_left
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import and_, delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    Album,
    AudioFormat,
    AuthSession,
    EditJob,
    EditJobStatus,
    ImportJob,
    Playlist,
    PlaylistSong,
    RepeatMode,
    Role,
    Song,
    SongDownload,
    SongEditDraft,
    SongPlay,
    SongShareToken,
    User,
    UserOfflineSong,
    UserPlayerState,
    UserSettings,
    UserSong,
)
from . import albums
from .sessions import RevokeReason


async def get_song(db: AsyncSession, uuid: str) -> Optional[Song]:
    result = await db.execute(select(Song).where(Song.uuid == uuid))
    return result.scalar_one_or_none()


async def get_songs_by_url(db: AsyncSession, url: str) -> list[Song]:
    result = await db.execute(select(Song).where(Song.url == url))
    return list(result.scalars().all())


async def insert_song(db: AsyncSession, song: Song) -> Song:
    db.add(song)
    await albums.assign_album(db, song)
    await db.commit()
    await db.refresh(song)
    return song


async def update_song_artwork(
    db: AsyncSession, uuid: str, thumb_path: str | None, full_path: str | None
) -> Optional[Song]:
    song = await get_song(db, uuid)
    if not song:
        return None
    if thumb_path is not None:
        song.artwork_thumb = thumb_path
    if full_path is not None:
        song.artwork_full = full_path
    # The version that art URLs carry. Set here, the one function every art
    # writer calls. Strictly increasing, so two writes in one millisecond differ.
    now = int(time.time() * 1000)
    song.artwork_updated_at = max(now, (song.artwork_updated_at or 0) + 1)
    await db.commit()
    return song


async def claim_first_tag(db: AsyncSession, uuid: str) -> bool:
    """Atomically take the first tag of a shared song. False if already tagged."""
    result = await db.execute(
        update(Song)
        .where(Song.uuid == uuid, Song.tagged_at.is_(None))
        .values(tagged_at=datetime.now(timezone.utc))
    )
    await db.commit()
    return result.rowcount == 1


async def release_tag_claim(db: AsyncSession, uuid: str) -> None:
    await db.execute(update(Song).where(Song.uuid == uuid).values(tagged_at=None))
    await db.commit()


async def update_song_properties(
    db: AsyncSession,
    uuid: str,
    properties: dict,
    mark_tagged: bool = False,
    album_id: str | None = None,
) -> Optional[Song]:
    song = await get_song(db, uuid)
    if not song:
        return None
    song.properties = properties
    # Only a user's tag counts, not the tags read from a fresh download. The first
    # one stays: it is the moment a shared song stopped being open to everyone.
    if mark_tagged and song.tagged_at is None:
        song.tagged_at = datetime.now(timezone.utc)
    left = await albums.assign_album(db, song, pinned=album_id)
    await db.commit()
    await albums.prune_album(db, left)
    await db.refresh(song)
    return song


_PUBLISH_REQUIRED = [
    "trackName",
    "artistName",
    "collectionName",
    "primaryGenreName",
    "releaseDate",
    "trackNumber",
]


def _get_missing_fields(
    properties: dict | None, artwork_cached: bool = False
) -> list[str]:
    if not properties:
        missing = list(_PUBLISH_REQUIRED)
        if not artwork_cached:
            missing.append("artwork")
        return missing
    missing = [f for f in _PUBLISH_REQUIRED if not bool(properties.get(f))]
    if not artwork_cached and not bool(properties.get("artworkUrl100")):
        missing.append("artwork")
    return missing


def _is_publish_eligible(properties: dict | None, artwork_cached: bool = False) -> bool:
    return len(_get_missing_fields(properties, artwork_cached=artwork_cached)) == 0


async def publish_song(
    db: AsyncSession, song_id: str, as_original: bool = False
) -> None:
    song = await get_song(db, song_id)
    if song:
        song.owner_id = None
        song.source = None if as_original else "community"
        # The owner chose this metadata: publishing counts as the first tag, so a
        # shared song is not open to a non-admin retag afterwards.
        if song.tagged_at is None:
            song.tagged_at = datetime.now(timezone.utc)
        if song.album_id:
            await albums.name_from_public(db, song.album_id, [song])
        await db.commit()


def songs_i_can_see(user_id: str):
    """The songs a user can find and borrow from: public originals, and every
    song the user owns. Public edits are reached through their original."""
    return or_(
        and_(Song.owner_id.is_(None), Song.parent_song_id.is_(None)),
        Song.owner_id == user_id,
    )


async def get_song_i_can_see(
    db: AsyncSession, user_id: str, song_id: str
) -> Optional[Song]:
    result = await db.execute(
        select(Song).where(Song.uuid == song_id, songs_i_can_see(user_id))
    )
    return result.scalar_one_or_none()


def can_edit(song: Song, user_id: str) -> bool:
    """A song the user may open in the editor: a public one or their own.
    No admin bypass: an admin edits another user's private song no more than
    anyone else."""
    return song.owner_id is None or song.owner_id == user_id


def _owner_filter(user_id: str | None):
    if user_id:
        return or_(Song.owner_id.is_(None), Song.owner_id == user_id)
    return Song.owner_id.is_(None)


def _contains(column, text: str):
    """Case-insensitive substring match; `%` and `_` in the text are literal."""
    return column.ilike(f"%{albums.like_escape(text)}%", escape="\\")


async def search_songs(
    db: AsyncSession, query: str, user_id: str, limit: int = 50, offset: int = 0
) -> list[Song]:
    search_col = (
        func.coalesce(Song.properties["trackName"].as_string(), "")
        + " "
        + func.coalesce(Song.properties["artistName"].as_string(), "")
        + " "
        + func.coalesce(Song.properties["collectionName"].as_string(), "")
    )
    # Word by word, in any order, punctuation dropped on both sides: "a lots
    # gonna change" finds "A Lot's Gonna Change".
    words = [
        w for w in ("".join(c for c in t if c.isalnum()) for t in query.split()) if w
    ]
    if words:
        plain = func.regexp_replace(search_col, r"[^[:alnum:][:space:]]", "", "g")
        match = and_(*(_contains(plain, w) for w in words))
    else:
        match = _contains(search_col, query)
    result = await db.execute(
        select(Song)
        .where(songs_i_can_see(user_id), match)
        # A stable order, so a later page or a larger limit only appends.
        .order_by(Song.created_at, Song.uuid)
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars().all())


@functools.cache
def _artwork_dir() -> str:
    from .settings import SongbirdServerConfig

    return SongbirdServerConfig().artwork_dir  # pyright: ignore


async def replace_art_url(db: AsyncSession, song_id: str, held: str, new: str) -> None:
    """Point `artworkUrl100` at newly stored art, unless a later save has
    changed it."""
    song = await get_song(db, song_id)
    if song and (song.properties or {}).get("artworkUrl100") == held:
        song.properties = {**song.properties, "artworkUrl100": new}
        await db.commit()


async def suggest_property(
    db: AsyncSession, user_id: str, key: str, query: str, limit: int = 8
) -> list[tuple[str, int]]:
    """Distinct values of a song property containing `query`, most used first."""
    value = Song.properties[key].as_string()
    count = func.count()
    result = await db.execute(
        select(value, count)
        .where(songs_i_can_see(user_id), value != "", _contains(value, query))
        .group_by(value)
        .order_by(count.desc(), func.lower(value), value)
        .limit(limit)
    )
    return [(row[0], row[1]) for row in result.all()]


async def list_songs(db: AsyncSession, user_id: str | None = None) -> list[Song]:
    result = await db.execute(select(Song).where(_owner_filter(user_id)))
    return list(result.scalars().all())


# --- users ---


async def get_user(db: AsyncSession, user_id: str) -> Optional[User]:
    result = await db.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def get_user_by_username(db: AsyncSession, username: str) -> Optional[User]:
    result = await db.execute(select(User).where(User.username == username))
    return result.scalar_one_or_none()


async def get_user_by_email(db: AsyncSession, email: str) -> Optional[User]:
    result = await db.execute(select(User).where(User.email == email))
    return result.scalar_one_or_none()


async def list_users(db: AsyncSession) -> list[User]:
    result = await db.execute(select(User))
    return list(result.scalars().all())


async def create_user(db: AsyncSession, user: User) -> User:
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def update_user(
    db: AsyncSession,
    user_id: str,
    role: Optional[Role] = None,
    is_active: Optional[bool] = None,
) -> Optional[User]:
    user = await get_user(db, user_id)
    if not user:
        return None
    if role is not None:
        user.role = role
    if is_active is not None:
        user.is_active = is_active
    await db.commit()
    await db.refresh(user)
    return user


async def lock_user(db: AsyncSession, user_id: str) -> Optional[User]:
    """The user row, locked until the caller's transaction ends and read as it
    is now. Logins, password changes and disables take it first, so they run one
    at a time per user: a login cannot slip a session past a revoke-all."""
    result = await db.execute(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def create_auth_session(db: AsyncSession, session: AuthSession) -> AuthSession:
    db.add(session)
    await db.commit()
    return session


async def lock_auth_session(db: AsyncSession, sid: str) -> Optional[AuthSession]:
    # FOR UPDATE serialises concurrent refreshes of one session. populate_existing
    # makes sure we act on the row as it is now, not a copy already in the
    # identity map from earlier in this request.
    result = await db.execute(
        select(AuthSession)
        .where(AuthSession.id == sid)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def get_user_and_session(
    db: AsyncSession, user_id: str, sid: str
) -> Optional[tuple[User, AuthSession]]:
    result = await db.execute(
        select(User, AuthSession)
        .join(AuthSession, AuthSession.user_id == User.id)
        .where(User.id == user_id, AuthSession.id == sid)
    )
    row = result.one_or_none()
    return (row[0], row[1]) if row else None


async def revoke_auth_session(
    db: AsyncSession, sid: str, user_id: str, now: datetime, reason: RevokeReason
) -> None:
    await db.execute(
        update(AuthSession)
        .where(
            AuthSession.id == sid,
            AuthSession.user_id == user_id,
            AuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoke_reason=reason.value)
    )
    await db.commit()


async def revoke_user_auth_sessions(
    db: AsyncSession, user_id: str, now: datetime, reason: RevokeReason
) -> None:
    """Revoke every live session of the user. The caller commits."""
    await db.execute(
        update(AuthSession)
        .where(
            AuthSession.user_id == user_id,
            AuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoke_reason=reason.value)
    )


async def prune_auth_sessions(
    db: AsyncSession,
    revoked_before: datetime,
    idle_before: datetime,
    created_before: datetime,
    user_id: Optional[str] = None,
) -> int:
    """Delete dead sessions (of one user, or of everyone): revoked before
    `revoked_before`, idle since before `idle_before`, or created before
    `created_before`. The caller commits."""
    stmt = delete(AuthSession).where(
        or_(
            AuthSession.revoked_at < revoked_before,
            AuthSession.last_used_at < idle_before,
            AuthSession.created_at < created_before,
        )
    )
    if user_id is not None:
        stmt = stmt.where(AuthSession.user_id == user_id)
    result = await db.execute(stmt)
    return result.rowcount


async def revoke_stalest_auth_sessions(
    db: AsyncSession,
    user_id: str,
    keep: int,
    now: datetime,
    idle_since: datetime,
    created_since: datetime,
    reason: RevokeReason,
) -> None:
    """Revoke the user's live sessions beyond the `keep` most recently used.
    The caller commits."""
    excess = (
        select(AuthSession.id)
        .where(
            AuthSession.user_id == user_id,
            AuthSession.revoked_at.is_(None),
            AuthSession.last_used_at >= idle_since,
            AuthSession.created_at >= created_since,
        )
        .order_by(AuthSession.last_used_at.desc(), AuthSession.created_at.desc())
        .offset(keep)
    )
    await db.execute(
        update(AuthSession)
        .where(AuthSession.id.in_(excess.scalar_subquery()))
        .values(revoked_at=now, revoke_reason=reason.value)
        .execution_options(synchronize_session=False)
    )


async def delete_user(db: AsyncSession, user_id: str) -> bool:
    result = await db.execute(delete(User).where(User.id == user_id))
    await db.commit()
    return result.rowcount > 0


# --- library ---


def album_summary(album: Album | None) -> dict | None:
    if album is None:
        return None
    return {
        "id": album.id,
        "name": album.name,
        "artist": album.artist,
        "track_count": album.track_count,
    }


async def list_library_with_songs(db: AsyncSession, user_id: str) -> list[dict]:
    result = await db.execute(
        select(Song, UserSong, Album)
        .join(UserSong, Song.uuid == UserSong.song_id)
        .outerjoin(Album, Album.id == Song.album_id)
        .where(UserSong.user_id == user_id)
        .order_by(UserSong.added_at.desc())
    )
    rows = result.all()
    return [
        {
            "uuid": song.uuid,
            "url": song.url,
            "properties": song.properties,
            "artwork_cached": song.artwork_thumb is not None,
            "artwork_updated_at": song.artwork_updated_at,
            "parent_song_id": song.parent_song_id,
            "root_song_id": song.root_song_id,
            "owner_id": song.owner_id,
            "album_id": song.album_id,
            "album": album_summary(album),
            "added_at": entry.added_at.isoformat(),
            "last_position": entry.last_position,
            "last_played_at": (
                entry.last_played_at.isoformat() if entry.last_played_at else None
            ),
        }
        for song, entry, album in rows
    ]


async def get_library(db: AsyncSession, user_id: str) -> list[UserSong]:
    result = await db.execute(select(UserSong).where(UserSong.user_id == user_id))
    return list(result.scalars().all())


async def get_library_entry(
    db: AsyncSession, user_id: str, song_id: str
) -> Optional[UserSong]:
    result = await db.execute(
        select(UserSong).where(UserSong.user_id == user_id, UserSong.song_id == song_id)
    )
    return result.scalar_one_or_none()


async def add_to_library(db: AsyncSession, user_id: str, song_id: str) -> UserSong:
    existing = await get_library_entry(db, user_id, song_id)
    if existing:
        return existing
    entry = UserSong(user_id=user_id, song_id=song_id)
    db.add(entry)
    await db.commit()
    await db.refresh(entry)
    return entry


async def remove_from_library(db: AsyncSession, user_id: str, song_id: str) -> bool:
    result = await db.execute(
        delete(UserSong).where(UserSong.user_id == user_id, UserSong.song_id == song_id)
    )
    await db.execute(
        delete(UserOfflineSong).where(
            UserOfflineSong.user_id == user_id, UserOfflineSong.song_id == song_id
        )
    )
    await db.commit()
    return result.rowcount > 0


async def bulk_remove_from_library(
    db: AsyncSession, user_id: str, song_ids: list[str]
) -> None:
    await db.execute(
        delete(UserSong).where(
            UserSong.user_id == user_id, UserSong.song_id.in_(song_ids)
        )
    )
    await db.execute(
        delete(UserOfflineSong).where(
            UserOfflineSong.user_id == user_id, UserOfflineSong.song_id.in_(song_ids)
        )
    )
    await db.commit()


async def library_ref_count(db: AsyncSession, song_id: str) -> int:
    result = await db.execute(select(func.count()).where(UserSong.song_id == song_id))
    return result.scalar_one()


async def child_ref_count(
    db: AsyncSession, song_id: str, exclude: str | None = None
) -> int:
    stmt = select(func.count()).where(Song.parent_song_id == song_id)
    if exclude:
        stmt = stmt.where(Song.uuid != exclude)
    result = await db.execute(stmt)
    return result.scalar_one()


async def delete_song(db: AsyncSession, song_id: str) -> None:
    import os

    from .artwork import art_dir, remove_art_dir

    song = await get_song(db, song_id)
    if not song:
        return
    album_id = song.album_id
    await db.execute(delete(SongEditDraft).where(SongEditDraft.song_id == song_id))
    await db.execute(delete(Song).where(Song.uuid == song_id))
    await db.commit()
    await albums.prune_album(db, album_id)
    if song.file_path and os.path.exists(song.file_path):
        try:
            os.remove(song.file_path)
        except OSError:
            pass
    # Copies made before art was copied per song point at their source's art
    # folder: keep a folder another song still uses.
    artwork_dir = _artwork_dir()
    folder = art_dir(song_id, artwork_dir) + os.sep
    in_use = await db.execute(
        select(func.count()).where(
            or_(
                Song.artwork_thumb.startswith(folder, autoescape=True),
                Song.artwork_full.startswith(folder, autoescape=True),
            )
        )
    )
    if in_use.scalar_one() == 0:
        remove_art_dir(song_id, artwork_dir)


# --- plays / downloads ---


def _window_cutoff(window: str) -> datetime | None:
    if window == "day":
        return datetime.now(timezone.utc) - timedelta(days=1)
    if window == "week":
        return datetime.now(timezone.utc) - timedelta(weeks=1)
    return None  # "all"


async def record_play(db: AsyncSession, song_id: str, user_id: str) -> bool:
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    existing = await db.execute(
        select(SongPlay).where(
            SongPlay.song_id == song_id,
            SongPlay.user_id == user_id,
            SongPlay.played_at >= cutoff,
        )
    )
    if existing.scalar_one_or_none():
        return False
    db.add(SongPlay(id=str(_uuid.uuid4()), song_id=song_id, user_id=user_id))
    await db.commit()
    return True


async def record_download(db: AsyncSession, song_id: str, user_id: str) -> None:
    db.add(SongDownload(id=str(_uuid.uuid4()), song_id=song_id, user_id=user_id))
    await db.commit()


async def get_popular_songs(
    db: AsyncSession, window: str, limit: int = 10, user_id: str | None = None
) -> list[dict]:
    cutoff = _window_cutoff(window)
    q = (
        select(Song, func.count(SongPlay.id).label("count"))
        .join(SongPlay, Song.uuid == SongPlay.song_id)
        .where(_owner_filter(user_id))
        .group_by(Song.uuid)
        .order_by(func.count(SongPlay.id).desc())
        .limit(limit)
    )
    if cutoff:
        q = q.where(SongPlay.played_at >= cutoff)
    result = await db.execute(q)
    return [
        {
            "uuid": s.uuid,
            "properties": s.properties,
            "count": c,
            "source": s.source,
            "artwork_cached": s.artwork_thumb is not None,
            "artwork_updated_at": s.artwork_updated_at,
        }
        for s, c in result.all()
    ]


async def get_popular_downloads(
    db: AsyncSession, window: str, limit: int = 10, user_id: str | None = None
) -> list[dict]:
    cutoff = _window_cutoff(window)
    q = (
        select(Song, func.count(SongDownload.id).label("count"))
        .join(SongDownload, Song.uuid == SongDownload.song_id)
        .where(_owner_filter(user_id))
        .group_by(Song.uuid)
        .order_by(func.count(SongDownload.id).desc())
        .limit(limit)
    )
    if cutoff:
        q = q.where(SongDownload.downloaded_at >= cutoff)
    result = await db.execute(q)
    return [
        {
            "uuid": s.uuid,
            "properties": s.properties,
            "count": c,
            "source": s.source,
            "artwork_cached": s.artwork_thumb is not None,
            "artwork_updated_at": s.artwork_updated_at,
        }
        for s, c in result.all()
    ]


async def get_recently_added(
    db: AsyncSession, limit: int = 50, user_id: str | None = None, window: str = "all"
) -> list[Song]:
    cutoff = _window_cutoff(window)
    q = (
        select(Song)
        .where(Song.properties.isnot(None), _owner_filter(user_id))
        .order_by(Song.created_at.desc())
        .limit(limit)
    )
    if cutoff:
        q = q.where(Song.created_at >= cutoff)
    result = await db.execute(q)
    return list(result.scalars().all())


async def get_most_libraryed(
    db: AsyncSession, window: str, limit: int = 10, user_id: str | None = None
) -> list[dict]:
    cutoff = _window_cutoff(window)
    q = (
        select(Song, func.count(UserSong.song_id).label("count"))
        .join(UserSong, Song.uuid == UserSong.song_id)
        .where(_owner_filter(user_id))
        .group_by(Song.uuid)
        .order_by(func.count(UserSong.song_id).desc())
        .limit(limit)
    )
    if cutoff:
        q = q.where(UserSong.added_at >= cutoff)
    result = await db.execute(q)
    return [
        {
            "uuid": s.uuid,
            "properties": s.properties,
            "count": c,
            "source": s.source,
            "artwork_cached": s.artwork_thumb is not None,
            "artwork_updated_at": s.artwork_updated_at,
        }
        for s, c in result.all()
    ]


async def get_user_most_played(
    db: AsyncSession, user_id: str, window: str = "all", limit: int = 10
) -> list[dict]:
    cutoff = _window_cutoff(window)
    q = (
        select(Song, func.count(SongPlay.id).label("count"))
        .join(SongPlay, Song.uuid == SongPlay.song_id)
        .where(SongPlay.user_id == user_id)
        .group_by(Song.uuid)
        .order_by(func.count(SongPlay.id).desc())
        .limit(limit)
    )
    if cutoff:
        q = q.where(SongPlay.played_at >= cutoff)
    result = await db.execute(q)
    return [
        {
            "uuid": s.uuid,
            "properties": s.properties,
            "count": c,
            "source": s.source,
            "artwork_cached": s.artwork_thumb is not None,
            "artwork_updated_at": s.artwork_updated_at,
        }
        for s, c in result.all()
    ]


async def get_user_recently_played(
    db: AsyncSession, user_id: str, limit: int = 50, window: str = "all"
) -> list[dict]:
    cutoff = _window_cutoff(window)
    q = (
        select(Song, UserSong.last_played_at)
        .join(UserSong, Song.uuid == UserSong.song_id)
        .where(UserSong.user_id == user_id, UserSong.last_played_at.isnot(None))
        .order_by(UserSong.last_played_at.desc())
        .limit(limit)
    )
    if cutoff:
        q = q.where(UserSong.last_played_at >= cutoff)
    result = await db.execute(q)
    return [
        {
            "uuid": s.uuid,
            "properties": s.properties,
            "last_played_at": lp.isoformat(),
            "artwork_cached": s.artwork_thumb is not None,
            "artwork_updated_at": s.artwork_updated_at,
        }
        for s, lp in result.all()
    ]


async def update_position(
    db: AsyncSession, user_id: str, song_id: str, position: float
) -> Optional[UserSong]:
    entry = await get_library_entry(db, user_id, song_id)
    if not entry:
        return None
    entry.last_position = position
    entry.last_played_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(entry)
    return entry


async def get_community_recent(db: AsyncSession, limit: int = 10) -> list[Song]:
    result = await db.execute(
        select(Song)
        .where(Song.source == "community", Song.properties.isnot(None))
        .order_by(Song.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def get_community_popular(
    db: AsyncSession, window: str, limit: int = 10
) -> list[dict]:
    cutoff = _window_cutoff(window)
    q = (
        select(Song, func.count(SongPlay.id).label("count"))
        .join(SongPlay, Song.uuid == SongPlay.song_id)
        .where(Song.source == "community")
        .group_by(Song.uuid)
        .order_by(func.count(SongPlay.id).desc())
        .limit(limit)
    )
    if cutoff:
        q = q.where(SongPlay.played_at >= cutoff)
    result = await db.execute(q)
    return [
        {
            "uuid": s.uuid,
            "properties": s.properties,
            "count": c,
            "source": s.source,
            "artwork_cached": s.artwork_thumb is not None,
            "artwork_updated_at": s.artwork_updated_at,
        }
        for s, c in result.all()
    ]


async def get_user_recently_saved(
    db: AsyncSession, user_id: str, window: str = "all", limit: int = 10
) -> list[dict]:
    cutoff = _window_cutoff(window)
    q = (
        select(Song, UserSong.added_at)
        .join(UserSong, Song.uuid == UserSong.song_id)
        .where(UserSong.user_id == user_id)
        .order_by(UserSong.added_at.desc())
        .limit(limit)
    )
    if cutoff:
        q = q.where(UserSong.added_at >= cutoff)
    result = await db.execute(q)
    return [
        {
            "uuid": s.uuid,
            "properties": s.properties,
            "added_at": at.isoformat(),
            "artwork_cached": s.artwork_thumb is not None,
            "artwork_updated_at": s.artwork_updated_at,
        }
        for s, at in result.all()
    ]


async def get_user_most_downloaded(
    db: AsyncSession, user_id: str, window: str = "all", limit: int = 10
) -> list[dict]:
    cutoff = _window_cutoff(window)
    q = (
        select(Song, func.count(SongDownload.id).label("count"))
        .join(SongDownload, Song.uuid == SongDownload.song_id)
        .where(SongDownload.user_id == user_id)
        .group_by(Song.uuid)
        .order_by(func.count(SongDownload.id).desc())
        .limit(limit)
    )
    if cutoff:
        q = q.where(SongDownload.downloaded_at >= cutoff)
    result = await db.execute(q)
    return [
        {
            "uuid": s.uuid,
            "properties": s.properties,
            "count": c,
            "source": s.source,
            "artwork_cached": s.artwork_thumb is not None,
            "artwork_updated_at": s.artwork_updated_at,
        }
        for s, c in result.all()
    ]


# --- edit jobs ---


async def create_edit_job(
    db: AsyncSession, source_song_id: str, user_id: str, params: dict
) -> EditJob:
    job = EditJob(
        id=str(_uuid.uuid4()),
        source_song_id=source_song_id,
        user_id=user_id,
        params=params,
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)
    return job


async def get_edit_job(db: AsyncSession, job_id: str) -> Optional[EditJob]:
    result = await db.execute(select(EditJob).where(EditJob.id == job_id))
    return result.scalar_one_or_none()


async def update_edit_job(
    db: AsyncSession,
    job_id: str,
    status: EditJobStatus,
    result_song_id: str | None = None,
    error: str | None = None,
    artwork_failed: bool | None = None,
) -> None:
    job = await get_edit_job(db, job_id)
    if not job:
        return
    job.status = status
    job.updated_at = datetime.now(timezone.utc)
    if result_song_id is not None:
        job.result_song_id = result_song_id
    if error is not None:
        job.error = error
    if artwork_failed is not None:
        job.artwork_failed = artwork_failed
    await db.commit()


# --- import jobs ---


async def create_import_job(db: AsyncSession, user_id: str, filename: str) -> ImportJob:
    job = ImportJob(id=str(_uuid.uuid4()), user_id=user_id, filename=filename)
    db.add(job)
    await db.commit()
    await db.refresh(job)
    return job


async def get_import_job(db: AsyncSession, job_id: str) -> Optional[ImportJob]:
    result = await db.execute(select(ImportJob).where(ImportJob.id == job_id))
    return result.scalar_one_or_none()


async def list_import_jobs(
    db: AsyncSession, user_id: str, limit: int = 20, offset: int = 0
) -> list[ImportJob]:
    result = await db.execute(
        select(ImportJob)
        .where(ImportJob.user_id == user_id)
        .order_by(ImportJob.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    return list(result.scalars().all())


async def find_song_by_track_artist(
    db: AsyncSession, track_name: str, artist_name: str
) -> Optional[Song]:
    result = await db.execute(
        select(Song).where(
            Song.properties["trackName"].astext == track_name,
            Song.properties["artistName"].astext == artist_name,
        )
    )
    return result.scalars().first()


async def find_visible_song_by_track_artist(
    db: AsyncSession, track_name: str, artist_name: str, user_id: str
) -> Optional[Song]:
    """Like find_song_by_track_artist, but only songs ``user_id`` can see:
    shared ones and their own. Another user's private song doesn't count."""
    result = await db.execute(
        select(Song)
        .where(
            Song.properties["trackName"].astext == track_name,
            Song.properties["artistName"].astext == artist_name,
            or_(Song.owner_id.is_(None), Song.owner_id == user_id),
        )
        .order_by(Song.owner_id.is_(None).desc())
    )
    return result.scalars().first()


async def update_import_job(
    db: AsyncSession,
    job_id: str,
    status: EditJobStatus,
    song_id: str | None = None,
    error: str | None = None,
    duplicate_of: str | None = None,
) -> None:
    job = await get_import_job(db, job_id)
    if not job:
        return
    job.status = status
    job.updated_at = datetime.now(timezone.utc)
    if song_id is not None:
        job.song_id = song_id
    if error is not None:
        job.error = error
    if duplicate_of is not None:
        job.duplicate_of = duplicate_of
    await db.commit()


# --- edit drafts ---


async def get_edit_draft(
    db: AsyncSession, user_id: str, song_id: str
) -> Optional[SongEditDraft]:
    result = await db.execute(
        select(SongEditDraft).where(
            SongEditDraft.user_id == user_id, SongEditDraft.song_id == song_id
        )
    )
    return result.scalar_one_or_none()


async def upsert_edit_draft(
    db: AsyncSession, user_id: str, song_id: str, params: dict
) -> SongEditDraft:
    draft = await get_edit_draft(db, user_id, song_id)
    if draft is None:
        draft = SongEditDraft(user_id=user_id, song_id=song_id, params=params)
        db.add(draft)
    else:
        draft.params = params
        draft.updated_at = datetime.now(timezone.utc)
    await db.commit()
    return draft


async def delete_edit_draft(db: AsyncSession, user_id: str, song_id: str) -> bool:
    result = await db.execute(
        delete(SongEditDraft).where(
            SongEditDraft.user_id == user_id, SongEditDraft.song_id == song_id
        )
    )
    await db.commit()
    return result.rowcount > 0


async def list_user_drafts(db: AsyncSession, user_id: str) -> list[dict]:
    result = await db.execute(
        select(SongEditDraft, Song)
        .join(Song, SongEditDraft.song_id == Song.uuid)
        .join(
            UserSong,
            (UserSong.song_id == SongEditDraft.song_id) & (UserSong.user_id == user_id),
        )
        .where(SongEditDraft.user_id == user_id)
        .order_by(SongEditDraft.updated_at.desc())
    )
    return [
        {
            "song_id": draft.song_id,
            "properties": song.properties,
            "artwork_cached": song.artwork_thumb is not None,
            "artwork_updated_at": song.artwork_updated_at,
            "updated_at": draft.updated_at.isoformat(),
        }
        for draft, song in result.all()
    ]


# --- share tokens ---


SONG_SHARE_DAYS = 7
COLLECTION_SHARE_DAYS = 1


async def create_share_token(
    db: AsyncSession,
    song_id: str | None,
    user_id: str,
    ttl_days: int = SONG_SHARE_DAYS,
    album_id: str | None = None,
    playlist_id: str | None = None,
) -> SongShareToken:
    """A link to exactly one of a song, an album or a playlist.

    Making one also drops links that expired over a day ago (until then they
    answer 410, after it 404), so the table doesn't grow for ever.
    """
    await db.execute(
        delete(SongShareToken).where(
            SongShareToken.expires_at < datetime.now(timezone.utc) - timedelta(days=1)
        )
    )
    token = str(_uuid.uuid4())
    expires_at = datetime.now(timezone.utc) + timedelta(days=ttl_days)
    entry = SongShareToken(
        token=token,
        song_id=song_id,
        album_id=album_id,
        playlist_id=playlist_id,
        created_by=user_id,
        expires_at=expires_at,
    )
    db.add(entry)
    await db.commit()
    await db.refresh(entry)
    return entry


async def get_share_token(db: AsyncSession, token: str) -> Optional[SongShareToken]:
    result = await db.execute(
        select(SongShareToken).where(SongShareToken.token == token)
    )
    return result.scalar_one_or_none()


# --- player state ---


async def get_player_state(db: AsyncSession, user_id: str) -> Optional[UserPlayerState]:
    result = await db.execute(
        select(UserPlayerState).where(UserPlayerState.user_id == user_id)
    )
    return result.scalar_one_or_none()


async def upsert_player_state(
    db: AsyncSession,
    user_id: str,
    shuffle: bool,
    repeat: RepeatMode,
    queue: list[str],
    queue_index: int,
    shuffle_order: list[int] | None = None,
    play_context: str | None = None,
    shuffle_seed: int | None = None,
    shuffle_position: int = 0,
    manual_next: list[str] | None = None,
    current_song_uuid: str | None = None,
    queue_sources: dict | None = None,
) -> UserPlayerState:
    state = await get_player_state(db, user_id)
    if state is None:
        state = UserPlayerState(user_id=user_id)
        db.add(state)
    state.shuffle = shuffle
    state.repeat = repeat
    state.queue = queue
    state.queue_index = queue_index
    state.shuffle_order = shuffle_order
    state.play_context = play_context
    state.shuffle_seed = shuffle_seed
    state.shuffle_position = shuffle_position
    state.manual_next = manual_next or []
    state.current_song_uuid = current_song_uuid
    state.queue_sources = queue_sources or {}
    state.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(state)
    return state


async def queue_insert(
    db: AsyncSession,
    user_id: str,
    song_id: str,
    position: int | None = None,
    source: dict | None = None,
) -> UserPlayerState:
    state = await get_player_state(db, user_id)
    if state is None:
        state = UserPlayerState(user_id=user_id)
        db.add(state)

    queue = list(state.queue)
    if song_id in queue:
        return state

    pos = position if position is not None else len(queue)
    pos = max(0, min(pos, len(queue)))
    queue.insert(pos, song_id)
    state.queue = queue

    if state.shuffle and state.shuffle_order is not None:
        order = [i + 1 if i >= pos else i for i in state.shuffle_order]
        order.append(pos)
        state.shuffle_order = order

    if pos <= state.queue_index:
        state.queue_index += 1

    if source:
        sources = dict(state.queue_sources or {})
        sources[song_id] = source
        state.queue_sources = sources

    state.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(state)
    return state


QUEUE_MAX = 2000


class QueueFull(Exception):
    pass


def _remove_from_queue(state: UserPlayerState, indices: set[int]) -> None:
    """Take queue[i] out for each i, keeping the current song, shuffle order and
    manual list right. One pass, however many are moved."""
    if not indices:
        return
    removed_ids = [state.queue[i] for i in indices]
    state.queue = [s for i, s in enumerate(state.queue) if i not in indices]
    if state.shuffle and state.shuffle_order is not None:
        gone = sorted(indices)
        position = state.shuffle_position or 0
        before = sum(i in indices for i in state.shuffle_order[:position])
        state.shuffle_order = [
            i - bisect_left(gone, i) for i in state.shuffle_order if i not in indices
        ]
        if before:
            state.shuffle_position = max(0, position - before)
    state.queue_index -= sum(i < state.queue_index for i in indices)
    manual = list(state.manual_next or [])
    drop = Counter(removed_ids)
    kept = []
    for song_id in manual:
        if drop[song_id] > 0:
            drop[song_id] -= 1
        else:
            kept.append(song_id)
    if len(kept) != len(manual):
        state.manual_next = kept


async def queue_bulk_insert(
    db: AsyncSession,
    user_id: str,
    song_ids: list[str],
    position: str,
    source: dict | None = None,
    sources: dict[str, dict] | None = None,
) -> UserPlayerState:
    """Queue many songs at once, "next" or "last", in one locked transaction.

    "next" puts them, in order, straight after the current song (ahead of any
    earlier "play next" songs) and right after the current shuffle position;
    "last" appends them to the queue and the end of the shuffle order. A song
    already queued moves; the song playing now is never moved. Matches the web
    player.
    """
    state = (
        await db.execute(
            select(UserPlayerState)
            .where(UserPlayerState.user_id == user_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if state is None:
        state = UserPlayerState(
            user_id=user_id, queue=[], queue_index=0, manual_next=[], queue_sources={}
        )
        db.add(state)

    queue = list(state.queue or [])
    current = (
        queue[state.queue_index] if 0 <= (state.queue_index or 0) < len(queue) else None
    )
    ids = [i for i in dict.fromkeys(song_ids) if i != current]
    first_at: dict[str, int] = {}
    for i, song_id in enumerate(queue):
        first_at.setdefault(song_id, i)
    _remove_from_queue(state, {first_at[i] for i in ids if i in first_at})
    queue = list(state.queue or [])
    if len(queue) + len(ids) > QUEUE_MAX:
        await db.rollback()
        raise QueueFull()

    shuffled = state.shuffle and state.shuffle_order is not None
    order = list(state.shuffle_order or [])
    if position == "last":
        for song_id in ids:
            queue.append(song_id)
            if shuffled:
                order.append(len(queue) - 1)
    else:
        manual = list(state.manual_next or [])
        insert_at = min(max(state.queue_index, -1) + 1, len(queue))
        for k, song_id in enumerate(ids):
            at = insert_at + k
            queue.insert(at, song_id)
            if shuffled:
                order = [i + 1 if i >= at else i for i in order]
                order.insert((state.shuffle_position or 0) + 1 + k, at)
        state.manual_next = ids + manual
    state.queue = queue
    if shuffled:
        state.shuffle_order = order
    if source or sources:
        merged = dict(state.queue_sources or {})
        for song_id in ids:
            chosen = (sources or {}).get(song_id) or source
            if chosen:
                merged[song_id] = chosen
        state.queue_sources = merged
    state.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(state)
    return state


async def queue_remove(
    db: AsyncSession,
    user_id: str,
    song_id: str,
) -> UserPlayerState:
    state = await get_player_state(db, user_id)
    if state is None:
        return UserPlayerState(user_id=user_id)

    queue = list(state.queue)
    if song_id not in queue:
        return state

    index = queue.index(song_id)
    queue.pop(index)
    state.queue = queue

    if state.shuffle and state.shuffle_order is not None:
        removed_pos = None
        for i, v in enumerate(state.shuffle_order):
            if v == index:
                removed_pos = i
                break
        order = [i for i in state.shuffle_order if i != index]
        order = [i - 1 if i > index else i for i in order]
        state.shuffle_order = order
        if removed_pos is not None and removed_pos < (state.shuffle_position or 0):
            state.shuffle_position = max(0, (state.shuffle_position or 0) - 1)

    if index < state.queue_index:
        state.queue_index -= 1
    elif index == state.queue_index:
        state.queue_index = min(state.queue_index, max(0, len(queue) - 1))

    manual = list(state.manual_next or [])
    if song_id in manual:
        manual.remove(song_id)
        state.manual_next = manual

    sources = dict(state.queue_sources or {})
    sources.pop(song_id, None)
    state.queue_sources = sources

    state.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(state)
    return state


async def queue_reorder(
    db: AsyncSession,
    user_id: str,
    from_position: int,
    to_position: int,
) -> UserPlayerState:
    state = await get_player_state(db, user_id)
    if state is None:
        return UserPlayerState(user_id=user_id)

    if from_position == to_position or from_position == to_position - 1:
        return state

    if state.shuffle and state.shuffle_order is not None:
        order = list(state.shuffle_order)
        if from_position < 0 or from_position >= len(order):
            return state
        moved = order.pop(from_position)
        insert_at = to_position - 1 if to_position > from_position else to_position
        insert_at = max(0, min(insert_at, len(order)))
        order.insert(insert_at, moved)
        state.shuffle_order = order

        current_uuid = state.current_song_uuid
        if current_uuid and current_uuid in state.queue:
            qi = state.queue.index(current_uuid)
            new_pos = order.index(qi) if qi in order else (state.shuffle_position or 0)
            state.shuffle_position = new_pos
    else:
        queue = list(state.queue)
        if from_position < 0 or from_position >= len(queue):
            return state
        item = queue.pop(from_position)
        insert_at = to_position - 1 if to_position > from_position else to_position
        insert_at = max(0, min(insert_at, len(queue)))
        queue.insert(insert_at, item)
        state.queue = queue

        current_idx = state.queue_index
        if from_position == current_idx:
            state.queue_index = insert_at
        elif from_position < current_idx <= insert_at:
            state.queue_index -= 1
        elif insert_at <= current_idx < from_position:
            state.queue_index += 1

    state.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(state)
    return state


# --- Playlists ---


async def create_playlist(
    db: AsyncSession, user_id: str, name: str, icon: Optional[str] = None
) -> Playlist:
    pl = Playlist(id=str(_uuid.uuid4()), user_id=user_id, name=name, icon=icon)
    db.add(pl)
    await db.commit()
    await db.refresh(pl)
    return pl


async def get_playlist(db: AsyncSession, playlist_id: str) -> Optional[Playlist]:
    result = await db.execute(select(Playlist).where(Playlist.id == playlist_id))
    return result.scalar_one_or_none()


async def list_playlists(db: AsyncSession, user_id: str) -> list[Playlist]:
    result = await db.execute(
        select(Playlist)
        .where(Playlist.user_id == user_id)
        .order_by(Playlist.created_at.asc())
    )
    return list(result.scalars().all())


async def rename_playlist(
    db: AsyncSession, playlist_id: str, name: str, icon: Optional[str] = None
) -> Optional[Playlist]:
    pl = await get_playlist(db, playlist_id)
    if not pl:
        return None
    pl.name = name
    if icon is not None:
        pl.icon = icon
    await db.commit()
    await db.refresh(pl)
    return pl


async def delete_playlist(db: AsyncSession, playlist_id: str) -> bool:
    pl = await get_playlist(db, playlist_id)
    if not pl:
        return False
    await db.delete(pl)
    await db.commit()
    return True


async def get_playlist_songs(db: AsyncSession, playlist_id: str) -> list[Song]:
    result = await db.execute(
        select(Song)
        .join(PlaylistSong, Song.uuid == PlaylistSong.song_uuid)
        .where(PlaylistSong.playlist_id == playlist_id)
        .order_by(PlaylistSong.position.asc())
    )
    return list(result.scalars().all())


async def playlist_has_song(db: AsyncSession, playlist_id: str, song_uuid: str) -> bool:
    result = await db.execute(
        select(
            select(PlaylistSong.song_uuid)
            .where(
                PlaylistSong.playlist_id == playlist_id,
                PlaylistSong.song_uuid == song_uuid,
            )
            .exists()
        )
    )
    return bool(result.scalar())


async def bulk_add_songs_to_playlist(
    db: AsyncSession, playlist_id: str, song_uuids: list[str]
) -> None:
    result = await db.execute(
        select(func.max(PlaylistSong.position)).where(
            PlaylistSong.playlist_id == playlist_id
        )
    )
    max_pos = result.scalar_one_or_none()
    max_pos = -1 if max_pos is None else max_pos  # 0 is a real position
    existing_result = await db.execute(
        select(PlaylistSong.song_uuid).where(PlaylistSong.playlist_id == playlist_id)
    )
    existing = {row[0] for row in existing_result.all()}
    position = max_pos + 1
    for song_uuid in song_uuids:
        if song_uuid not in existing:
            db.add(
                PlaylistSong(
                    playlist_id=playlist_id, song_uuid=song_uuid, position=position
                )
            )
            existing.add(song_uuid)
            position += 1
    await db.commit()


async def add_song_to_playlist(
    db: AsyncSession, playlist_id: str, song_uuid: str
) -> bool:
    result = await db.execute(
        select(func.max(PlaylistSong.position)).where(
            PlaylistSong.playlist_id == playlist_id
        )
    )
    max_pos = result.scalar_one_or_none()
    max_pos = -1 if max_pos is None else max_pos  # 0 is a real position
    ps = PlaylistSong(
        playlist_id=playlist_id, song_uuid=song_uuid, position=max_pos + 1
    )
    db.add(ps)
    try:
        await db.commit()
        return True
    except Exception:
        await db.rollback()
        return False


async def remove_song_from_playlist(
    db: AsyncSession, playlist_id: str, song_uuid: str
) -> bool:
    result = await db.execute(
        select(PlaylistSong).where(
            PlaylistSong.playlist_id == playlist_id,
            PlaylistSong.song_uuid == song_uuid,
        )
    )
    ps = result.scalar_one_or_none()
    if not ps:
        return False
    await db.delete(ps)
    await db.commit()
    return True


async def bulk_remove_songs_from_playlist(
    db: AsyncSession, playlist_id: str, song_uuids: list[str]
) -> None:
    await db.execute(
        delete(PlaylistSong).where(
            PlaylistSong.playlist_id == playlist_id,
            PlaylistSong.song_uuid.in_(song_uuids),
        )
    )
    await db.commit()


async def reorder_playlist(
    db: AsyncSession, playlist_id: str, song_uuids: list[str]
) -> bool:
    """Replace the playlist order with the given ordered list of song UUIDs."""
    result = await db.execute(
        select(PlaylistSong).where(PlaylistSong.playlist_id == playlist_id)
    )
    existing = {ps.song_uuid: ps for ps in result.scalars().all()}
    for i, uuid in enumerate(song_uuids):
        if uuid in existing:
            existing[uuid].position = i
    await db.commit()
    return True


async def get_offline_song_ids(db: AsyncSession, user_id: str) -> list[str]:
    result = await db.execute(
        select(UserOfflineSong.song_id).where(UserOfflineSong.user_id == user_id)
    )
    return list(result.scalars().all())


async def add_offline_song(db: AsyncSession, user_id: str, song_id: str) -> None:
    existing = await db.execute(
        select(UserOfflineSong).where(
            UserOfflineSong.user_id == user_id,
            UserOfflineSong.song_id == song_id,
        )
    )
    if existing.scalar_one_or_none():
        return
    db.add(UserOfflineSong(user_id=user_id, song_id=song_id))
    await db.commit()


async def remove_offline_song(db: AsyncSession, user_id: str, song_id: str) -> None:
    await db.execute(
        delete(UserOfflineSong).where(
            UserOfflineSong.user_id == user_id,
            UserOfflineSong.song_id == song_id,
        )
    )
    await db.commit()


async def sync_offline_songs(
    db: AsyncSession, user_id: str, local_ids: list[str]
) -> list[str]:
    """Upsert all local_ids for this user; return ids that are on server but not in local_ids.
    Skips ids whose songs no longer exist (e.g., after a DB wipe) to avoid FK violations.
    """
    server_ids = set(await get_offline_song_ids(db, user_id))
    local_set = set(local_ids)
    new_ids = local_set - server_ids
    if new_ids:
        existing = (
            (await db.execute(select(Song.uuid).where(Song.uuid.in_(new_ids))))
            .scalars()
            .all()
        )
        for song_id in existing:
            db.add(UserOfflineSong(user_id=user_id, song_id=song_id))
    await db.commit()
    return list(server_ids - local_set)


async def clear_offline_songs(db: AsyncSession, user_id: str) -> None:
    await db.execute(delete(UserOfflineSong).where(UserOfflineSong.user_id == user_id))
    await db.commit()


# ── User settings ────────────────────────────────────────────────


async def get_user_settings(db: AsyncSession, user_id: str) -> UserSettings:
    result = await db.execute(
        select(UserSettings).where(UserSettings.user_id == user_id)
    )
    row = result.scalar_one_or_none()
    if row is not None:
        return row
    row = UserSettings(user_id=user_id)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def update_user_settings(
    db: AsyncSession, user_id: str, audio_format: AudioFormat
) -> UserSettings:
    settings = await get_user_settings(db, user_id)
    settings.audio_format = audio_format
    await db.commit()
    await db.refresh(settings)
    return settings
