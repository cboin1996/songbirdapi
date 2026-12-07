"""Lidarr album requests: search, request, status, webhook import, poller.

Lidarr and Transmission are fakes injected through dependency overrides; audio
fixtures are made with ffmpeg (CI installs it). Names are unique per test
because the integration database is shared across the session.
"""

import asyncio
import os
import random
import shutil
import subprocess
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import AsyncClient
from songbirdapi import crud, database, itunes_lookup
from songbirdapi.lidarr import poller
from songbirdapi.lidarr.client import LidarrError, LidarrUnavailable
from songbirdapi.lidarr.config import LidarrConfig
from songbirdapi.models import LidarrRequest, LidarrRequestEvent, Song, UserSong
from songbirdapi.routers import lidarr as lidarr_router
from songbirdapi.routes import (
    AUTH_LOGIN,
    LIDARR_ENABLED,
    LIDARR_REQUESTS,
    LIDARR_SEARCH,
    LIDARR_WEBHOOK,
    lidarr_request_check_path,
    lidarr_request_path,
    lidarr_request_retry_path,
)
from songbirdapi.server import app
from sqlalchemy import select

pytestmark = pytest.mark.asyncio(loop_scope="session")

SECRET = "hook-secret"
HOOK = {"X-Songbird-Token": SECRET}


async def login(test_client: AsyncClient, user) -> dict:
    resp = await test_client.post(
        AUTH_LOGIN, json={"username": user.username, "password": "testpass123"}
    )
    return dict(resp.cookies)


def mbid() -> str:
    return str(uuid.uuid4())


def lookup_item(album_mbid, title, artist, in_lidarr_id=None):
    item = {
        "title": title,
        "foreignAlbumId": album_mbid,
        "artistId": 1 if in_lidarr_id else 0,
        "artist": {"artistName": artist, "foreignArtistId": mbid()},
        "releaseDate": "2021-05-21T00:00:00Z",
        "releases": [{"trackCount": 3, "monitored": True}],
        "images": [{"coverType": "cover", "remoteUrl": "https://img/c.jpg"}],
    }
    if in_lidarr_id:
        item["id"] = in_lidarr_id
    return item


class FakeLidarr:
    def __init__(self):
        self.items = {}  # mbid -> lookup item
        self.search_results = []
        self.unavailable = False
        self.broken = set()  # album ids Lidarr answers 404 for
        self.files_by_album = {}  # album id -> [lidarr paths] already on disk
        self.tracks_by_album = {}  # album id -> track count (default: all on disk)
        self.releases_by_album = {}
        self.queue_records = []
        self.history_records = []
        self.command_state = {}
        self.calls = []
        self.unmonitored_artists = set()  # artist ids Lidarr reports unmonitored
        self.on_remove = None  # async hook run inside remove_queue
        self.keeps_files = True  # a search can't replace Lidarr's files
        self.remove_fails = False
        self.untracked_albums = set()  # album ids Lidarr no longer monitors
        # the database is shared across tests and runs: unique ids per fake
        self._next_album = random.randint(10**6, 10**9)
        self._next_cmd = 500

    def _call(self, name, *args):
        self.calls.append((name, args))
        if self.unavailable:
            raise LidarrUnavailable("busy")

    def names(self):
        return [c[0] for c in self.calls]

    async def lookup(self, term):
        self._call("lookup", term)
        return self.search_results

    async def lookup_mbid(self, album_mbid):
        self._call("lookup_mbid", album_mbid)
        return self.items.get(album_mbid)

    async def add_album(self, item, **kw):
        self._call("add_album", item, kw)
        self._next_album += 1
        added = {**item, "id": self._next_album, "artistId": self._next_album + 1}
        self.items[item["foreignAlbumId"]] = added
        return added

    async def monitor_artist(self, artist_id):
        self._call("monitor_artist", artist_id)
        self.unmonitored_artists.discard(artist_id)

    async def monitor(self, album_ids):
        self._call("monitor", album_ids)

    async def album_search(self, album_ids):
        self._call("album_search", album_ids)
        self._next_cmd += 1
        self.command_state[self._next_cmd] = {"id": self._next_cmd, "status": "queued"}
        return self.command_state[self._next_cmd]

    async def command(self, command_id):
        self._call("command", command_id)
        return self.command_state.get(
            command_id, {"id": command_id, "status": "completed"}
        )

    async def queue(self, album_ids):
        self._call("queue", album_ids)
        if album_ids is None:
            return list(self.queue_records)
        return [q for q in self.queue_records if q["albumId"] in album_ids]

    async def album(self, album_id):
        self._call("album", album_id)
        files = self.files_by_album.get(album_id, [])
        tracks = self.tracks_by_album.get(album_id, len(files))
        artist_id = next(
            (
                i.get("artistId")
                for i in self.items.values()
                if i.get("id") == album_id and i.get("artistId")
            ),
            0,
        )
        return {
            "id": album_id,
            "artistId": artist_id,
            "artist": {
                "id": artist_id,
                "monitored": artist_id not in self.unmonitored_artists,
            },
            "statistics": {
                "trackFileCount": len(files),
                # Lidarr: trackCount counts only monitored tracks or ones with
                # a file; totalTrackCount is the release's
                "trackCount": (
                    len(files) if album_id in self.untracked_albums else tracks
                ),
                "totalTrackCount": tracks,
            },
        }

    async def trackfiles(self, album_id):
        self._call("trackfiles", album_id)
        return [
            {"id": i, "path": p}
            for i, p in enumerate(self.files_by_album.get(album_id, []))
        ]

    async def history(self, album_id, event_type=None):
        self._call("history", album_id, event_type)
        if album_id in self.broken:
            raise LidarrError("lidarr refused GET /history (404)")
        return [
            h
            for h in self.history_records
            if h["albumId"] == album_id
            and (event_type is None or h["eventType"] == event_type)
        ]

    async def releases(self, album_id):
        self._call("releases", album_id)
        return self.releases_by_album.get(album_id, [])

    async def search_keeps_files(self, album):
        self._call("search_keeps_files", album.get("id"))
        return self.keeps_files

    async def remove_queue(self, queue_id):
        self._call("remove_queue", queue_id)
        if self.remove_fails:
            raise LidarrError("lidarr refused DELETE /queue (500)")
        if self.on_remove:
            await self.on_remove(queue_id)

    async def grab_release(self, guid, indexer_id):
        self._call("grab_release", guid, indexer_id)


class FakeTransmission:
    def __init__(self):
        self.torrents_by_hash = {}
        self.removed = []

    async def remove_empty(self, info_hash):
        t = self.torrents_by_hash.get(info_hash.lower())
        if t is None or t.get("downloadedEver"):
            return False
        self.removed.append(info_hash.lower())
        return True

    async def torrents(self, hashes):
        return {
            h.lower(): self.torrents_by_hash[h.lower()]
            for h in hashes
            if h.lower() in self.torrents_by_hash
        }


@pytest.fixture
def music_dir(tmp_path):
    d = tmp_path / "music"
    d.mkdir()
    return d


@pytest.fixture
def fake_lidarr():
    return FakeLidarr()


@pytest.fixture
def fake_tx():
    return FakeTransmission()


@pytest.fixture
def cfg(music_dir, admin_user):
    return LidarrConfig(
        url="http://lidarr:8686",
        api_key="k",
        webhook_secret=SECRET,
        root_folder="/music/",
        quality_profile_id=3,
        metadata_profile_id=2,
        music_dir=str(music_dir),
        path_prefix="/music",
        import_username=admin_user.username,
        poll_seconds=30,
        stall_minutes=30,
        transmission_url="",
    )


@pytest_asyncio.fixture
async def lidarr_on(cfg, fake_lidarr, fake_tx):
    app.dependency_overrides[lidarr_router.get_lidarr_config] = lambda: cfg
    app.dependency_overrides[lidarr_router.get_lidarr_client] = lambda: fake_lidarr
    app.dependency_overrides[lidarr_router.get_transmission] = lambda: fake_tx
    yield
    for dep in (
        lidarr_router.get_lidarr_config,
        lidarr_router.get_lidarr_client,
        lidarr_router.get_transmission,
    ):
        app.dependency_overrides.pop(dep, None)


@pytest.fixture(autouse=True)
def no_itunes(monkeypatch):
    """iTunes is never reached from these tests unless a test patches a match."""

    async def none(*a, **kw):
        return []

    monkeypatch.setattr(itunes_lookup, "album_search", none)


def make_audio(path, ext, title, artist, album, genre=None, track=1, art=True):
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = [
        "-metadata",
        f"title={title}",
        "-metadata",
        f"artist={artist}",
        "-metadata",
        f"album={album}",
        "-metadata",
        f"track={track}",
        "-metadata",
        "date=2021",
    ]
    if genre:
        meta += ["-metadata", f"genre={genre}"]
    codec = ["-c:a", "libmp3lame"] if ext == ".mp3" else ["-c:a", "aac"]
    inputs = ["-f", "lavfi", "-t", "1", "-i", "anullsrc=r=44100:cl=mono"]
    if art:  # embedded cover, so a fully tagged track is publish-eligible
        inputs += ["-f", "lavfi", "-i", "color=c=red:s=64x64:d=1"]
        codec += [
            "-map",
            "0:a",
            "-map",
            "1:v",
            "-frames:v",
            "1",
            "-c:v",
            "mjpeg",
            "-disposition:v",
            "attached_pic",
        ]
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", *inputs, *meta, *codec, str(path)],
        check=True,
    )
    return path


def download_event(album_id, album_mbid, title, artist, files, download_id="ABCDEF"):
    return {
        "eventType": "Download",
        "artist": {"id": 1, "name": artist, "mbId": mbid(), "path": f"/music/{artist}"},
        "album": {"id": album_id, "mbId": album_mbid, "title": title},
        "tracks": [],
        "trackFiles": [{"id": i, "path": p} for i, p in enumerate(files)],
        "isUpgrade": False,
        "downloadId": download_id,
    }


@asynccontextmanager
async def read_db():
    """session_scope that detaches loaded rows, so asserts can run after it closes."""
    async with database.session_scope() as db:
        yield db
        db.expunge_all()


async def get_request(request_id) -> LidarrRequest:
    async with read_db() as db:
        req = (
            await db.execute(
                select(LidarrRequest).where(LidarrRequest.id == request_id)
            )
        ).scalar_one()
        return req


async def create_request(test_client, user, fake_lidarr, title, artist):
    album_mbid = mbid()
    fake_lidarr.items[album_mbid] = lookup_item(album_mbid, title, artist)
    cookies = await login(test_client, user)
    resp = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": album_mbid}, cookies=cookies
    )
    assert resp.status_code == 201, resp.text
    return resp.json(), album_mbid, cookies


# --- 1. off by default ----------------------------------------------------


async def test_enabled_says_off_without_a_404(test_client, regular_user):
    # The web app asks on every download page; a 404 would log a console error.
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(LIDARR_ENABLED, cookies=cookies)
    assert resp.status_code == 200
    assert resp.json() == {"enabled": False}


async def test_enabled_says_on_when_configured(
    test_client, regular_user, cfg, monkeypatch
):
    monkeypatch.setattr(lidarr_router, "_cfg", cfg)
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(LIDARR_ENABLED, cookies=cookies)
    assert resp.status_code == 200
    assert resp.json() == {"enabled": True}


async def test_enabled_needs_a_login(test_client):
    assert (await test_client.get(LIDARR_ENABLED)).status_code == 401


async def test_routes_404_when_lidarr_not_configured(test_client, regular_user):
    cookies = await login(test_client, regular_user)
    assert (
        await test_client.get(LIDARR_SEARCH, params={"q": "abc"}, cookies=cookies)
    ).status_code == 404
    assert (await test_client.get(LIDARR_REQUESTS, cookies=cookies)).status_code == 404
    assert (
        await test_client.post(LIDARR_WEBHOOK, json={"eventType": "Test"}, headers=HOOK)
    ).status_code == 404


# --- 2/3. search ----------------------------------------------------------


async def test_search_by_musicbrainz_link_looks_up_that_album(
    test_client, regular_user, lidarr_on, fake_lidarr
):
    mbid = "f32fab67-77dd-3937-addc-9062e28e4c37"
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(
        LIDARR_SEARCH,
        params={"q": f"https://musicbrainz.org/release-group/{mbid}"},
        cookies=cookies,
    )
    assert resp.status_code == 200
    assert ("lookup", (f"lidarr:{mbid}",)) in fake_lidarr.calls


async def test_search_requires_auth(test_client, lidarr_on):
    assert (
        await test_client.get(LIDARR_SEARCH, params={"q": "abc"})
    ).status_code == 401


async def test_search_rejects_short_query(test_client, regular_user, lidarr_on):
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(LIDARR_SEARCH, params={"q": "a"}, cookies=cookies)
    assert resp.status_code == 422


async def test_search_returns_albums_with_flags(
    test_client, regular_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    requested, album_mbid, cookies = await create_request(
        test_client, regular_user, fake_lidarr, f"Req {tag}", f"Art {tag}"
    )
    fresh = lookup_item(mbid(), f"Fresh {tag}", f"Art {tag}")
    fake_lidarr.search_results = [fake_lidarr.items[album_mbid], fresh]
    resp = await test_client.get(
        LIDARR_SEARCH, params={"q": f"art {tag}"}, cookies=cookies
    )
    assert resp.status_code == 200
    items = {i["foreign_album_id"]: i for i in resp.json()["items"]}
    assert items[album_mbid]["request"]["id"] == requested["id"]
    hit = items[fresh["foreignAlbumId"]]
    assert hit["title"] == f"Fresh {tag}"
    assert hit["artist"] == f"Art {tag}"
    assert hit["year"] == 2021
    assert hit["track_count"] == 3
    assert hit["cover_url"] == "https://img/c.jpg"
    assert hit["request"] is None
    assert hit["in_songbird"] is None


async def test_search_busy_is_503(test_client, regular_user, fake_lidarr, lidarr_on):
    fake_lidarr.unavailable = True
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(
        LIDARR_SEARCH, params={"q": "anything"}, cookies=cookies
    )
    assert resp.status_code == 503
    assert "busy" in resp.json()["detail"]


# --- 4. request -----------------------------------------------------------


async def test_request_new_album_adds_and_searches(
    test_client, regular_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"A {tag}", f"B {tag}"
    )
    assert body["status"] == "searching"
    assert body["title"] == f"A {tag}"
    names = fake_lidarr.names()
    assert "add_album" in names and "album_search" in names
    added_id = fake_lidarr.items[album_mbid]["id"]
    assert ("album_search", ([added_id],)) in fake_lidarr.calls
    # a new artist comes in unmonitored; monitor it (not its albums) for RSS
    assert ("monitor_artist", (added_id + 1,)) in fake_lidarr.calls
    req = await get_request(body["id"])
    assert req.lidarr_album_id == added_id
    assert req.user_id == regular_user.id


async def test_request_album_already_in_lidarr_monitors_and_searches(
    test_client, regular_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    album_mbid = mbid()
    fake_lidarr.items[album_mbid] = lookup_item(
        album_mbid, f"C {tag}", f"D {tag}", in_lidarr_id=42
    )
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": album_mbid}, cookies=cookies
    )
    assert resp.status_code == 201
    assert ("monitor", ([42],)) in fake_lidarr.calls
    assert ("album_search", ([42],)) in fake_lidarr.calls
    assert "add_album" not in fake_lidarr.names()


async def test_duplicate_request_returns_existing(
    test_client, regular_user, admin_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"E {tag}", f"F {tag}"
    )
    before = len(fake_lidarr.calls)
    cookies = await login(test_client, admin_user)
    again = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": album_mbid}, cookies=cookies
    )
    assert again.status_code == 200
    assert again.json()["id"] == body["id"]
    assert len(fake_lidarr.calls) == before


async def test_request_unknown_album_404(test_client, regular_user, lidarr_on):
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": mbid()}, cookies=cookies
    )
    assert resp.status_code == 404


async def test_request_rejects_bad_id(test_client, regular_user, lidarr_on):
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": "../../x"}, cookies=cookies
    )
    assert resp.status_code == 422


# --- 5. list / detail -----------------------------------------------------


async def test_list_scopes(
    test_client, regular_user, import_user, admin_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    mine, _, cookies = await create_request(
        test_client, regular_user, fake_lidarr, f"G {tag}", f"H {tag}"
    )
    other, _, _ = await create_request(
        test_client, import_user, fake_lidarr, f"I {tag}", f"J {tag}"
    )
    cookies = await login(test_client, regular_user)
    listed = await test_client.get(LIDARR_REQUESTS, cookies=cookies)
    ids = [r["id"] for r in listed.json()["items"]]
    assert mine["id"] in ids and other["id"] not in ids
    assert (
        await test_client.get(LIDARR_REQUESTS, params={"scope": "all"}, cookies=cookies)
    ).status_code == 403
    admin = await login(test_client, admin_user)
    every = await test_client.get(
        LIDARR_REQUESTS, params={"scope": "all", "limit": 200}, cookies=admin
    )
    ids = [r["id"] for r in every.json()["items"]]
    assert mine["id"] in ids and other["id"] in ids


async def test_detail_has_timeline(test_client, regular_user, fake_lidarr, lidarr_on):
    tag = uuid.uuid4().hex[:6]
    body, _, cookies = await create_request(
        test_client, regular_user, fake_lidarr, f"K {tag}", f"L {tag}"
    )
    resp = await test_client.get(lidarr_request_path(body["id"]), cookies=cookies)
    assert resp.status_code == 200
    kinds = [e["kind"] for e in resp.json()["events"]]
    assert kinds[:2] == ["requested", "searched"]


# --- 6. webhook auth ------------------------------------------------------


async def test_webhook_auth(test_client, lidarr_on, cfg):
    assert (
        await test_client.post(LIDARR_WEBHOOK, json={"eventType": "Test"})
    ).status_code == 401
    bad = {"X-Songbird-Token": "nope"}
    assert (
        await test_client.post(LIDARR_WEBHOOK, json={"eventType": "Test"}, headers=bad)
    ).status_code == 401
    assert (
        await test_client.post(LIDARR_WEBHOOK, json={"eventType": "Test"}, headers=HOOK)
    ).status_code == 204
    assert (
        await test_client.post(
            LIDARR_WEBHOOK, json={"eventType": "Rename"}, headers=HOOK
        )
    ).status_code == 204


async def test_webhook_refuses_everything_without_secret(test_client, lidarr_on, cfg):
    cfg.webhook_secret = ""
    empty = {"X-Songbird-Token": ""}
    assert (
        await test_client.post(
            LIDARR_WEBHOOK, json={"eventType": "Test"}, headers=empty
        )
    ).status_code == 401


# --- 7/8/9. import --------------------------------------------------------


async def test_download_imports_tracks_and_keeps_sources(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir, tmp_path
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Artist {tag}", f"Album {tag}"
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    base = music_dir / artist / title
    files = [
        make_audio(
            base / "01.mp3", ".mp3", f"one {tag}", artist, title, genre="Pop", track=1
        ),
        make_audio(
            base / "02.mp3", ".mp3", f"two {tag}", artist, title, genre="Pop", track=2
        ),
        make_audio(
            base / "03.m4a", ".m4a", f"three {tag}", artist, title, genre="Pop", track=3
        ),
    ]
    (base / "04.flac").write_bytes(b"fLaC")
    outside = tmp_path / "outside.mp3"
    shutil.copy(files[0], outside)
    paths = [f"/music/{artist}/{title}/{f.name}" for f in files] + [
        f"/music/{artist}/{title}/04.flac",
        "/music/../outside.mp3",
    ]
    resp = await test_client.post(
        LIDARR_WEBHOOK,
        json=download_event(lidarr_id, album_mbid, title, artist, paths),
        headers=HOOK,
    )
    assert resp.status_code == 202
    req = await get_request(body["id"])
    assert req.status == "imported"
    assert req.tracks_imported == 3
    assert req.album_id
    # Lidarr's files are copied, never moved or deleted
    for f in files:
        assert f.exists()
    assert (base / "04.flac").exists() and outside.exists()
    async with read_db() as db:
        songs = (
            (await db.execute(select(Song).where(Song.album_id == req.album_id)))
            .scalars()
            .all()
        )
    assert len(songs) == 3
    for s in songs:
        assert os.path.dirname(s.file_path) != str(base)
        assert s.owner_id is None  # shared original


async def test_import_counts_the_release_lidarr_picked_not_the_one_looked_up(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    # seen live: lookup's monitored release was "Thriller 40" (34 tracks);
    # the download was the 9-track album, and Lidarr switched to that release
    # on import. Songbird said "9 of 34, incomplete".
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Switch {tag}", f"Album {tag}"
    album_mbid = mbid()
    item = lookup_item(album_mbid, title, artist)
    item["releases"] = [{"trackCount": 34, "monitored": True}]
    fake_lidarr.items[album_mbid] = item
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": album_mbid}, cookies=cookies
    )
    assert resp.json()["tracks_total"] == 34
    request_id = resp.json()["id"]
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    base = music_dir / artist / title
    files = [
        make_audio(base / f"0{n}.mp3", ".mp3", f"t{n} {tag}", artist, title, track=n)
        for n in (1, 2)
    ]
    paths = [f"/music/{artist}/{title}/{f.name}" for f in files]
    fake_lidarr.files_by_album[lidarr_id] = paths  # Lidarr: 2 of 2
    resp = await test_client.post(
        LIDARR_WEBHOOK,
        json=download_event(lidarr_id, album_mbid, title, artist, paths),
        headers=HOOK,
    )
    assert resp.status_code == 202
    req = await get_request(request_id)
    assert req.status == "imported"
    assert req.tracks_total == 2
    assert not req.detail.get("partial")
    assert "incomplete" not in (req.detail.get("problem") or "")


async def test_same_webhook_twice_is_idempotent(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Twice {tag}", f"Album {tag}"
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    f = make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"t {tag}", artist, title, genre="Pop"
    )
    event = download_event(
        lidarr_id, album_mbid, title, artist, [f"/music/{artist}/01.mp3"]
    )
    await test_client.post(LIDARR_WEBHOOK, json=event, headers=HOOK)
    await test_client.post(LIDARR_WEBHOOK, json=event, headers=HOOK)
    async with read_db() as db:
        n = len(
            (
                await db.execute(
                    select(Song).where(
                        Song.properties["trackName"].astext == f"t {tag}"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert n == 1
    req = await get_request(body["id"])
    assert req.status == "imported"


async def test_existing_song_is_kept_and_counted(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Keep {tag}", f"Album {tag}"
    existing_uuid = str(uuid.uuid4())
    existing_props = {
        "trackName": f"kept {tag}",
        "artistName": artist,
        "collectionName": "youtube rip",
    }
    async with read_db() as db:
        await crud.insert_song(
            db,
            Song(
                uuid=existing_uuid,
                url="https://yt/x",
                file_path="/tmp/yt.mp3",
                properties=existing_props,
                owner_id=regular_user.id,
            ),
        )
        await crud.add_to_library(db, regular_user.id, existing_uuid)
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    make_audio(
        music_dir / artist / "01.mp3",
        ".mp3",
        f"kept {tag}",
        artist,
        title,
        genre="Pop",
        track=1,
    )
    make_audio(
        music_dir / artist / "02.mp3",
        ".mp3",
        f"new {tag}",
        artist,
        title,
        genre="Pop",
        track=2,
    )
    paths = [f"/music/{artist}/01.mp3", f"/music/{artist}/02.mp3"]
    await test_client.post(
        LIDARR_WEBHOOK,
        json=download_event(lidarr_id, album_mbid, title, artist, paths),
        headers=HOOK,
    )
    req = await get_request(body["id"])
    assert req.tracks_existing == 1
    assert req.tracks_imported == 1
    async with read_db() as db:
        kept = (
            await db.execute(select(Song).where(Song.uuid == existing_uuid))
        ).scalar_one()
        in_lib = (
            (
                await db.execute(
                    select(UserSong).where(UserSong.song_id == existing_uuid)
                )
            )
            .scalars()
            .all()
        )
    assert kept.properties == existing_props
    assert kept.file_path == "/tmp/yt.mp3"
    assert kept.owner_id == regular_user.id
    assert len(in_lib) == 1


async def test_itunes_fills_missing_tags_only(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir, monkeypatch
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Fill {tag}", f"Album {tag}"
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]

    async def album_search(name, a):
        return [
            {
                "provider_id": "1560735414",
                "name": title,
                "artist": artist,
                "track_count": 2,
            }
        ]

    class T:
        def __init__(self, **kw):
            self.__dict__.update(kw)

        def model_dump(self):
            return dict(self.__dict__)

    tracks = [
        T(
            trackName=f"nogenre {tag}",
            artistName=artist,
            collectionName=title,
            collectionId=1560735414,
            primaryGenreName="Pop",
            releaseDate="2021-05-21T07:00:00Z",
            artworkUrl100="https://is1-ssl.mzstatic.com/x/100x100bb.jpg",
            trackNumber=1,
            discNumber=1,
            trackCount=2,
        ),
        T(
            trackName=f"hasgenre {tag}",
            artistName=artist,
            collectionName=title,
            collectionId=1560735414,
            primaryGenreName="Pop",
            releaseDate="2021-05-21T07:00:00Z",
            artworkUrl100="https://is1-ssl.mzstatic.com/x/100x100bb.jpg",
            trackNumber=2,
            discNumber=1,
            trackCount=2,
        ),
    ]

    async def album_tracks(provider_id):
        return tracks, 2

    monkeypatch.setattr(itunes_lookup, "album_search", album_search)
    monkeypatch.setattr(itunes_lookup, "album_tracks", album_tracks)
    make_audio(
        music_dir / artist / "01.mp3",
        ".mp3",
        f"nogenre {tag}",
        artist,
        title,
        genre=None,
        track=1,
    )
    make_audio(
        music_dir / artist / "02.mp3",
        ".mp3",
        f"hasgenre {tag}",
        artist,
        title,
        genre="Indie",
        track=2,
    )
    paths = [f"/music/{artist}/01.mp3", f"/music/{artist}/02.mp3"]
    await test_client.post(
        LIDARR_WEBHOOK,
        json=download_event(lidarr_id, album_mbid, title, artist, paths),
        headers=HOOK,
    )
    async with read_db() as db:
        songs = {
            s.properties["trackName"]: s
            for s in (
                await db.execute(
                    select(Song).where(Song.properties["artistName"].astext == artist)
                )
            ).scalars()
        }
    assert songs[f"nogenre {tag}"].properties["primaryGenreName"] == "Pop"
    assert songs[f"hasgenre {tag}"].properties["primaryGenreName"] == "Indie"
    assert all(s.owner_id is None for s in songs.values())
    req = await get_request(body["id"])
    assert req.tracks_private == 0


async def test_no_itunes_match_and_no_genre_stays_private(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Priv {tag}", f"Album {tag}"
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"p {tag}", artist, title, genre=None
    )
    await test_client.post(
        LIDARR_WEBHOOK,
        json=download_event(
            lidarr_id, album_mbid, title, artist, [f"/music/{artist}/01.mp3"]
        ),
        headers=HOOK,
    )
    req = await get_request(body["id"])
    assert req.tracks_imported == 1
    assert req.tracks_private == 1


async def test_album_without_request_imports_under_import_user(
    test_client, admin_user, lidarr_on, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Direct {tag}", f"Album {tag}"
    album_mbid = mbid()
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"d {tag}", artist, title, genre="Pop"
    )
    resp = await test_client.post(
        LIDARR_WEBHOOK,
        json=download_event(
            9000 + int(tag, 16) % 1000,
            album_mbid,
            title,
            artist,
            [f"/music/{artist}/01.mp3"],
        ),
        headers=HOOK,
    )
    assert resp.status_code == 202
    async with read_db() as db:
        req = (
            await db.execute(
                select(LidarrRequest).where(
                    LidarrRequest.foreign_album_id == album_mbid
                )
            )
        ).scalar_one()
    assert req.user_id is None
    assert req.status == "imported"
    assert req.tracks_imported == 1


# --- failures, grab, retry, check -----------------------------------------


async def test_grab_webhook_sets_downloading(
    test_client, regular_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"M {tag}", f"N {tag}"
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    grab = {
        "eventType": "Grab",
        "artist": {"id": 1, "name": f"N {tag}"},
        "albums": [{"id": lidarr_id, "mbId": album_mbid, "title": f"M {tag}"}],
        "release": {
            "releaseTitle": f"N {tag} - M {tag} MP3 320",
            "indexer": "knaben",
            "size": 90_000_000,
        },
        "downloadId": "ABC123DEF",
    }
    assert (
        await test_client.post(LIDARR_WEBHOOK, json=grab, headers=HOOK)
    ).status_code == 202
    req = await get_request(body["id"])
    assert req.status == "downloading"
    assert req.download_id == "abc123def"
    assert req.detail["release"]["indexer"] == "knaben"


async def test_download_failure_webhook_fails_request(
    test_client, regular_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"O {tag}", f"P {tag}"
    )
    async with read_db() as db:
        req = (
            await db.execute(
                select(LidarrRequest).where(LidarrRequest.id == body["id"])
            )
        ).scalar_one()
        req.download_id = f"dl{tag}"
        req.status = "downloading"
        await db.commit()
    fail = {
        "eventType": "DownloadFailure",
        "releaseTitle": "x",
        "downloadId": f"DL{tag}".upper(),
    }
    assert (
        await test_client.post(LIDARR_WEBHOOK, json=fail, headers=HOOK)
    ).status_code == 202
    req = await get_request(body["id"])
    assert req.status == "failed"
    assert req.reason == "download_failed"


async def test_check_no_releases_then_rate_limited(
    test_client, regular_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    body, _, cookies = await create_request(
        test_client, regular_user, fake_lidarr, f"Q {tag}", f"R {tag}"
    )
    resp = await test_client.post(
        lidarr_request_check_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "failed"
    assert resp.json()["reason"] == "no_releases"
    again = await test_client.post(
        lidarr_request_check_path(body["id"]), cookies=cookies
    )
    assert again.status_code == 429


async def test_retry_searches_again_and_is_rate_limited(
    test_client, regular_user, import_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, cookies = await create_request(
        test_client, regular_user, fake_lidarr, f"S {tag}", f"T {tag}"
    )
    async with read_db() as db:
        req = (
            await db.execute(
                select(LidarrRequest).where(LidarrRequest.id == body["id"])
            )
        ).scalar_one()
        req.status, req.reason = "failed", "no_releases"
        req.last_search_at = datetime.now(timezone.utc) - timedelta(hours=1)
        await db.commit()
    other = await login(test_client, import_user)
    assert (
        await test_client.post(lidarr_request_retry_path(body["id"]), cookies=other)
    ).status_code == 403
    cookies = await login(test_client, regular_user)
    before = fake_lidarr.names().count("album_search")
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "searching"
    assert fake_lidarr.names().count("album_search") == before + 1
    assert (
        await test_client.post(lidarr_request_retry_path(body["id"]), cookies=cookies)
    ).status_code == 429


# --- poller ---------------------------------------------------------------


async def test_poller_monitors_the_added_artist_again_after_lidarr_unmonitors_it(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    # Lidarr's refresh after adding an artist with monitor "none" can undo
    # our monitor call; an unmonitored artist is skipped by RSS sync.
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"M {tag}", f"N {tag}"
    )
    artist_id = fake_lidarr.items[album_mbid]["artistId"]
    fake_lidarr.unmonitored_artists.add(artist_id)
    await poller.tick(cfg, fake_lidarr, fake_tx)
    assert fake_lidarr.calls.count(("monitor_artist", (artist_id,))) == 2
    await poller.tick(cfg, fake_lidarr, fake_tx)
    assert fake_lidarr.calls.count(("monitor_artist", (artist_id,))) == 2
    resp = await test_client.get(
        lidarr_request_path(body["id"]),
        cookies=(await login(test_client, regular_user)),
    )
    assert "artist_added" not in resp.json()["detail"]


async def test_poller_leaves_an_artist_it_did_not_add_alone(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    # the artist was already in Lidarr, unmonitored by its owner: not ours to change
    tag = uuid.uuid4().hex[:6]
    album_mbid = mbid()
    lidarr_id = random.randint(10**6, 10**9)
    item = lookup_item(album_mbid, f"O {tag}", f"P {tag}", in_lidarr_id=lidarr_id)
    item["artistId"] = lidarr_id + 1
    fake_lidarr.items[album_mbid] = item
    fake_lidarr.unmonitored_artists.add(lidarr_id + 1)
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": album_mbid}, cookies=cookies
    )
    assert resp.status_code == 201, resp.text
    await poller.tick(cfg, fake_lidarr, fake_tx)
    assert ("monitor_artist", (lidarr_id + 1,)) not in fake_lidarr.calls


async def test_poller_explains_nothing_grabbed(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"U {tag}", f"V {tag}"
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    for cmd in fake_lidarr.command_state.values():
        cmd["status"] = "completed"
    fake_lidarr.releases_by_album[lidarr_id] = [
        {
            "approved": False,
            "rejections": ["Not enough seeders: 0. Minimum seeders: 1"],
        },
        {"approved": False, "rejections": ["Wrong album"]},
    ]
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert req.status == "failed"
    assert req.reason == "all_rejected"
    assert req.detail["rejections"][0]["reason"] in ("too few seeders", "wrong album")
    # the automatic check runs once, not every tick
    await poller.tick(cfg, fake_lidarr, fake_tx)
    # (other tests' open requests share the fake, so count this album only)
    assert fake_lidarr.calls.count(("releases", (lidarr_id,))) == 1


async def test_poller_tracks_download_progress(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"W {tag}", f"X {tag}"
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    async with read_db() as db:
        req = (
            await db.execute(
                select(LidarrRequest).where(LidarrRequest.id == body["id"])
            )
        ).scalar_one()
        req.status, req.download_id = "downloading", f"hash{tag}"
        await db.commit()
    fake_lidarr.queue_records.append(
        {
            "id": 1,
            "albumId": lidarr_id,
            "status": "downloading",
            "trackedDownloadStatus": "ok",
            "trackedDownloadState": "downloading",
            "size": 100,
            "sizeleft": 40,
            "timeleft": "00:01:00",
            "statusMessages": [],
            "downloadId": f"HASH{tag}".upper(),
        }
    )
    fake_tx.torrents_by_hash[f"hash{tag}"] = {
        "status": 4,
        "percentDone": 0.6,
        "rateDownload": 1000,
        "eta": 60,
        "peersConnected": 5,
        "peersSendingToUs": 2,
        "isStalled": False,
        "error": 0,
        "errorString": "",
        "trackerStats": [{"seederCount": 9}],
    }
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert req.detail["progress"] == 60
    assert req.detail["peers"] == 5
    assert req.detail["seeders"] == 9
    async with read_db() as db:
        kinds = [
            e.kind
            for e in (
                await db.execute(
                    select(LidarrRequestEvent).where(
                        LidarrRequestEvent.request_id == body["id"]
                    )
                )
            ).scalars()
        ]
    assert "progress" in kinds


async def test_poller_survives_lidarr_outage(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    body, _, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"Y {tag}", f"Z {tag}"
    )
    fake_lidarr.unavailable = True
    await poller.tick(cfg, fake_lidarr, fake_tx)  # must not raise
    req = await get_request(body["id"])
    assert req.status == "searching"


async def test_poller_one_broken_request_does_not_block_others(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    bad, bad_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"Bad {tag}", f"B {tag}"
    )
    good, good_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"Good {tag}", f"G {tag}"
    )
    fake_lidarr.broken.add(fake_lidarr.items[bad_mbid]["id"])
    for cmd in fake_lidarr.command_state.values():
        cmd["status"] = "completed"
    await poller.tick(cfg, fake_lidarr, fake_tx)
    assert (await get_request(bad["id"])).status == "searching"
    req = await get_request(good["id"])
    assert req.status == "failed" and req.reason == "no_releases"


# --- review round 1 -------------------------------------------------------


async def set_state(request_id, **fields):
    async with read_db() as db:
        req = (
            await db.execute(
                select(LidarrRequest).where(LidarrRequest.id == request_id)
            )
        ).scalar_one()
        for k, v in fields.items():
            setattr(req, k, v)
        await db.commit()


def ago(**kw):
    return datetime.now(timezone.utc) - timedelta(**kw)


def grab(album_id, download_id, when, title="Old.Release"):
    return {
        "albumId": album_id,
        "eventType": 1,
        "downloadId": download_id,
        "sourceTitle": title,
        "date": when.isoformat().replace("+00:00", "Z"),
        "data": {"indexer": "Knaben", "size": "1000"},
    }


async def test_poller_ignores_grabs_from_before_the_current_search(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"Old {tag}", f"G {tag}"
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    fake_lidarr.history_records.append(grab(lidarr_id, "OLDHASH", ago(hours=2)))
    await poller.tick(cfg, fake_lidarr, fake_tx)
    assert (await get_request(body["id"])).status == "searching"
    fake_lidarr.history_records.insert(
        0,
        grab(
            lidarr_id,
            "NEWHASH",
            datetime.now(timezone.utc) + timedelta(seconds=1),
            "New",
        ),
    )
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert req.status == "downloading"
    assert req.download_id == "newhash"
    assert req.detail["release"]["title"] == "New"


async def test_retry_drops_only_its_own_download_and_never_deletes_data(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, cookies = await create_request(
        test_client, regular_user, fake_lidarr, f"Stall {tag}", f"H {tag}"
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    await set_state(
        body["id"],
        status="downloading",
        download_id=f"stuck{tag}",
        last_search_at=ago(hours=1),
    )
    fake_lidarr.queue_records += [
        {
            "id": 71,
            "albumId": lidarr_id,
            "downloadId": f"STUCK{tag}".upper(),
            "trackedDownloadState": "downloading",
        },
        {
            "id": 72,
            "albumId": lidarr_id + 999,
            "downloadId": "SOMEONEELSE",
            "trackedDownloadState": "downloading",
        },
    ]
    # the stuck grab is still in Lidarr's history, dated just now
    fake_lidarr.history_records.append(
        grab(lidarr_id, f"STUCK{tag}".upper(), datetime.now(timezone.utc))
    )
    fake_lidarr.releases_by_album[lidarr_id] = [release(f"other{tag}", 7)]
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "searching"
    removed = [c[1][0] for c in fake_lidarr.calls if c[0] == "remove_queue"]
    assert removed == [71]
    # the dropped download's grab never flips the request back
    await poller.tick(cfg, fake_lidarr, fake_tx)
    assert (await get_request(body["id"])).status == "searching"


def release(guid, indexer_id, info_hash=None, title=None, approved=True, **kw):
    return {
        "guid": guid,
        "indexerId": indexer_id,
        "indexer": f"ix{indexer_id}",
        "infoHash": info_hash,
        "title": title or f"Release {guid}",
        "approved": approved,
        "rejections": [] if approved else ["Not enough seeders: 0. Minimum seeders: 1"],
        "seeders": kw.get("seeders", 10),
    }


async def stalled_request(test_client, user, fake_lidarr, tag):
    body, album_mbid, cookies = await create_request(
        test_client, user, fake_lidarr, f"Dead {tag}", f"Q {tag}"
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    await set_state(
        body["id"],
        status="downloading",
        download_id=f"dead{tag}",
        last_search_at=ago(hours=1),
        detail={"release": {"title": f"Dead.Release.{tag}", "indexer": "extra"}},
    )
    fake_lidarr.queue_records.append(
        {
            "id": 91,
            "albumId": lidarr_id,
            "downloadId": f"DEAD{tag}".upper(),
            "trackedDownloadState": "downloading",
        }
    )
    return body, lidarr_id, cookies


async def test_retry_of_a_stalled_download_grabs_a_different_release(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    # Lidarr's blocklist can miss a torrent (some indexers give it a new
    # publish date on every search), and its own search then grabs the same
    # dead torrent again. The retry picks the next usable release itself.
    tag = uuid.uuid4().hex[:6]
    body, lidarr_id, cookies = await stalled_request(
        test_client, regular_user, fake_lidarr, tag
    )
    fake_lidarr.releases_by_album[lidarr_id] = [
        # Lidarr's order: the dead torrent again, by hash and by title
        release("g1", 3, info_hash=f"dead{tag}"),
        release("g2", 4, title=f"Dead.Release.{tag}"),
        release("g3", 5, approved=False),
        release("g4", 6),
    ]
    fake_lidarr.releases_by_album[lidarr_id][1]["indexer"] = "extra"
    searches = fake_lidarr.calls.count(("album_search", ([lidarr_id],)))
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "searching"
    assert [c[1] for c in fake_lidarr.calls if c[0] == "grab_release"] == [("g4", 6)]
    assert fake_lidarr.calls.count(("album_search", ([lidarr_id],))) == searches
    req = await get_request(body["id"])
    assert req.status == "searching"
    # the poller doesn't run its own check on top
    assert req.detail["auto_checked"] is True


async def test_retry_prefers_a_well_seeded_release_over_a_better_quality_dead_one(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    # seen live: Lidarr ranks quality first, so its top pick had 2 seeders
    # and never started; a 59-seeder copy sat further down the list
    tag = uuid.uuid4().hex[:6]
    body, lidarr_id, cookies = await stalled_request(
        test_client, regular_user, fake_lidarr, tag
    )
    fake_lidarr.releases_by_album[lidarr_id] = [
        release("aac", 3, seeders=2),
        release("mp3", 4, seeders=59),
        release("mp3b", 5, seeders=80),
    ]
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200, resp.text
    # the first well-seeded one in Lidarr's order, not simply the most seeders
    assert [c[1] for c in fake_lidarr.calls if c[0] == "grab_release"] == [("mp3", 4)]


async def test_retry_falls_back_to_lidarrs_order_when_nothing_is_well_seeded(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    body, lidarr_id, cookies = await stalled_request(
        test_client, regular_user, fake_lidarr, tag
    )
    fake_lidarr.releases_by_album[lidarr_id] = [
        release("a", 3, seeders=1),
        release("b", 4, seeders=None),
    ]
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200, resp.text
    assert [c[1] for c in fake_lidarr.calls if c[0] == "grab_release"] == [("a", 3)]


async def test_retry_says_so_when_the_stalled_release_is_the_only_one(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    body, lidarr_id, cookies = await stalled_request(
        test_client, regular_user, fake_lidarr, tag
    )
    fake_lidarr.releases_by_album[lidarr_id] = [
        release("g1", 3, info_hash=f"DEAD{tag}"),
        release("g2", 4, approved=False),
    ]
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200, resp.text
    assert "grab_release" not in fake_lidarr.names()
    req = await get_request(body["id"])
    assert req.status == "failed"
    assert req.reason == "all_rejected"
    assert "stalled" in req.detail["problem"]


async def test_retry_records_the_dropped_download_before_lidarr_reports_it_failed(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    # removing a queue item makes Lidarr send DownloadFailure at once; it
    # must not fail the request that is being retried
    tag = uuid.uuid4().hex[:6]
    body, lidarr_id, cookies = await stalled_request(
        test_client, regular_user, fake_lidarr, tag
    )
    fake_lidarr.releases_by_album[lidarr_id] = [release("g9", 9)]

    async def lidarr_reports_failure(queue_id):
        resp = await test_client.post(
            LIDARR_WEBHOOK,
            json={"eventType": "DownloadFailure", "downloadId": f"DEAD{tag}"},
            headers=HOOK,
        )
        assert resp.status_code == 202

    fake_lidarr.on_remove = lidarr_reports_failure
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200, resp.text
    req = await get_request(body["id"])
    assert req.status == "searching"
    async with read_db() as db:
        kinds = (
            (
                await db.execute(
                    select(LidarrRequestEvent.kind).where(
                        LidarrRequestEvent.request_id == body["id"]
                    )
                )
            )
            .scalars()
            .all()
        )
    assert "failed" not in kinds


async def test_webhook_ignores_a_grab_of_a_dropped_download(
    test_client, regular_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"Again {tag}", f"R {tag}"
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    await set_state(body["id"], detail={"dropped": [f"dead{tag}"]})
    resp = await test_client.post(
        LIDARR_WEBHOOK,
        json={
            "eventType": "Grab",
            "downloadId": f"DEAD{tag}",
            "albums": [{"id": lidarr_id, "mbId": album_mbid}],
            "release": {"releaseTitle": "Dead.Again", "indexer": "extra"},
        },
        headers=HOOK,
    )
    assert resp.status_code == 202
    req = await get_request(body["id"])
    assert req.status == "searching"
    assert req.download_id is None


async def test_retry_leaves_finished_or_shared_downloads_alone(
    test_client, regular_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, cookies = await create_request(
        test_client, regular_user, fake_lidarr, f"Done {tag}", f"I {tag}"
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    await set_state(
        body["id"],
        status="failed",
        reason="import_failed",
        download_id=f"done{tag}",
        last_search_at=ago(hours=1),
    )
    record = {
        "id": 81,
        "albumId": lidarr_id,
        "downloadId": f"DONE{tag}".upper(),
        "trackedDownloadState": "importBlocked",
    }
    fake_lidarr.queue_records.append(record)
    url = lidarr_request_retry_path(body["id"])
    assert (await test_client.post(url, cookies=cookies)).status_code == 409
    # a box set carrying another album too
    record["trackedDownloadState"] = "downloading"
    fake_lidarr.queue_records.append({**record, "id": 82, "albumId": lidarr_id + 1})
    # the refused retry gave its rate-limit stamp back: 409 again, not 429
    assert (await test_client.post(url, cookies=cookies)).status_code == 409
    assert "remove_queue" not in fake_lidarr.names()


async def test_request_for_album_lidarr_has_imports_its_files_without_searching(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Owned {tag}", f"Album {tag}"
    lidarr_id = random.randint(10**6, 10**9)
    album_mbid = mbid()
    fake_lidarr.items[album_mbid] = lookup_item(
        album_mbid, title, artist, in_lidarr_id=lidarr_id
    )
    paths = []
    for n in (1, 2, 3):
        make_audio(
            music_dir / artist / f"0{n}.mp3",
            ".mp3",
            f"o{n} {tag}",
            artist,
            title,
            genre="Pop",
            track=n,
        )
        paths.append(f"/music/{artist}/0{n}.mp3")
    fake_lidarr.files_by_album[lidarr_id] = paths
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": album_mbid}, cookies=cookies
    )
    assert resp.status_code == 201
    assert resp.json()["status"] == "importing"
    # the whole album is on disk: nothing to search for
    assert "monitor" not in fake_lidarr.names()
    assert "album_search" not in fake_lidarr.names()
    req = await get_request(resp.json()["id"])
    assert req.status == "imported"
    assert req.tracks_imported == 3
    assert not req.detail.get("partial")
    assert all((music_dir / artist / f"0{n}.mp3").exists() for n in (1, 2, 3))


async def test_partial_album_in_lidarr_imports_what_it_has_and_searches_the_rest(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Half {tag}", f"Album {tag}"
    lidarr_id = random.randint(10**6, 10**9)
    album_mbid = mbid()
    fake_lidarr.items[album_mbid] = lookup_item(
        album_mbid, title, artist, in_lidarr_id=lidarr_id
    )
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"h1 {tag}", artist, title, genre="Pop"
    )
    fake_lidarr.files_by_album[lidarr_id] = [f"/music/{artist}/01.mp3"]
    fake_lidarr.tracks_by_album[lidarr_id] = 3
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": album_mbid}, cookies=cookies
    )
    assert resp.status_code == 201
    assert resp.json()["status"] == "searching"
    assert ("monitor", ([lidarr_id],)) in fake_lidarr.calls
    assert ("album_search", ([lidarr_id],)) in fake_lidarr.calls
    req = await get_request(resp.json()["id"])
    assert req.status == "searching"  # the track it had is in, the search goes on
    assert req.tracks_imported == 1
    # the rest arrives: the Download webhook carries the new files only
    for n in (2, 3):
        make_audio(
            music_dir / artist / f"0{n}.mp3",
            ".mp3",
            f"h{n} {tag}",
            artist,
            title,
            genre="Pop",
            track=n,
        )
    resp = await test_client.post(
        LIDARR_WEBHOOK,
        json=download_event(
            lidarr_id,
            album_mbid,
            title,
            artist,
            [f"/music/{artist}/0{n}.mp3" for n in (2, 3)],
        ),
        headers=HOOK,
    )
    assert resp.status_code == 202
    req = await get_request(req.id)
    assert req.status == "imported"
    assert req.tracks_imported == 3
    assert not req.detail.get("partial")


async def test_still_partial_album_can_be_retried(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Short {tag}", f"Album {tag}"
    body, album_mbid, cookies = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"s1 {tag}", artist, title, genre="Pop"
    )
    # the torrent was the short edition: 1 of the 3 tracks
    await test_client.post(
        LIDARR_WEBHOOK,
        json=download_event(
            lidarr_id, album_mbid, title, artist, [f"/music/{artist}/01.mp3"]
        ),
        headers=HOOK,
    )
    req = await get_request(body["id"])
    assert req.status == "imported"
    assert req.detail["partial"] == {"have": 1, "of": 3}
    fake_lidarr.files_by_album[lidarr_id] = [f"/music/{artist}/01.mp3"]
    fake_lidarr.tracks_by_album[lidarr_id] = 3
    await set_state(body["id"], last_search_at=ago(hours=1))
    before = fake_lidarr.names().count("album_search")
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "searching"
    assert fake_lidarr.names().count("album_search") == before + 1


async def test_partial_album_is_not_searched_when_lidarr_would_replace_its_files(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    # Lidarr's profile allows upgrades (or PROPERs): a search could grab a
    # better copy and replace the owner's files. Songbird never causes that.
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Keep {tag}", f"Album {tag}"
    lidarr_id = random.randint(10**6, 10**9)
    album_mbid = mbid()
    fake_lidarr.items[album_mbid] = lookup_item(
        album_mbid, title, artist, in_lidarr_id=lidarr_id
    )
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"k1 {tag}", artist, title, genre="Pop"
    )
    fake_lidarr.files_by_album[lidarr_id] = [f"/music/{artist}/01.mp3"]
    fake_lidarr.tracks_by_album[lidarr_id] = 3
    fake_lidarr.keeps_files = False
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": album_mbid}, cookies=cookies
    )
    assert resp.status_code == 201, resp.text
    assert ("monitor", ([lidarr_id],)) not in fake_lidarr.calls
    assert ("album_search", ([lidarr_id],)) not in fake_lidarr.calls
    req = await get_request(resp.json()["id"])
    assert req.status == "imported"
    assert req.tracks_imported == 1
    assert req.detail["partial"] == {"have": 1, "of": 3}
    assert "upgrade" in req.detail["search_blocked"]
    shown = await test_client.get(lidarr_request_path(req.id), cookies=cookies)
    assert "upgrade" in shown.json()["detail"]["search_blocked"]
    # and retry won't search either
    await set_state(req.id, last_search_at=ago(hours=1))
    resp = await test_client.post(lidarr_request_retry_path(req.id), cookies=cookies)
    assert resp.status_code == 409
    assert "upgrade" in resp.json()["detail"]
    assert ("album_search", ([lidarr_id],)) not in fake_lidarr.calls


async def test_unmonitored_partial_album_counts_its_full_tracklist(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    # an unmonitored album: Lidarr's trackCount equals its file count, so
    # 3 of 12 looked complete
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Unmon {tag}", f"Album {tag}"
    lidarr_id = random.randint(10**6, 10**9)
    album_mbid = mbid()
    fake_lidarr.items[album_mbid] = lookup_item(
        album_mbid, title, artist, in_lidarr_id=lidarr_id
    )
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"u1 {tag}", artist, title, genre="Pop"
    )
    fake_lidarr.files_by_album[lidarr_id] = [f"/music/{artist}/01.mp3"]
    fake_lidarr.tracks_by_album[lidarr_id] = 3
    fake_lidarr.untracked_albums.add(lidarr_id)
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": album_mbid}, cookies=cookies
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "searching"
    req = await get_request(resp.json()["id"])
    assert req.tracks_total == 3


async def test_new_album_of_an_artist_already_in_lidarr_leaves_the_artist_alone(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    # the owner may have unmonitored the artist on purpose
    tag = uuid.uuid4().hex[:6]
    album_mbid = mbid()
    item = lookup_item(album_mbid, f"New {tag}", f"Known {tag}")
    item["artistId"] = 4242
    item["artist"]["id"] = 4242
    fake_lidarr.items[album_mbid] = item
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(
        LIDARR_REQUESTS, json={"foreign_album_id": album_mbid}, cookies=cookies
    )
    assert resp.status_code == 201, resp.text
    assert all(c[0] != "monitor_artist" for c in fake_lidarr.calls)
    fake_lidarr.unmonitored_artists.add(fake_lidarr.items[album_mbid]["artistId"])
    await poller.tick(cfg, fake_lidarr, fake_tx)
    assert all(c[0] != "monitor_artist" for c in fake_lidarr.calls)
    assert "artist_added" not in (await get_request(resp.json()["id"])).detail


async def test_a_dropped_torrent_grabbed_again_does_not_drive_the_new_download(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    # after a retry Lidarr's RSS can re-grab the dead torrent; the queue then
    # holds it and the new download for the same album
    tag = uuid.uuid4().hex[:6]
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"Two {tag}", f"W {tag}"
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    await set_state(
        body["id"],
        status="downloading",
        download_id=f"new{tag}",
        detail={"dropped": [f"dead{tag}"]},
    )
    fake_lidarr.queue_records += [
        {
            "id": 1,
            "albumId": lidarr_id,
            "downloadId": f"DEAD{tag}".upper(),
            "trackedDownloadState": "downloadFailed",
            "size": 100,
            "sizeleft": 100,
        },
        {
            "id": 2,
            "albumId": lidarr_id,
            "downloadId": f"NEW{tag}".upper(),
            "trackedDownloadState": "downloading",
            "size": 100,
            "sizeleft": 40,
        },
    ]
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert req.status == "downloading"
    assert req.detail["progress"] == 60


async def test_retry_takes_an_empty_dead_torrent_out_of_the_client(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    # a magnet that never found a seeder has nothing on disk: leaving it in
    # Transmission only clutters it. One with any data is left alone.
    tag = uuid.uuid4().hex[:6]
    body, lidarr_id, cookies = await stalled_request(
        test_client, regular_user, fake_lidarr, tag
    )
    fake_lidarr.releases_by_album[lidarr_id] = [release("g1", 1)]
    fake_tx.torrents_by_hash[f"dead{tag}"] = {"downloadedEver": 0}
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200, resp.text
    assert fake_tx.removed == [f"dead{tag}"]


async def test_retry_leaves_a_torrent_with_data_in_the_client(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    body, lidarr_id, cookies = await stalled_request(
        test_client, regular_user, fake_lidarr, tag
    )
    fake_lidarr.releases_by_album[lidarr_id] = [release("g1", 1)]
    fake_tx.torrents_by_hash[f"dead{tag}"] = {"downloadedEver": 5_000}
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200, resp.text
    assert fake_tx.removed == []


async def test_a_failed_removal_takes_the_drop_back(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    body, lidarr_id, cookies = await stalled_request(
        test_client, regular_user, fake_lidarr, tag
    )
    fake_lidarr.remove_fails = True
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 502
    req = await get_request(body["id"])
    assert req.status == "downloading"
    assert f"dead{tag}" not in (req.detail.get("dropped") or [])
    assert not req.detail.get("dropped_releases")
    # a real failure of that download still counts
    resp = await test_client.post(
        LIDARR_WEBHOOK,
        json={"eventType": "DownloadFailure", "downloadId": f"DEAD{tag}"},
        headers=HOOK,
    )
    assert (await get_request(body["id"])).status == "failed"


async def test_a_lost_release_pick_is_followed_up_by_the_poller(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg, monkeypatch
):
    # the process stopped before the background pick ran: the poller's own
    # check takes over once the pick is overdue
    tag = uuid.uuid4().hex[:6]
    body, lidarr_id, cookies = await stalled_request(
        test_client, regular_user, fake_lidarr, tag
    )

    async def lost(*a, **kw):
        return None

    monkeypatch.setattr(lidarr_router, "_grab_another", lost)
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200, resp.text
    fake_lidarr.releases_by_album[lidarr_id] = []
    await poller.tick(cfg, fake_lidarr, fake_tx)
    assert (await get_request(body["id"])).status == "searching"  # not overdue yet
    detail = dict((await get_request(body["id"])).detail)
    detail["picking_since"] = ago(minutes=20).isoformat()
    await set_state(body["id"], detail=detail)
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert req.status == "failed"
    assert req.reason == "no_releases"


async def test_a_lost_queue_record_does_not_import_a_partial_album_early(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg, music_dir
):
    # downloading the rest of a partial album; a poll lands before Lidarr's
    # queue shows the download. The old files must not end the request.
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Early {tag}", f"Album {tag}"
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"e1 {tag}", artist, title, genre="Pop"
    )
    path = f"/music/{artist}/01.mp3"
    fake_lidarr.files_by_album[lidarr_id] = [path]
    fake_lidarr.tracks_by_album[lidarr_id] = 3
    await set_state(
        body["id"],
        status="downloading",
        download_id=f"rest{tag}",
        tracks_imported=1,
        detail={"files": {path: "shared"}},
    )
    await poller.tick(cfg, fake_lidarr, fake_tx)
    assert (await get_request(body["id"])).status == "downloading"


async def test_check_only_for_owner_and_not_while_downloading(
    test_client, regular_user, import_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    body, _, cookies = await create_request(
        test_client, regular_user, fake_lidarr, f"Chk {tag}", f"J {tag}"
    )
    other = await login(test_client, import_user)
    url = lidarr_request_check_path(body["id"])
    assert (await test_client.post(url, cookies=other)).status_code == 403
    await set_state(body["id"], status="downloading", download_id=f"d{tag}")
    assert (await test_client.post(url, cookies=cookies)).status_code == 409
    assert "releases" not in fake_lidarr.names()


async def test_poller_imports_when_lidarr_imported_without_webhook(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Quiet {tag}", f"Album {tag}"
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    await set_state(body["id"], status="downloading", download_id=f"q{tag}")
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"q {tag}", artist, title, genre="Pop"
    )
    fake_lidarr.files_by_album[lidarr_id] = [f"/music/{artist}/01.mp3"]
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert req.status == "imported"
    assert req.tracks_imported == 1


async def test_poller_fails_download_that_left_the_queue_without_files(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    body, _, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"Gone {tag}", f"K {tag}"
    )
    await set_state(body["id"], status="downloading", download_id=f"g{tag}")
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert req.status == "downloading"  # grace period: the webhook may follow
    await set_state(
        body["id"], detail={**req.detail, "gone_since": ago(minutes=11).isoformat()}
    )
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert (req.status, req.reason) == ("failed", "download_failed")


async def test_poller_finishes_an_interrupted_import(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Halt {tag}", f"Album {tag}"
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    for n in (1, 2):
        make_audio(
            music_dir / artist / f"0{n}.mp3",
            ".mp3",
            f"h{n} {tag}",
            artist,
            title,
            genre="Pop",
            track=n,
        )
    paths = [f"/music/{artist}/0{n}.mp3" for n in (1, 2)]
    fake_lidarr.files_by_album[lidarr_id] = paths
    # first track got in before the restart
    await set_state(
        body["id"],
        status="importing",
        detail={"files": {paths[0]: "shared"}},
        updated_at=ago(hours=1),
    )
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert req.status == "imported"
    assert req.tracks_imported == 2  # the earlier track still counts
    async with read_db() as db:
        n = len(
            (
                await db.execute(
                    select(Song).where(Song.properties["artistName"].astext == artist)
                )
            )
            .scalars()
            .all()
        )
    assert n == 1  # only the unfinished track was imported this time


async def test_import_error_fails_request_instead_of_hanging(
    test_client, regular_user, fake_lidarr, lidarr_on, monkeypatch
):
    from songbirdapi.lidarr import importer

    tag = uuid.uuid4().hex[:6]
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"Boom {tag}", f"L {tag}"
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]

    def boom(*a, **kw):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(importer, "resolve_track_path", boom)
    resp = await test_client.post(
        LIDARR_WEBHOOK,
        json=download_event(
            lidarr_id, album_mbid, f"Boom {tag}", f"L {tag}", ["/music/x.mp3"]
        ),
        headers=HOOK,
    )
    assert resp.status_code == 202
    req = await get_request(body["id"])
    assert (req.status, req.reason) == ("failed", "import_failed")


async def test_partial_imports_add_up(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Parts {tag}", f"Album {tag}"
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    paths = []
    for n in (1, 2, 3):
        make_audio(
            music_dir / artist / f"0{n}.mp3",
            ".mp3",
            f"p{n} {tag}",
            artist,
            title,
            genre="Pop",
            track=n,
        )
        paths.append(f"/music/{artist}/0{n}.mp3")
    for batch in (paths[:2], paths[2:], paths):  # last one repeats everything
        resp = await test_client.post(
            LIDARR_WEBHOOK,
            json=download_event(lidarr_id, album_mbid, title, artist, batch),
            headers=HOOK,
        )
        assert resp.status_code == 202
    req = await get_request(body["id"])
    assert (req.tracks_imported, req.tracks_existing) == (3, 0)
    assert req.status == "imported"


async def test_other_users_private_song_does_not_block_import(
    test_client, regular_user, import_user, fake_lidarr, lidarr_on, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Priv {tag}", f"Album {tag}"
    async with read_db() as db:
        await crud.insert_song(
            db,
            Song(
                uuid=str(uuid.uuid4()),
                url="",
                file_path="/tmp/other.mp3",
                properties={"trackName": f"mine {tag}", "artistName": artist},
                owner_id=import_user.id,
            ),
        )
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"mine {tag}", artist, title, genre="Pop"
    )
    resp = await test_client.post(
        LIDARR_WEBHOOK,
        json=download_event(
            lidarr_id, album_mbid, title, artist, [f"/music/{artist}/01.mp3"]
        ),
        headers=HOOK,
    )
    assert resp.status_code == 202
    req = await get_request(body["id"])
    assert (req.tracks_imported, req.tracks_existing) == (1, 0)


async def test_failed_search_command_is_lidarr_error(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg
):
    tag = uuid.uuid4().hex[:6]
    body, _, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"Err {tag}", f"M {tag}"
    )
    cmd_id = (await get_request(body["id"])).detail["command_id"]
    fake_lidarr.command_state[cmd_id] = {
        "id": cmd_id,
        "status": "failed",
        "message": "No indexers available",
    }
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert (req.status, req.reason) == ("failed", "lidarr_error")
    assert "No indexers available" in req.detail["problem"]


async def test_detail_hides_requester_from_other_users(
    test_client, regular_user, import_user, fake_lidarr, lidarr_on
):
    tag = uuid.uuid4().hex[:6]
    body, _, cookies = await create_request(
        test_client, regular_user, fake_lidarr, f"Who {tag}", f"N {tag}"
    )
    url = lidarr_request_path(body["id"])
    mine = (await test_client.get(url, cookies=cookies)).json()
    assert mine["requested_by"] == regular_user.username
    other = await login(test_client, import_user)
    theirs = (await test_client.get(url, cookies=other)).json()
    assert theirs["requested_by"] is None
    assert all("by" not in e["data"] for e in theirs["events"])
    assert regular_user.username not in str(theirs)


async def test_search_is_throttled_per_user(
    test_client, regular_user, fake_lidarr, lidarr_on, monkeypatch
):
    monkeypatch.setattr(lidarr_router, "SEARCH_LIMIT", 2)
    lidarr_router._searches.clear()
    cookies = await login(test_client, regular_user)
    codes = [
        (
            await test_client.get(LIDARR_SEARCH, params={"q": f"q{n}"}, cookies=cookies)
        ).status_code
        for n in range(3)
    ]
    assert codes == [200, 200, 429]
    lidarr_router._searches.clear()


async def test_poller_imports_when_queue_is_gone_but_torrent_still_seeds(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Seed {tag}", f"Album {tag}"
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    await set_state(body["id"], status="downloading", download_id=f"seed{tag}")
    fake_tx.torrents_by_hash[f"seed{tag}"] = {
        "status": 6,
        "percentDone": 1.0,
        "peersConnected": 3,
        "error": 0,
        "isStalled": False,
    }
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"s {tag}", artist, title, genre="Pop"
    )
    fake_lidarr.files_by_album[lidarr_id] = [f"/music/{artist}/01.mp3"]
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert req.status == "imported"


async def test_missing_files_are_tried_again_on_retry(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    tag = uuid.uuid4().hex[:6]
    artist, title = f"Mount {tag}", f"Album {tag}"
    body, album_mbid, cookies = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    path = f"/music/{artist}/01.mp3"
    # the music mount isn't there yet: the file can't be found
    resp = await test_client.post(
        LIDARR_WEBHOOK,
        json=download_event(lidarr_id, album_mbid, title, artist, [path]),
        headers=HOOK,
    )
    assert resp.status_code == 202
    req = await get_request(body["id"])
    assert (req.status, req.reason) == ("failed", "import_failed")
    # mount fixed; Lidarr has the file; the requester retries
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"m {tag}", artist, title, genre="Pop"
    )
    fake_lidarr.files_by_album[lidarr_id] = [path]
    await set_state(body["id"], last_search_at=ago(hours=1))
    resp = await test_client.post(
        lidarr_request_retry_path(body["id"]), cookies=cookies
    )
    assert resp.status_code == 200, resp.text
    req = await get_request(body["id"])
    assert req.status == "imported"
    assert req.tracks_imported == 1


async def test_release_check_errors_are_retried_then_reported(
    test_client, regular_user, fake_lidarr, fake_tx, lidarr_on, cfg, monkeypatch
):
    tag = uuid.uuid4().hex[:6]
    body, _, _ = await create_request(
        test_client, regular_user, fake_lidarr, f"Flaky {tag}", f"O {tag}"
    )
    for cmd in fake_lidarr.command_state.values():
        cmd["status"] = "completed"

    async def refuse(album_id):
        raise LidarrError("lidarr refused GET /release (500)")

    monkeypatch.setattr(fake_lidarr, "releases", refuse)
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert req.status == "searching"
    assert req.detail["check_errors"] == 1 and not req.detail["auto_checked"]
    await poller.tick(cfg, fake_lidarr, fake_tx)
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert req.detail["auto_checked"]
    assert req.detail["problem"] == "Lidarr couldn't run the release check"
    # six hours on, the failure doesn't claim releases were found
    await set_state(body["id"], last_search_at=ago(hours=7))
    await poller.tick(cfg, fake_lidarr, fake_tx)
    req = await get_request(body["id"])
    assert (req.status, req.reason) == ("failed", "lidarr_error")
    assert "couldn't be checked" in req.detail["problem"]


async def test_import_lock_is_released_after_imports(
    test_client, regular_user, fake_lidarr, lidarr_on, music_dir
):
    from songbirdapi.lidarr import importer

    tag = uuid.uuid4().hex[:6]
    artist, title = f"Lock {tag}", f"Album {tag}"
    body, album_mbid, _ = await create_request(
        test_client, regular_user, fake_lidarr, title, artist
    )
    lidarr_id = fake_lidarr.items[album_mbid]["id"]
    make_audio(
        music_dir / artist / "01.mp3", ".mp3", f"l {tag}", artist, title, genre="Pop"
    )
    event = download_event(
        lidarr_id, album_mbid, title, artist, [f"/music/{artist}/01.mp3"]
    )
    await asyncio.gather(
        *(test_client.post(LIDARR_WEBHOOK, json=event, headers=HOOK) for _ in range(3))
    )
    assert body["id"] not in importer._locks
    assert body["id"] not in importer._lock_users
    async with read_db() as db:
        n = len(
            (
                await db.execute(
                    select(Song).where(Song.properties["artistName"].astext == artist)
                )
            )
            .scalars()
            .all()
        )
    assert n == 1
