"""Lidarr and Transmission HTTP clients, against a fake session (no network)."""

import pytest
import requests
from songbirdapi.lidarr.client import (
    LidarrClient,
    LidarrError,
    LidarrUnavailable,
    album_term,
    build_add_album_body,
)
from songbirdapi.lidarr.transmission import TransmissionClient, TransmissionUnavailable


class FakeResp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.text = "" if body is None else str(body)

    def json(self):
        return self._body


class FakeSession:
    """Records every call; answers from a queue of responses (or raises)."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        nxt = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def lidarr(*responses):
    session = FakeSession(*responses)
    return LidarrClient("http://lidarr:8686", "key", session=session), session


LOOKUP_ITEM = {
    "title": "SOUR",
    "foreignAlbumId": "2ae2e504-7116-4b4f-b632-9748bb18ccd2",
    "artistId": 0,
    "artist": {
        "artistName": "Olivia Rodrigo",
        "foreignArtistId": "6925db17-f35e-42f3-a4eb-84ee6bf5d4b0",
    },
    "releaseDate": "2021-05-21T00:00:00Z",
    "releases": [{"trackCount": 11, "monitored": True}],
    "images": [{"coverType": "cover", "remoteUrl": "https://img/cover.jpg"}],
}


# --- Lidarr --------------------------------------------------------------


async def test_sends_api_key_and_timeout():
    client, session = lidarr(FakeResp(200, []))
    await client.lookup("olivia rodrigo sour")
    method, url, kw = session.calls[0]
    assert method == "GET"
    assert url == "http://lidarr:8686/api/v1/album/lookup"
    assert kw["params"] == {"term": "olivia rodrigo sour"}
    assert kw["headers"]["X-Api-Key"] == "key"
    assert kw["timeout"]


@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_busy_upstream_is_unavailable(status):
    client, _ = lidarr(FakeResp(status, {"message": "Too many requests"}))
    with pytest.raises(LidarrUnavailable):
        await client.lookup("x y")


async def test_timeout_is_unavailable():
    client, _ = lidarr(requests.Timeout("slow"))
    with pytest.raises(LidarrUnavailable):
        await client.lookup("x y")


async def test_connection_error_is_unavailable():
    client, _ = lidarr(requests.ConnectionError("down"))
    with pytest.raises(LidarrUnavailable):
        await client.lookup("x y")


async def test_client_error_is_lidarr_error():
    client, _ = lidarr(FakeResp(400, [{"errorMessage": "bad"}]))
    with pytest.raises(LidarrError):
        await client.lookup("x y")


async def test_lookup_is_cached_per_query():
    client, session = lidarr(FakeResp(200, [LOOKUP_ITEM]))
    a = await client.lookup("Olivia Rodrigo SOUR")
    b = await client.lookup("  olivia   rodrigo sour ")
    assert a == b == [LOOKUP_ITEM]
    assert len(session.calls) == 1


async def test_failed_lookup_is_not_cached():
    client, session = lidarr(FakeResp(429, {}), FakeResp(200, [LOOKUP_ITEM]))
    with pytest.raises(LidarrUnavailable):
        await client.lookup("sour")
    assert await client.lookup("sour") == [LOOKUP_ITEM]
    assert len(session.calls) == 2


def test_add_album_body_monitors_only_that_album():
    body = build_add_album_body(
        LOOKUP_ITEM,
        quality_profile_id=3,
        metadata_profile_id=2,
        root_folder="/music/",
    )
    mbid = LOOKUP_ITEM["foreignAlbumId"]
    assert body["foreignAlbumId"] == mbid
    assert body["monitored"] is True
    artist = body["artist"]
    assert artist["foreignArtistId"] == LOOKUP_ITEM["artist"]["foreignArtistId"]
    assert artist["qualityProfileId"] == 3
    assert artist["metadataProfileId"] == 2
    assert artist["rootFolderPath"] == "/music/"
    assert artist["monitored"] is True
    assert artist["monitorNewItems"] == "none"
    # "none" alone unmonitors the requested album too: the list must name it
    assert artist["addOptions"]["albumsToMonitor"] == [mbid]
    assert artist["addOptions"]["searchForMissingAlbums"] is False


async def test_album_search_command():
    client, session = lidarr(FakeResp(201, {"id": 77, "status": "queued"}))
    cmd = await client.album_search([5])
    assert cmd["id"] == 77
    method, url, kw = session.calls[0]
    assert (method, url) == ("POST", "http://lidarr:8686/api/v1/command")
    assert kw["json"] == {"name": "AlbumSearch", "albumIds": [5]}


async def test_monitor_album():
    client, session = lidarr(FakeResp(202, []))
    await client.monitor([5])
    method, url, kw = session.calls[0]
    assert (method, url) == ("PUT", "http://lidarr:8686/api/v1/album/monitor")
    assert kw["json"] == {"albumIds": [5], "monitored": True}


async def test_remove_queue_blocklists_and_never_deletes_data():
    client, session = lidarr(FakeResp(200, {}))
    await client.remove_queue(9)
    method, url, kw = session.calls[0]
    assert (method, url) == ("DELETE", "http://lidarr:8686/api/v1/queue/9")
    assert kw["params"]["blocklist"] == "true"
    # removeFromClient=true makes Transmission delete the downloaded data
    assert kw["params"]["removeFromClient"] == "false"


async def test_trackfiles_and_album():
    client, session = lidarr(FakeResp(200, [{"path": "/music/a/1.mp3"}]))
    assert await client.trackfiles(5) == [{"path": "/music/a/1.mp3"}]
    method, url, kw = session.calls[0]
    assert (method, url) == ("GET", "http://lidarr:8686/api/v1/trackfile")
    assert kw["params"] == {"albumId": 5}
    client, session = lidarr(
        FakeResp(200, {"id": 5, "statistics": {"trackFileCount": 2}})
    )
    assert (await client.album(5))["statistics"]["trackFileCount"] == 2
    assert session.calls[0][1] == "http://lidarr:8686/api/v1/album/5"


async def test_whole_queue_when_album_ids_none():
    client, session = lidarr(FakeResp(200, []))
    await client.queue(None)
    assert "albumIds" not in session.calls[0][2]["params"]


async def test_identical_lookups_in_flight_share_one_call():
    import asyncio
    import threading

    gate = threading.Event()

    class SlowSession(FakeSession):
        def request(self, method, url, **kw):
            gate.wait(2)
            return super().request(method, url, **kw)

    session = SlowSession(FakeResp(200, [{"foreignAlbumId": "x"}]))
    client = LidarrClient("http://lidarr:8686", "k", session=session)
    first = asyncio.ensure_future(client.lookup("Sour"))
    second = asyncio.ensure_future(client.lookup(" sour "))
    await asyncio.sleep(0.05)
    gate.set()
    assert await first == await second == [{"foreignAlbumId": "x"}]
    assert len(session.calls) == 1


# --- Transmission --------------------------------------------------------


async def test_transmission_session_handshake_and_hash_case():
    rpc_ok = FakeResp(
        200,
        {
            "result": "success",
            "arguments": {"torrents": [{"hashString": "abc123", "percentDone": 0.5}]},
        },
    )
    session = FakeSession(
        FakeResp(409, None, {"X-Transmission-Session-Id": "sid-1"}), rpc_ok
    )
    client = TransmissionClient("http://tx:9091/transmission/rpc", session=session)
    torrents = await client.torrents(["ABC123"])
    assert torrents == {"abc123": {"hashString": "abc123", "percentDone": 0.5}}
    assert len(session.calls) == 2
    _, _, retry = session.calls[1]
    assert retry["headers"]["X-Transmission-Session-Id"] == "sid-1"
    assert retry["json"]["method"] == "torrent-get"
    assert retry["json"]["arguments"]["ids"] == ["abc123"]


async def test_transmission_reuses_session_id():
    ok = FakeResp(200, {"result": "success", "arguments": {"torrents": []}})
    session = FakeSession(
        FakeResp(409, None, {"X-Transmission-Session-Id": "sid-1"}), ok, ok
    )
    client = TransmissionClient("http://tx:9091/transmission/rpc", session=session)
    await client.torrents(["a"])
    await client.torrents(["b"])
    assert len(session.calls) == 3


async def test_transmission_no_hashes_makes_no_call():
    session = FakeSession(FakeResp(200, {}))
    client = TransmissionClient("http://tx:9091/transmission/rpc", session=session)
    assert await client.torrents([]) == {}
    assert session.calls == []


async def test_transmission_down_is_unavailable():
    session = FakeSession(requests.ConnectionError("down"))
    client = TransmissionClient("http://tx:9091/transmission/rpc", session=session)
    with pytest.raises(TransmissionUnavailable):
        await client.torrents(["a"])


async def test_transmission_rpc_failure_is_unavailable():
    session = FakeSession(FakeResp(200, {"result": "no such method"}))
    client = TransmissionClient("http://tx:9091/transmission/rpc", session=session)
    with pytest.raises(TransmissionUnavailable):
        await client.torrents(["a"])


async def test_monitor_artist_uses_artist_editor():
    session = FakeSession(FakeResp(202, {}))
    client = LidarrClient("http://lidarr:8686", "k", session=session)
    await client.monitor_artist(7)
    method, url, kw = session.calls[0]
    assert method == "PUT"
    assert url == "http://lidarr:8686/api/v1/artist/editor"
    assert kw["json"] == {"artistIds": [7], "monitored": True}


THRILLER = "f32fab67-77dd-3937-addc-9062e28e4c37"


@pytest.mark.parametrize(
    "q",
    [
        THRILLER,
        f"  {THRILLER.upper()} ",
        f"lidarr:{THRILLER}",
        f"https://musicbrainz.org/release-group/{THRILLER}",
        f"musicbrainz.org/release-group/{THRILLER}?tab=releases",
    ],
)
def test_album_term_turns_an_album_id_or_link_into_a_lookup_by_id(q):
    # Lidarr fails some text searches outright; an id always finds the album.
    assert album_term(q) == f"lidarr:{THRILLER}"


@pytest.mark.parametrize(
    "q",
    [
        "michael jackson thriller",
        # a release (one pressing), not the release group Lidarr tracks
        f"https://musicbrainz.org/release/{THRILLER}",
        f"thriller {THRILLER}",
    ],
)
def test_album_term_leaves_words_alone(q):
    assert album_term(q) == q.strip()


# --- would a search replace files Lidarr already has? ----------------------

ALBUM = {"id": 3, "artist": {"id": 9, "qualityProfileId": 4}}


@pytest.mark.parametrize(
    "upgrades, propers, keeps",
    [
        (False, "doNotUpgrade", True),
        (True, "doNotUpgrade", False),  # a better quality replaces the file
        (False, "preferAndUpgrade", False),  # a PROPER replaces the file
        (False, "doNotPrefer", True),
    ],
)
async def test_search_keeps_files_only_without_upgrades(upgrades, propers, keeps):
    client, session = lidarr(
        FakeResp(200, {"id": 4, "upgradeAllowed": upgrades}),
        FakeResp(200, {"downloadPropersAndRepacks": propers}),
    )
    assert await client.search_keeps_files(ALBUM) is keeps
    assert session.calls[0][1].endswith("/qualityprofile/4")


async def test_search_keeps_files_is_false_when_it_cannot_tell():
    client, _ = lidarr(FakeResp(200, {}))
    assert await client.search_keeps_files({"id": 3, "artist": {}}) is False
    client, _ = lidarr(FakeResp(200, {"id": 4}), FakeResp(200, {}))
    assert await client.search_keeps_files(ALBUM) is False


async def test_grab_release_allows_a_slow_indexer():
    client, session = lidarr(FakeResp(200, {}))
    await client.grab_release("g", 5)
    method, url, kw = session.calls[0]
    assert (method, url) == ("POST", "http://lidarr:8686/api/v1/release")
    assert kw["json"] == {"guid": "g", "indexerId": 5}
    assert kw["timeout"][1] >= 60


def _tx_rpc(torrent):
    return FakeResp(200, {"result": "success", "arguments": {"torrents": [torrent]}})


EMPTY = {
    "hashString": "dead",
    "downloadedEver": 0,
    "haveValid": 0,
    "haveUnchecked": 0,
    "percentDone": 0,
}


async def test_remove_empty_removes_a_torrent_that_never_got_a_byte_keeping_files():
    session = FakeSession(_tx_rpc(EMPTY), FakeResp(200, {"result": "success"}))
    client = TransmissionClient("http://tx:9091/transmission/rpc", session=session)
    assert await client.remove_empty("DEAD") is True
    _, _, remove = session.calls[1]
    assert remove["json"] == {
        "method": "torrent-remove",
        "arguments": {"ids": ["dead"], "delete-local-data": False},
    }


@pytest.mark.parametrize(
    "field", ["downloadedEver", "haveValid", "haveUnchecked", "percentDone"]
)
async def test_remove_empty_leaves_a_torrent_with_any_data(field):
    session = FakeSession(_tx_rpc({**EMPTY, field: 1}))
    client = TransmissionClient("http://tx:9091/transmission/rpc", session=session)
    assert await client.remove_empty("dead") is False
    assert [c[2]["json"]["method"] for c in session.calls] == ["torrent-get"]


async def test_remove_empty_leaves_an_unknown_torrent():
    session = FakeSession(
        FakeResp(200, {"result": "success", "arguments": {"torrents": []}})
    )
    client = TransmissionClient("http://tx:9091/transmission/rpc", session=session)
    assert await client.remove_empty("dead") is False
    assert len(session.calls) == 1
