"""Small Lidarr API v1 client.

``requests`` in a worker thread, like ``itunes_lookup``. Every call has a
timeout; a busy or unreachable Lidarr (or its metadata server behind it)
raises ``LidarrUnavailable`` so routes can answer 503 instead of 500.
"""

import asyncio
import functools
import logging
import re
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import requests

logger = logging.getLogger(__name__)

TIMEOUT = (3, 15)
# GET /release runs a live search on every indexer.
RELEASE_TIMEOUT = (3, 120)
LOOKUP_TTL_S = 600
LOOKUP_MAX = 128
_BUSY = {429, 502, 503, 504}
# Lidarr calls get their own few threads: a slow Lidarr (a live release search
# can take minutes) must never starve the default pool logins use.
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="lidarr")


class LidarrError(Exception):
    """Lidarr answered, but refused the call."""


class LidarrUnavailable(LidarrError):
    """Lidarr (or its metadata server) is down, slow or rate limiting."""


def _norm(term: str) -> str:
    return " ".join(term.lower().split())


_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_ALBUM_ID = re.compile(
    rf"^(?:lidarr:|(?:https?://)?(?:www\.)?musicbrainz\.org/release-group/)?({_UUID})(?:[/?#].*)?$"
)


def album_term(q: str) -> str:
    """A search for one album by id when ``q`` is a MusicBrainz release-group id or link.

    Lidarr's text search fails outright for some words (its metadata server
    returns an album whose artist it can't place); ``lidarr:<id>`` always works.
    """
    q = q.strip()
    m = _ALBUM_ID.match(q)
    return f"lidarr:{m.group(1).lower()}" if m else q


def build_add_album_body(
    item: dict, *, quality_profile_id: int, metadata_profile_id: int, root_folder: str
) -> dict:
    """POST /album body that adds the artist if needed and monitors only this album.

    ``monitor: "none"`` on its own unmonitors the requested album and the
    artist too, so the album is named in ``albumsToMonitor``.
    """
    album_id = item["foreignAlbumId"]
    artist = item.get("artist") or {}
    return {
        "foreignAlbumId": album_id,
        "title": item.get("title"),
        "monitored": True,
        "anyReleaseOk": True,
        "addOptions": {"searchForNewAlbum": False},
        "artist": {
            "foreignArtistId": artist.get("foreignArtistId"),
            "artistName": artist.get("artistName"),
            "qualityProfileId": quality_profile_id,
            "metadataProfileId": metadata_profile_id,
            "rootFolderPath": root_folder,
            "monitored": True,
            "monitorNewItems": "none",
            "addOptions": {
                "monitor": "none",
                "albumsToMonitor": [album_id],
                "searchForMissingAlbums": False,
            },
        },
    }


class LidarrClient:
    def __init__(self, base_url: str, api_key: str, session=None):
        self.base = base_url.rstrip("/") + "/api/v1"
        self.api_key = api_key
        self.session = session or requests.Session()
        self._lookups: OrderedDict[str, tuple[float, list]] = OrderedDict()
        self._inflight: dict[str, asyncio.Future] = {}

    def _call(self, method: str, path: str, *, params=None, json=None, timeout=TIMEOUT):
        try:
            resp = self.session.request(
                method,
                self.base + path,
                params=params,
                json=json,
                headers={"X-Api-Key": self.api_key},
                timeout=timeout,
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            raise LidarrUnavailable(f"lidarr unreachable: {exc}") from exc
        except requests.RequestException as exc:
            raise LidarrUnavailable(f"lidarr request failed: {exc}") from exc
        if resp.status_code in _BUSY:
            raise LidarrUnavailable(f"lidarr busy ({resp.status_code})")
        if resp.status_code >= 400:
            raise LidarrError(f"lidarr refused {method} {path} ({resp.status_code})")
        if resp.status_code == 204:
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    async def _request(self, method: str, path: str, **kw):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _POOL, functools.partial(self._call, method, path, **kw)
        )

    # --- lookups ----------------------------------------------------------

    async def lookup(self, term: str) -> list[dict]:
        """Albums matching free text, from Lidarr's metadata server. Cached."""
        key = _norm(term)
        hit = self._lookups.get(key)
        if hit and time.monotonic() - hit[0] < LOOKUP_TTL_S:
            self._lookups.move_to_end(key)
            return hit[1]
        # identical searches in flight share one call to the metadata server
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.ensure_future(
                self._request("GET", "/album/lookup", params={"term": term})
            )
            self._inflight[key] = task
            task.add_done_callback(lambda _t: self._inflight.pop(key, None))
        found = await asyncio.shield(task) or []
        self._lookups[key] = (time.monotonic(), found)
        while len(self._lookups) > LOOKUP_MAX:
            self._lookups.popitem(last=False)
        return found

    async def lookup_mbid(self, album_mbid: str) -> dict | None:
        """One album by MusicBrainz release-group id; has ``id`` when in Lidarr."""
        found = await self._request(
            "GET", "/album/lookup", params={"term": f"lidarr:{album_mbid}"}
        )
        for item in found or []:
            if item.get("foreignAlbumId") == album_mbid:
                return item
        return None

    # --- changes ----------------------------------------------------------

    async def add_album(
        self,
        item: dict,
        *,
        quality_profile_id: int,
        metadata_profile_id: int,
        root_folder: str,
    ) -> dict:
        body = build_add_album_body(
            item,
            quality_profile_id=quality_profile_id,
            metadata_profile_id=metadata_profile_id,
            root_folder=root_folder,
        )
        return await self._request("POST", "/album", json=body)

    async def monitor(self, album_ids: list[int]) -> None:
        await self._request(
            "PUT", "/album/monitor", json={"albumIds": album_ids, "monitored": True}
        )

    async def monitor_artist(self, artist_id: int) -> None:
        """Monitor the artist itself (not its albums).

        ``monitor: "none"`` leaves a new artist unmonitored, and Lidarr's RSS
        sync skips unmonitored artists. ``monitorNewItems`` stays "none", so
        no other album is pulled in.
        """
        await self._request(
            "PUT", "/artist/editor", json={"artistIds": [artist_id], "monitored": True}
        )

    async def album_search(self, album_ids: list[int]) -> dict:
        return await self._request(
            "POST", "/command", json={"name": "AlbumSearch", "albumIds": album_ids}
        )

    async def remove_queue(self, queue_id: int) -> None:
        """Stop tracking a stuck download and blocklist that release.

        ``removeFromClient=false``: the torrent and anything it downloaded stay
        in the download client. Songbird never deletes downloaded files.
        """
        await self._request(
            "DELETE",
            f"/queue/{queue_id}",
            params={
                "blocklist": "true",
                "removeFromClient": "false",
                "skipRedownload": "true",
            },
        )

    # --- status -----------------------------------------------------------

    async def command(self, command_id: int) -> dict:
        return await self._request("GET", f"/command/{command_id}")

    async def queue(self, album_ids: list[int] | None) -> list[dict]:
        """Queue records for these albums; ``None`` for the whole queue."""
        if album_ids is not None and not album_ids:
            return []
        params = {"includeAlbum": "false"}
        if album_ids is not None:
            params["albumIds"] = album_ids
        found = await self._request("GET", "/queue/details", params=params)
        return found or []

    async def album(self, album_id: int) -> dict:
        """One library album, with ``statistics.trackFileCount``."""
        return await self._request("GET", f"/album/{album_id}") or {}

    async def trackfiles(self, album_id: int) -> list[dict]:
        """The album's files in Lidarr's library (``path`` as Lidarr sees it)."""
        return (
            await self._request("GET", "/trackfile", params={"albumId": album_id}) or []
        )

    async def history(self, album_id: int, event_type: int | None = None) -> list[dict]:
        params = {
            "albumId": album_id,
            "pageSize": 50,
            "sortKey": "date",
            "sortDirection": "descending",
        }
        if event_type is not None:
            params["eventType"] = event_type
        found = await self._request("GET", "/history", params=params)
        if isinstance(found, dict):
            return found.get("records") or []
        return found or []

    async def grab_release(self, guid: str, indexer_id: int) -> None:
        """Grab one release from the last live search (Lidarr caches it 30 min)."""
        # Lidarr fetches the .torrent through the indexer, which can be slow
        await self._request(
            "POST",
            "/release",
            json={"guid": guid, "indexerId": indexer_id},
            timeout=RELEASE_TIMEOUT,
        )

    async def search_keeps_files(self, album: dict) -> bool:
        """Whether searching this album can't make Lidarr replace files it has.

        Lidarr replaces a track file when it grabs a better quality (profile
        upgrades on) or a PROPER/REPACK (media management "Propers and
        Repacks" not "Do not upgrade"). Unknown counts as "would replace".
        """
        profile_id = (album.get("artist") or {}).get("qualityProfileId")
        if not profile_id:
            return False
        profile = await self._request("GET", f"/qualityprofile/{profile_id}") or {}
        if profile.get("upgradeAllowed") is not False:
            return False
        media = await self._request("GET", "/config/mediamanagement") or {}
        return media.get("downloadPropersAndRepacks") in ("doNotUpgrade", "doNotPrefer")

    async def releases(self, album_id: int) -> list[dict]:
        """Live search of every indexer for this album, with rejection reasons."""
        found = await self._request(
            "GET", "/release", params={"albumId": album_id}, timeout=RELEASE_TIMEOUT
        )
        return found or []
