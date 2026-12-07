import os
import sys
from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings
from typing import List

_PROJECT_ROOT = Path(__file__).parent.parent


class SongbirdServerConfig(BaseSettings):
    """Configuration using .env file or defaults declared in here"""

    version: str = ""
    root_path: str = sys.path[0]
    downloads_dir: str = os.path.join(root_path, "data", "downloads")
    artwork_dir: str = os.path.join(root_path, "data", "artwork")
    # Editor uploads no save has used yet (see staging.py).
    staging_dir: str = os.path.join(root_path, "data", "staging")
    dirs: List[str] = [downloads_dir, artwork_dir, staging_dir]
    api_key: str
    jwt_secret: str
    cors_origins: str = "http://localhost:3000"
    session_idle_days: int = 30
    session_absolute_days: int = 90
    refresh_replay_window_seconds: int = 60
    # Live sessions a user may hold; a login beyond this signs out the stalest.
    session_max_per_user: int = Field(default=10, ge=1)
    # Kill switch: false turns a reused refresh token into a branch instead of
    # revoking the session. Use only if false logouts show up in prod.
    refresh_reuse_detection: bool = True
    # Secure flag on the auth cookies. Set false only for plain-HTTP local dev.
    cookie_secure: bool = True
    admin_username: str = ""
    admin_email: str = ""
    admin_password: str = ""
    # Lidarr album requests: off unless lidarr_url is set (see lidarr/).
    lidarr_url: str = ""
    lidarr_api_key: str = ""
    # Shared secret Lidarr sends as X-Songbird-Token; empty refuses every webhook.
    lidarr_webhook_secret: str = ""
    lidarr_root_folder: str = "/music/"
    lidarr_quality_profile_id: int = 1
    # Lidarr's built-in "None" profile: only the requested album comes in.
    lidarr_metadata_profile_id: int = 2
    # Lidarr's files as mounted in this container (read-only), and the path
    # prefix Lidarr reports for them.
    lidarr_music_dir: str = "/music"
    lidarr_path_prefix: str = "/music"
    # Owner of albums Lidarr imports without a Songbird request; default admin.
    lidarr_import_user: str = ""
    lidarr_poll_seconds: int = Field(default=30, ge=5)
    lidarr_stall_minutes: int = Field(default=30, ge=1)
    # Optional Transmission RPC URL (http://host:9091/transmission/rpc) for
    # peers, seeders, speed and torrent errors.
    transmission_url: str = ""
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "songbirdapi"
    postgres_user: str = "songbirdapi"
    postgres_password: str

    @property
    def postgres_dsn(self) -> str:
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    class Config:
        env_file = str(_PROJECT_ROOT / f"{os.getenv('ENV', '')}.env")
        env_file_encoding = "utf-8"
