"""Canonical API route constants.

Routers define sub-paths relative to their prefix; this module provides the
full paths that clients and tests use.  One source of truth — update here
when a path changes.
"""

V1 = "/v1"

# Auth
AUTH_LOGIN = f"{V1}/auth/login"
AUTH_LOGOUT = f"{V1}/auth/logout"
AUTH_ME = f"{V1}/auth/me"
AUTH_PASSWORD = f"{V1}/auth/password"
AUTH_REFRESH = f"{V1}/auth/refresh"
AUTH_REGISTER = f"{V1}/auth/register"

# Admin
ADMIN_STATS = f"{V1}/admin/stats"
ADMIN_ERRORS = f"{V1}/admin/errors"
ADMIN_EDIT_JOBS = f"{V1}/admin/edit-jobs"
ADMIN_USERS = f"{V1}/admin/users"
ADMIN_IMPORTS = f"{V1}/admin/imports"


def admin_album_merge_path(album_id: str) -> str:
    return f"{V1}/admin/albums/{album_id}/merge"


def admin_user_path(user_id: str) -> str:
    return f"{ADMIN_USERS}/{user_id}"


# Library
LIBRARY = f"{V1}/library"
LIBRARY_BULK = f"{LIBRARY}/bulk"
LIBRARY_OFFLINE = f"{LIBRARY}/offline"
LIBRARY_PUBLISH = f"{LIBRARY}/publish"


def library_song_path(song_id: str) -> str:
    return f"{LIBRARY}/{song_id}"


def library_position_path(song_id: str) -> str:
    return f"{LIBRARY}/{song_id}/position"


def library_offline_path(song_id: str) -> str:
    return f"{LIBRARY}/offline/{song_id}"


def library_restore_path(song_id: str) -> str:
    return f"{LIBRARY}/{song_id}/restore"


# Songs
SONGS = f"{V1}/songs/"
SONGS_LIBRARY = f"{V1}/songs/library"


def song_path(song_id: str) -> str:
    return f"{V1}/songs/{song_id}"


def song_play_path(song_id: str) -> str:
    return f"{V1}/songs/{song_id}/play"


def song_artwork_path(
    song_id: str, size: str | int = "", version: int | None = None
) -> str:
    base = f"{V1}/songs/{song_id}/artwork"
    path = f"{base}/{size}" if size else base
    return f"{path}/{version}" if size and version is not None else path


def songs_explore_path(window: str) -> str:
    return f"{V1}/songs/explore?window={window}"


# Download
DOWNLOAD = f"{V1}/download"


def download_path(song_id: str) -> str:
    return f"{DOWNLOAD}/{song_id}"


# Properties
PROPERTIES = f"{V1}/properties"
PROPERTIES_ITUNES = f"{V1}/properties/itunes"
PROPERTIES_SUGGESTIONS = f"{V1}/properties/suggestions"


def properties_path(song_id: str) -> str:
    return f"{PROPERTIES}/{song_id}"


# Player
PLAYER_STATE = f"{V1}/player/state"
PLAYER_QUEUE = f"{V1}/player/queue"
PLAYER_QUEUE_REORDER = f"{V1}/player/queue/reorder"
PLAYER_QUEUE_BULK = f"{V1}/player/queue/bulk"


def player_queue_song_path(song_id: str) -> str:
    return f"{PLAYER_QUEUE}/{song_id}"


# Playlists
PLAYLISTS = f"{V1}/playlists"


def playlist_path(playlist_id: str) -> str:
    return f"{PLAYLISTS}/{playlist_id}"


def playlist_songs_path(playlist_id: str) -> str:
    return f"{PLAYLISTS}/{playlist_id}/songs"


def playlist_song_path(playlist_id: str, song_id: str) -> str:
    return f"{PLAYLISTS}/{playlist_id}/songs/{song_id}"


def playlist_songs_bulk_path(playlist_id: str) -> str:
    return f"{PLAYLISTS}/{playlist_id}/songs/bulk"


# Import
IMPORT = f"{V1}/import"


def import_job_path(job_id: str) -> str:
    return f"{IMPORT}/{job_id}"


# Edit
def edit_song_path(song_id: str) -> str:
    return f"{V1}/edit/songs/{song_id}"


def edit_draft_path(song_id: str) -> str:
    return f"{V1}/edit/songs/{song_id}/draft"


EDIT_DRAFTS = f"{V1}/edit/drafts"
EDIT_STAGED_ARTWORK = f"{V1}/edit/staged-artwork"


def staged_artwork_path(staged_id: str) -> str:
    return f"{EDIT_STAGED_ARTWORK}/{staged_id}"


def edit_job_path(job_id: str) -> str:
    return f"{V1}/edit/jobs/{job_id}"


# Albums
ALBUMS = f"{V1}/albums"


def album_path(album_id: str) -> str:
    return f"{ALBUMS}/{album_id}"


def album_library_path(album_id: str) -> str:
    return f"{ALBUMS}/{album_id}/library"


def album_missing_path(album_id: str) -> str:
    return f"{ALBUMS}/{album_id}/missing"


# Share
def share_song_path(song_id: str) -> str:
    return f"{V1}/share/songs/{song_id}"


def share_info_path(token: str) -> str:
    return f"{V1}/share/{token}/info"


def share_download_path(token: str) -> str:
    return f"{V1}/share/{token}/download"


def share_album_path(album_id: str) -> str:
    return f"{V1}/share/albums/{album_id}"


def share_playlist_path(playlist_id: str) -> str:
    return f"{V1}/share/playlists/{playlist_id}"


def share_song_download_path(token: str, song_id: str) -> str:
    """One song through a collection link."""
    return f"{V1}/share/{token}/songs/{song_id}/download"


def share_song_artwork_path(token: str, song_id: str, size: str = "thumb") -> str:
    return f"{V1}/share/{token}/songs/{song_id}/artwork/{size}"


def share_zip_path(token: str) -> str:
    """The whole collection as one zip."""
    return f"{V1}/share/{token}/zip"


def share_zip_check_path(token: str) -> str:
    """Whether a zip would start now: 204, 413 too large, 429 busy."""
    return f"{V1}/share/{token}/zip/check"


# Settings
SETTINGS = f"{V1}/settings"

# Health / Version
HEALTH = f"{V1}/health"
VERSION = f"{V1}/version"


def share_library_path(token: str) -> str:
    """Signed in: add a collection link's public songs to your library."""
    return f"{V1}/share/{token}/library"


def share_save_playlist_path(token: str) -> str:
    """Signed in: copy a playlist link into a playlist of your own."""
    return f"{V1}/share/{token}/playlist"


# Lidarr album requests (mounted only when lidarr_url is set)
LIDARR = f"{V1}/lidarr"
LIDARR_ENABLED = f"{LIDARR}/enabled"
LIDARR_SEARCH = f"{LIDARR}/search"
LIDARR_REQUESTS = f"{LIDARR}/requests"
LIDARR_WEBHOOK = f"{LIDARR}/webhook"


def lidarr_request_path(request_id: str) -> str:
    return f"{LIDARR_REQUESTS}/{request_id}"


def lidarr_request_retry_path(request_id: str) -> str:
    return f"{LIDARR_REQUESTS}/{request_id}/retry"


def lidarr_request_check_path(request_id: str) -> str:
    return f"{LIDARR_REQUESTS}/{request_id}/check"
