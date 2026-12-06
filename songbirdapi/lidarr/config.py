"""Lidarr settings, resolved once from SongbirdServerConfig."""

from dataclasses import dataclass

from ..settings import SongbirdServerConfig


@dataclass
class LidarrConfig:
    url: str
    api_key: str
    webhook_secret: str
    root_folder: str
    quality_profile_id: int
    metadata_profile_id: int
    music_dir: str
    path_prefix: str
    import_username: str
    poll_seconds: int
    stall_minutes: int
    transmission_url: str


def from_settings(s: SongbirdServerConfig) -> LidarrConfig | None:
    """None when the feature is off (no ``lidarr_url``)."""
    if not s.lidarr_url:
        return None
    return LidarrConfig(
        url=s.lidarr_url.rstrip("/"),
        api_key=s.lidarr_api_key,
        webhook_secret=s.lidarr_webhook_secret,
        root_folder=s.lidarr_root_folder,
        quality_profile_id=s.lidarr_quality_profile_id,
        metadata_profile_id=s.lidarr_metadata_profile_id,
        music_dir=s.lidarr_music_dir,
        path_prefix=s.lidarr_path_prefix,
        import_username=s.lidarr_import_user or s.admin_username,
        poll_seconds=s.lidarr_poll_seconds,
        stall_minutes=s.lidarr_stall_minutes,
        transmission_url=s.transmission_url,
    )
