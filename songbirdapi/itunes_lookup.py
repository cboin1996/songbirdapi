"""An album's tracks from iTunes, for the missing-tracks list, and the album
search that finds the iTunes album for one with no iTunes ID.

The lookup runs in a worker thread with a 5 s limit, so a slow iTunes never
holds the event loop, and its answer is cached for an hour per album or search. A failure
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
SEARCH_URL = "https://itunes.apple.com/search"
CANDIDATES = 5
SEARCH_ROWS = 25
TIMEOUT_S = 5
CACHE_TTL_S = 3600
CACHE_MAX = 256
FAILURE_TTL_S = 60
MAX_LOOKUPS = 4

logger = logging.getLogger(__name__)

_VALID_ID = re.compile(r"^[1-9][0-9]{0,19}$")
# "(Deluxe Edition)", "[Remastered]" and a trailing year: iTunes matches them as words.
_EXTRAS = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|(?<=\s)(19|20)\d\d$")
_cache: "OrderedDict[str, tuple[float, list[ItunesApiSongModel], int | None]]" = (
    OrderedDict()
)


_searches: "OrderedDict[str, tuple[float, list[dict]]]" = OrderedDict()
_failures: "OrderedDict[str, float]" = OrderedDict()
# Held by the thread, not the caller: a lookup the caller gave up on still counts.
_slots = threading.BoundedSemaphore(MAX_LOOKUPS)


class LookupFailed(Exception):
    pass


def _fetch(url: str, params: dict) -> dict:
    if not _slots.acquire(blocking=False):
        raise LookupFailed("too many lookups in progress")
    try:
        return _http_get(url, params, TIMEOUT_S)
    finally:
        _slots.release()


def _failed(key: str, reason: str) -> LookupFailed:
    logger.warning("itunes lookup %s failed: %s", key, reason)
    _failures[key] = time.monotonic() + FAILURE_TTL_S
    _failures.move_to_end(key)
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


async def _request(key: str, url: str, params: dict) -> dict:
    """One iTunes call off the event loop, within the time limit. Raises LookupFailed."""
    if _failures.get(key, 0) > time.monotonic():
        raise LookupFailed("failed recently")
    try:
        body = await asyncio.wait_for(
            asyncio.to_thread(_fetch, url, params),
            timeout=TIMEOUT_S,
        )
    except (requests.RequestException, asyncio.TimeoutError, ValueError) as e:
        raise _failed(key, str(e) or type(e).__name__) from e
    if not isinstance(body, dict):
        raise _failed(key, "unexpected response")
    return body


def _cached(cache: OrderedDict, key: str):
    hit = cache.get(key)
    if hit and hit[0] > time.monotonic():
        cache.move_to_end(key)
        return hit[1:]
    return None


def _keep(cache: OrderedDict, key: str, *value) -> None:
    cache[key] = (time.monotonic() + CACHE_TTL_S, *value)
    cache.move_to_end(key)
    while len(cache) > CACHE_MAX:
        cache.popitem(last=False)


async def album_tracks(provider_id: str) -> tuple[list[ItunesApiSongModel], int | None]:
    """The album's songs and its track count. Raises LookupFailed."""
    if not _VALID_ID.match(provider_id or ""):
        raise LookupFailed("not an iTunes id")
    hit = _cached(_cache, provider_id)
    if hit:
        return hit[0], hit[1]
    params = {"id": provider_id, "entity": "song", "limit": 200}
    tracks, track_count = _parse(await _request(provider_id, LOOKUP_URL, params))
    _keep(_cache, provider_id, tracks, track_count)
    return tracks, track_count


def _parse_albums(body: dict) -> list[dict]:
    found = []
    for row in body.get("results") or []:
        if not isinstance(row, dict) or row.get("wrapperType") != "collection":
            continue
        provider_id = str(row.get("collectionId") or "")
        name, artist = row.get("collectionName"), row.get("artistName")
        if not _VALID_ID.match(provider_id) or not name or not artist:
            continue
        count = row.get("trackCount")
        found.append(
            {
                "provider_id": provider_id,
                "name": str(name),
                "artist": str(artist),
                "track_count": count if isinstance(count, int) and count > 0 else None,
            }
        )
    return found


def _search_name(name: str) -> str:
    bare = name
    while True:
        shorter = " ".join(_EXTRAS.sub(" ", bare).split())
        if shorter == bare:
            return bare or name
        bare = shorter


async def album_search(name: str, artist: str) -> list[dict]:
    """iTunes albums for this name and artist, best first, only the artist's own
    when it has any. Raises LookupFailed."""
    term = f"{_search_name(name)} {artist}".strip()
    key = f"search:{term.lower()}"
    hit = _cached(_searches, key)
    if hit:
        found = hit[0]
    else:
        params = {"term": term, "entity": "album", "limit": SEARCH_ROWS}
        found = _parse_albums(await _request(key, SEARCH_URL, params))
        _keep(_searches, key, found)
    own = [a for a in found if a["artist"].lower() == artist.strip().lower()]
    pool = own or found
    # The exact name first, so it is never cut off.
    pool = sorted(pool, key=lambda a: a["name"].lower() != name.strip().lower())
    return pool[:CANDIDATES]
