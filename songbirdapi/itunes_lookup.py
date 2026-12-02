"""An album's tracks from iTunes, for the missing-tracks list.

The lookup runs in a worker thread with a 5 s limit, so a slow iTunes never
holds the event loop, and its answer is cached for an hour per album. Tests
replace `_http_get`, the HTTP boundary.
"""

import asyncio
import re
import time
from collections import OrderedDict

import requests
from pydantic import ValidationError
from songbirdcore.models.itunes_api import ItunesApiSongModel

LOOKUP_URL = "https://itunes.apple.com/lookup"
TIMEOUT_S = 5
CACHE_TTL_S = 3600
CACHE_MAX = 256

_VALID_ID = re.compile(r"^[1-9][0-9]{0,19}$")
_cache: "OrderedDict[str, tuple[float, list[ItunesApiSongModel], int | None]]" = (
    OrderedDict()
)


class LookupFailed(Exception):
    pass


def _http_get(url: str, params: dict, timeout: float) -> dict:
    resp = requests.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _parse(body: dict) -> tuple[list[ItunesApiSongModel], int | None]:
    tracks: list[ItunesApiSongModel] = []
    track_count = None
    for row in body.get("results") or []:
        if not isinstance(row, dict):
            continue
        if row.get("wrapperType") == "collection":
            count = row.get("trackCount")
            if isinstance(count, int) and count > 0:
                track_count = count
            continue
        if row.get("wrapperType") != "track" or row.get("kind") != "song":
            continue
        try:
            track = ItunesApiSongModel.model_validate(row)
        except ValidationError:
            continue
        # As song search shows it: the year only.
        track.releaseDate = str(row.get(track.releaseDateKey, "")).split("-")[0]
        tracks.append(track)
    return tracks, track_count


async def album_tracks(provider_id: str) -> tuple[list[ItunesApiSongModel], int | None]:
    """The album's songs and its track count. Raises LookupFailed."""
    if not _VALID_ID.match(provider_id or ""):
        raise LookupFailed("not an iTunes id")
    now = time.monotonic()
    hit = _cache.get(provider_id)
    if hit and hit[0] > now:
        _cache.move_to_end(provider_id)
        return hit[1], hit[2]
    params = {"id": provider_id, "entity": "song", "limit": 200}
    try:
        body = await asyncio.wait_for(
            asyncio.to_thread(_http_get, LOOKUP_URL, params, TIMEOUT_S),
            timeout=TIMEOUT_S,
        )
    except (requests.RequestException, asyncio.TimeoutError, ValueError) as e:
        raise LookupFailed(str(e)) from e
    if not isinstance(body, dict):
        raise LookupFailed("unexpected response")
    tracks, track_count = _parse(body)
    _cache[provider_id] = (now + CACHE_TTL_S, tracks, track_count)
    _cache.move_to_end(provider_id)
    while len(_cache) > CACHE_MAX:
        _cache.popitem(last=False)
    return tracks, track_count
