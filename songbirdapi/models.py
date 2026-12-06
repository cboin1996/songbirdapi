import enum
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Boolean,
    DateTime,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    cast,
    text,
    Date,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class EditJobStatus(str, enum.Enum):
    pending = "pending"
    processing = "processing"
    done = "done"
    failed = "failed"
    duplicate = "duplicate"


class Base(DeclarativeBase):
    pass


class Role(str, enum.Enum):
    admin = "admin"
    user = "user"


class RepeatMode(str, enum.Enum):
    off = "off"
    one = "one"
    all = "all"


class AudioFormat(str, enum.Enum):
    mp3 = "mp3"
    m4a = "m4a"


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    username: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    email: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    hashed_password: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[Role] = mapped_column(
        SAEnum(Role), nullable=False, server_default=Role.user.value
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Album(Base):
    """An album, shared by every user. Visible to a user through its songs.

    A provider album (iTunes today) is keyed by (provider, provider_id); one with
    no provider is keyed by its lower-cased name and album artist. artist is ''
    when unknown, never NULL, so the name/artist key never treats NULLs as distinct.
    """

    __tablename__ = "albums"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    artist: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    # albums.match_key(name, artist): what spellings of one album share.
    match_key: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    track_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index(
            "uq_albums_provider",
            "provider",
            "provider_id",
            unique=True,
            postgresql_where=text("provider IS NOT NULL"),
        ),
        Index("ix_albums_match_key", "match_key"),
    )


Index(
    "uq_albums_name_artist",
    func.lower(Album.name),
    func.lower(Album.artist),
    unique=True,
    postgresql_where=Album.provider.is_(None),
)


class Song(Base):
    __tablename__ = "songs"

    uuid: Mapped[str] = mapped_column(Text, primary_key=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    file_path: Mapped[str] = mapped_column(Text, nullable=False)
    properties: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    artwork_thumb: Mapped[str | None] = mapped_column(Text, nullable=True)
    artwork_full: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Epoch milliseconds of the last art write; null means the original art.
    artwork_updated_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # When the song was first tagged through PUT /properties. After that, a song with
    # no owner can be retagged only by an admin. Null: not tagged by a user yet.
    tagged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    parent_song_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("songs.uuid", ondelete="SET NULL"), nullable=True
    )
    root_song_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("songs.uuid", ondelete="SET NULL"), nullable=True
    )
    owner_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    album_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("albums.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("idx_songs_url", "url"),
        Index("idx_songs_album_id", "album_id"),
        Index("idx_songs_props", "properties", postgresql_using="gin"),
    )


class UserSong(Base):
    __tablename__ = "user_songs"

    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    song_id: Mapped[str] = mapped_column(
        Text, ForeignKey("songs.uuid", ondelete="CASCADE"), primary_key=True
    )
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_position: Mapped[float] = mapped_column(
        Float, nullable=False, server_default="0"
    )
    last_played_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class SongPlay(Base):
    __tablename__ = "song_plays"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    song_id: Mapped[str] = mapped_column(
        Text, ForeignKey("songs.uuid", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    played_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("idx_song_plays_song_id", "song_id"),
        Index("idx_song_plays_played_at", "played_at"),
    )


class UserPlayerState(Base):
    __tablename__ = "user_player_state"

    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    shuffle: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    repeat: Mapped[RepeatMode] = mapped_column(
        SAEnum(RepeatMode), nullable=False, server_default=RepeatMode.off.value
    )
    queue: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")
    queue_index: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="-1"
    )
    shuffle_order: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    play_context: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    shuffle_seed: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    shuffle_position: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    manual_next: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )
    current_song_uuid: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    queue_sources: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default="{}"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SongDownload(Base):
    __tablename__ = "song_downloads"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    song_id: Mapped[str] = mapped_column(
        Text, ForeignKey("songs.uuid", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    downloaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("idx_song_downloads_song_id", "song_id"),
        Index("idx_song_downloads_downloaded_at", "downloaded_at"),
    )


class AlbumMerge(Base):
    """One album merged into another: what moved where, and who did it.

    No foreign key on the albums: the merged one is gone, and the survivor may be
    merged on later (old ids are followed through the records).
    """

    __tablename__ = "album_merges"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    merged_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    merged_name: Mapped[str] = mapped_column(Text, nullable=False)
    merged_artist: Mapped[str] = mapped_column(Text, nullable=False)
    merged_provider: Mapped[str | None] = mapped_column(Text, nullable=True)
    merged_provider_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Songs still spelled like the merged album follow it to the survivor.
    merged_match_key: Mapped[str] = mapped_column(Text, nullable=False)
    survivor_id: Mapped[str] = mapped_column(Text, nullable=False)
    # None for the one-off script, and when that admin is deleted.
    merged_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    merged_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("ix_album_merges_provider", "merged_provider", "merged_provider_id"),
        Index("ix_album_merges_match_key", "merged_match_key"),
    )


class SongShareToken(Base):
    """A share link to exactly one of: a song, an album or a playlist."""

    __tablename__ = "song_share_tokens"

    token: Mapped[str] = mapped_column(Text, primary_key=True)
    song_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("songs.uuid", ondelete="CASCADE"), nullable=True
    )
    album_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("albums.id", ondelete="CASCADE"), nullable=True
    )
    playlist_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("playlists.id", ondelete="CASCADE"), nullable=True
    )
    created_by: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("idx_song_share_tokens_expires_at", "expires_at"),
        CheckConstraint(
            "num_nonnulls(song_id, album_id, playlist_id) = 1",
            name="ck_share_one_target",
        ),
    )


class EditJob(Base):
    __tablename__ = "edit_jobs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    source_song_id: Mapped[str] = mapped_column(
        Text, ForeignKey("songs.uuid", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[EditJobStatus] = mapped_column(
        SAEnum(EditJobStatus),
        nullable=False,
        server_default=EditJobStatus.pending.value,
    )
    result_song_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The save completed but its new art couldn't be fetched or decoded: the
    # song kept its previous art.
    artwork_failed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    params: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ImportJob(Base):
    __tablename__ = "import_jobs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[EditJobStatus] = mapped_column(
        SAEnum(EditJobStatus),
        nullable=False,
        server_default=EditJobStatus.pending.value,
    )
    song_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    duplicate_of: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SongEditDraft(Base):
    __tablename__ = "song_edit_drafts"

    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    song_id: Mapped[str] = mapped_column(
        Text, ForeignKey("songs.uuid", ondelete="CASCADE"), primary_key=True
    )
    params: Mapped[dict] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Playlist(Base):
    __tablename__ = "playlists"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    icon: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PlaylistSong(Base):
    __tablename__ = "playlist_songs"
    playlist_id: Mapped[str] = mapped_column(
        Text, ForeignKey("playlists.id", ondelete="CASCADE"), primary_key=True
    )
    song_uuid: Mapped[str] = mapped_column(
        Text, ForeignKey("songs.uuid", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)


class UserOfflineSong(Base):
    __tablename__ = "user_offline_songs"

    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    song_id: Mapped[str] = mapped_column(
        Text, ForeignKey("songs.uuid", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class UserSettings(Base):
    __tablename__ = "user_settings"

    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    audio_format: Mapped[AudioFormat] = mapped_column(
        SAEnum(AudioFormat), nullable=False, server_default=AudioFormat.mp3.value
    )


class AuthSession(Base):
    """One login (a refresh-token family). See songbirdapi/sessions.py.

    Timestamps are written by the app clock (security.utcnow), never by
    server defaults, so the refresh rules and tests share one clock.
    """

    __tablename__ = "auth_sessions"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    jti: Mapped[str] = mapped_column(Text, nullable=False)
    prev_jti: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    rotated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    revoked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoke_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    user_agent: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class ErrorLog(Base):
    __tablename__ = "error_logs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    level: Mapped[str] = mapped_column(Text, nullable=False)
    path: Mapped[str | None] = mapped_column(Text, nullable=True)
    method: Mapped[str | None] = mapped_column(Text, nullable=True)
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (Index("idx_error_logs_timestamp", "timestamp"),)


LIDARR_STATUSES = ("searching", "downloading", "importing", "imported", "failed")


class LidarrRequest(Base):
    """An album asked of Lidarr, from a Songbird user or from Lidarr itself.

    One row per album (MusicBrainz release group). ``detail`` holds the latest
    plain-language snapshot (release, progress, peers, problem...).
    """

    __tablename__ = "lidarr_requests"
    __table_args__ = (
        CheckConstraint(
            "status IN ('searching','downloading','importing','imported','failed')",
            name="ck_lidarr_requests_status",
        ),
        Index("ix_lidarr_requests_status", "status"),
        Index("ix_lidarr_requests_user_created", "user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    # Null when Lidarr imported the album without a Songbird request.
    user_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    foreign_album_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    lidarr_album_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    artist: Mapped[str] = mapped_column(Text, nullable=False)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cover_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    download_id: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    album_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("albums.id", ondelete="SET NULL"), nullable=True
    )
    tracks_total: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    tracks_imported: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    tracks_existing: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    tracks_private: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    last_search_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_check_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LidarrRequestEvent(Base):
    """One line of a request's timeline."""

    __tablename__ = "lidarr_request_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("lidarr_requests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    data: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
