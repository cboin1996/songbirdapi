"""An album's tracks from iTunes, for the missing-tracks list.

The lookup runs in a worker thread with a 5 s limit, so a slow iTunes never
holds the event loop, and its answer is cached for an hour per album. A failure
is remembered for a minute, and at most MAX_LOOKUPS threads call iTunes at once.
Tests replace `_http_get`, the HTTP boundary.
"""

import asyncio
import logging
import re
import threading
import time
from collections import OrderedDict

import requests
from pydantic import ValidationError
from songbirdcore.models.itunes_api import ItunesApiSongModel

LOOKUP_URL = "https://itunes.apple.com/lookup"
TIMEOUT_S = 5
CACHE_TTL_S = 3600
CACHE_MAX = 256
FAILURE_TTL_S = 60
MAX_LOOKUPS = 4

logger = logging.getLogger(__name__)

_VALID_ID = re.compile(r"^[1-9][0-9]{0,19}$")
_cache: "OrderedDict[str, tuple[float, list[ItunesApiSongModel], int | None]]" = (
    OrderedDict()
)


_failures: "OrderedDict[str, float]" = OrderedDict()
# Held by the thread, not the caller: a lookup the caller gave up on still counts.
_slots = threading.BoundedSemaphore(MAX_LOOKUPS)


class LookupFailed(Exception):
    pass


def _fetch(params: dict) -> dict:
    if not _slots.acquire(blocking=False):
        raise LookupFailed("too many lookups in progress")
    try:
        return _http_get(LOOKUP_URL, params, TIMEOUT_S)
    finally:
        _slots.release()


def _failed(provider_id: str, reason: str) -> LookupFailed:
    logger.warning("itunes lookup %s failed: %s", provider_id, reason)
    _failures[provider_id] = time.monotonic() + FAILURE_TTL_S
    _failures.move_to_end(provider_id)
    while len(_failures) > CACHE_MAX:
        _failures.popitem(last=False)
    return LookupFailed(reason)


def _http_get(url: str, params: dict, timeout: float) -> dict:
    # (connect, read)
    resp = requests.get(url, params=params, timeout=(min(3, timeout), timeout))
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
    if _failures.get(provider_id, 0) > now:
        raise LookupFailed("failed recently")
    params = {"id": provider_id, "entity": "song", "limit": 200}
    try:
        body = await asyncio.wait_for(
            asyncio.to_thread(_fetch, params),
            timeout=TIMEOUT_S,
        )
    except (requests.RequestException, asyncio.TimeoutError, ValueError) as e:
        raise _failed(provider_id, str(e) or type(e).__name__) from e
    if not isinstance(body, dict):
        raise _failed(provider_id, "unexpected response")
    tracks, track_count = _parse(body)
    _cache[provider_id] = (now + CACHE_TTL_S, tracks, track_count)
    _cache.move_to_end(provider_id)
    while len(_cache) > CACHE_MAX:
        _cache.popitem(last=False)
    return tracks, track_count
