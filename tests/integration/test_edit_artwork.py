"""The editor's artwork: where a save's art comes from, that it lands in the
audio file, and that fetching it can't be pointed at the server's own network."""

import io
import os
import shutil
import subprocess
import uuid

import pytest
import pytest_asyncio
import urllib3
from httpx import AsyncClient
from mutagen.id3 import ID3
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image
from songbirdapi import artwork, crud
from songbirdapi.models import Album, Role, Song, User
from songbirdapi.routes import (
    AUTH_LOGIN,
    PROPERTIES,
    edit_draft_path,
    edit_job_path,
    edit_song_path,
    song_artwork_path,
)
from songbirdapi.security import hash_password
from songbirdapi.settings import SongbirdServerConfig
from sqlalchemy import select

from .conftest import _TestingSession

pytestmark = pytest.mark.asyncio(loop_scope="session")

ARTWORK_DIR = SongbirdServerConfig().artwork_dir  # pyright: ignore
DOWNLOADS_DIR = SongbirdServerConfig().downloads_dir  # pyright: ignore

PROPS = {
    "trackName": "Art Test",
    "artistName": "Artist",
    "collectionName": "Art Album",
    "collectionArtistName": "Artist",
    "artworkUrl100": "https://is1-ssl.mzstatic.com/old/100x100bb.jpg",
    "primaryGenreName": "Pop",
    "trackNumber": 1,
    "trackCount": 10,
    "collectionId": "",
    "discNumber": 1,
    "discCount": 1,
    "releaseDate": "2020-01-01",
    "releaseDateKey": "2020-01-01",
}

PARAMS = {
    "trim_start": 0,
    "trim_end": None,
    "volume": 1.0,
    "fades": [],
    "speed": 1.0,
    "normalize": False,
    "cuts": [],
}

COLORS = {"red": (255, 0, 0), "green": (0, 255, 0), "blue": (0, 0, 255)}


async def login(test_client: AsyncClient, user) -> dict:
    resp = await test_client.post(
        AUTH_LOGIN, json={"username": user.username, "password": "testpass123"}
    )
    return dict(resp.cookies)


def _jpeg(color: str, size: int = 800) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (size, size), color).save(buf, "JPEG")
    return buf.getvalue()


def _color_of(data: bytes) -> str:
    pixel = Image.open(io.BytesIO(data)).convert("RGB").getpixel((5, 5))
    return min(COLORS, key=lambda c: sum(abs(a - b) for a, b in zip(COLORS[c], pixel)))


def _make_audio(ext: str) -> str:
    os.makedirs(DOWNLOADS_DIR, exist_ok=True)
    path = os.path.join(DOWNLOADS_DIR, f"art-test-{uuid.uuid4().hex}{ext}")
    codec = ["-c:a", "aac"] if ext == ".m4a" else ["-c:a", "libmp3lame"]
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi"]
        + ["-i", "sine=frequency=440:duration=2"]
        + codec
        + [path],
        check=True,
    )
    return path


def _embedded(path: str) -> tuple[str, bytes] | None:
    """(mime, bytes) of the picture embedded in the file, or None."""
    if path.endswith(".mp3"):
        pics = ID3(path).getall("APIC")
        return (pics[0].mime, pics[0].data) if pics else None
    covers = MP4(path).get("covr") or []
    if not covers:
        return None
    cover = covers[0]
    mime = "image/jpeg" if cover.imageformat == MP4Cover.FORMAT_JPEG else "image/png"
    return mime, bytes(cover)


_created: list[str] = []


async def _song(
    owner_id: str | None,
    ext: str = ".mp3",
    color: str | None = "green",
    properties: dict | None = None,
) -> Song:
    song_id = str(uuid.uuid4())
    async with _TestingSession() as db:
        song = Song(
            uuid=song_id,
            url=f"https://example.com/{uuid.uuid4().hex}",
            file_path=_make_audio(ext),
            properties=dict(properties or PROPS),
            owner_id=owner_id,
        )
        await crud.insert_song(db, song)
        if color:
            thumb, full = await artwork.store_artwork_from_bytes(
                song_id, _jpeg(color), ARTWORK_DIR
            )
            await crud.update_song_artwork(db, song_id, thumb, full)
    _created.append(song_id)
    async with _TestingSession() as db:
        return await crud.get_song(db, song_id)


async def _get(song_id: str) -> Song:
    async with _TestingSession() as db:
        return await crud.get_song(db, song_id)


@pytest_asyncio.fixture(autouse=True)
async def _cleanup():
    _created.clear()
    yield
    async with _TestingSession() as db:
        # Children first: the 2-edit cap and parent links point upwards.
        rows = (
            (await db.execute(select(Song).where(Song.root_song_id.in_(_created))))
            .scalars()
            .all()
        )
        for song_id in [r.uuid for r in rows] + list(reversed(_created)):
            song = await crud.get_song(db, song_id)
            path = song.file_path if song else None
            await crud.delete_song(db, song_id)
            if path and os.path.exists(path):
                os.remove(path)
            shutil.rmtree(os.path.join(ARTWORK_DIR, song_id), ignore_errors=True)


@pytest_asyncio.fixture
async def other_user(test_client):
    async with _TestingSession() as db:
        user = User(
            id=str(uuid.uuid4()),
            username=f"artother_{uuid.uuid4().hex[:6]}",
            email=f"artother_{uuid.uuid4().hex[:6]}@test.com",
            hashed_password=await hash_password("testpass123"),
            role=Role.user,
        )
        await crud.create_user(db, user)
    yield user
    async with _TestingSession() as db:
        await crud.delete_user(db, user.id)


class FakeWeb:
    """Stands in for DNS and the network under the safe fetch."""

    def __init__(self):
        self.hosts: dict[str, str] = {}
        self.pages: dict[str, tuple[int, dict, bytes]] = {}
        self.requested: list[str] = []

    def resolve(self, host: str, port: int) -> list[str]:
        return [self.hosts.get(host, "93.184.216.34")]

    def get_once(self, url: str, ip: str, host: str, port: int, deadline: float):
        self.chunks_read = 0
        self.requested.append(url)
        status, headers, body = self.pages.get(url, (404, {}, b""))
        chunk = 64 * 1024

        def chunks():
            for i in range(0, len(body), chunk):
                self.chunks_read += 1
                yield body[i : i + chunk]

        return status, headers, chunks()


@pytest.fixture
def web(monkeypatch):
    fake = FakeWeb()
    monkeypatch.setattr(artwork, "_resolve", fake.resolve)
    monkeypatch.setattr(artwork, "_get_once", fake.get_once)
    return fake


async def _save(
    test_client, cookies, song_id, params=None, overwrite=False, as_original=False
):
    resp = await test_client.post(
        edit_song_path(song_id),
        json={
            "params": {**PARAMS, **(params or {})},
            "overwrite": overwrite,
            "as_original": as_original,
        },
        cookies=cookies,
    )
    if resp.status_code != 202:
        return resp, None
    job = await test_client.get(edit_job_path(resp.json()["job_id"]), cookies=cookies)
    return resp, job.json()


async def test_url_choice_on_a_copy_save_sets_and_embeds_the_new_art(
    test_client, regular_user, web
):
    url = "https://art.example.com/new/100x100bb.jpg"
    web.pages[url] = (200, {}, _jpeg("red"))
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)

    _, job = await _save(
        test_client, cookies, source.uuid, {"artwork": {"source": "url", "value": url}}
    )

    assert job["status"] == "done"
    assert job["artwork_failed"] is False
    result = await _get(job["result_song_id"])
    assert result.properties["artworkUrl100"] == url
    assert result.artwork_updated_at > source.artwork_updated_at
    assert _color_of(open(result.artwork_full, "rb").read()) == "red"
    mime, data = _embedded(result.file_path)
    assert mime == "image/jpeg"
    assert _color_of(data) == "red"
    # The source keeps its own art.
    assert _color_of(open(source.artwork_full, "rb").read()) == "green"


async def test_song_choice_on_an_admin_overwrite(test_client, admin_user, web):
    source = await _song(None, ".m4a", "green")
    other = await _song(
        None,
        ".mp3",
        "blue",
        {**PROPS, "artworkUrl100": "https://is1-ssl.mzstatic.com/blue/100x100bb.jpg"},
    )
    cookies = await login(test_client, admin_user)

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "song", "value": other.uuid}},
        overwrite=True,
        as_original=True,
    )

    assert job["status"] == "done"
    assert job["result_song_id"] == source.uuid
    assert job["artwork_failed"] is False
    result = await _get(source.uuid)
    assert (
        result.properties["artworkUrl100"]
        == "https://is1-ssl.mzstatic.com/blue/100x100bb.jpg"
    )
    assert result.artwork_updated_at > source.artwork_updated_at
    assert _color_of(open(result.artwork_full, "rb").read()) == "blue"
    assert _color_of(open(result.artwork_thumb, "rb").read()) == "blue"
    mime, data = _embedded(result.file_path)
    assert mime == "image/jpeg"
    assert _color_of(data) == "blue"
    assert web.requested == []


async def test_trim_only_save_keeps_the_art_in_the_file(test_client, regular_user):
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)

    _, job = await _save(test_client, cookies, source.uuid, {"trim_end": 1.0})

    assert job["status"] == "done"
    result = await _get(job["result_song_id"])
    mime, data = _embedded(result.file_path)
    assert mime == "image/jpeg"
    assert _color_of(data) == "green"
    assert result.artwork_updated_at == source.artwork_updated_at


async def test_changing_only_the_artwork_url_saves_the_new_art(
    test_client, regular_user, web
):
    url = "https://art.example.com/changed/100x100bb.jpg"
    web.pages[url] = (200, {}, _jpeg("blue"))
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"properties_overrides": {"artworkUrl100": url}},
    )

    assert job["status"] == "done"
    result = await _get(job["result_song_id"])
    assert result.properties["artworkUrl100"] == url
    assert _color_of(open(result.artwork_full, "rb").read()) == "blue"
    assert _color_of(_embedded(result.file_path)[1]) == "blue"


async def test_an_api_origin_artwork_url_counts_as_unchanged(
    test_client, regular_user, web
):
    """Old drafts hold the API's own art URL; saving them must not fetch it."""
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)
    own = f"https://songbird.example.com/v1/songs/{source.uuid}/artwork/full/1"

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"properties_overrides": {"artworkUrl100": own, "trackName": "Renamed"}},
    )

    assert job["status"] == "done"
    assert job["artwork_failed"] is False
    assert web.requested == []
    result = await _get(job["result_song_id"])
    assert result.properties["artworkUrl100"] == PROPS["artworkUrl100"]
    assert result.properties["trackName"] == "Renamed"
    assert _color_of(open(result.artwork_full, "rb").read()) == "green"


@pytest.mark.parametrize(
    "url",
    [
        "http://art.example.com/a.jpg",
        "https://127.0.0.1/a.jpg",
        "https://10.1.2.3/a.jpg",
        "https://[::1]/a.jpg",
        "https://localhost/a.jpg",
        "ftp://art.example.com/a.jpg",
    ],
)
async def test_unsafe_artwork_urls_are_refused_at_request(
    test_client, regular_user, web, url
):
    source = await _song(None, ".mp3", None)
    cookies = await login(test_client, regular_user)

    by_choice, _ = await _save(
        test_client, cookies, source.uuid, {"artwork": {"source": "url", "value": url}}
    )
    by_property, _ = await _save(
        test_client,
        cookies,
        source.uuid,
        {"properties_overrides": {"artworkUrl100": url}},
    )

    assert by_choice.status_code == 422
    assert by_property.status_code == 422
    assert web.requested == []


async def test_a_host_resolving_to_a_private_address_is_not_fetched(
    test_client, regular_user, web
):
    url = "https://internal.example.com/a.jpg"
    web.hosts["internal.example.com"] = "10.0.0.5"
    web.pages[url] = (200, {}, _jpeg("red"))
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)

    _, job = await _save(
        test_client, cookies, source.uuid, {"artwork": {"source": "url", "value": url}}
    )

    assert job["status"] == "done"
    assert job["artwork_failed"] is True
    assert web.requested == []
    result = await _get(job["result_song_id"])
    assert result.properties["artworkUrl100"] == PROPS["artworkUrl100"]
    assert _color_of(open(result.artwork_full, "rb").read()) == "green"
    assert _color_of(_embedded(result.file_path)[1]) == "green"


@pytest.mark.parametrize(
    "private_ip", ["192.168.1.2", "169.254.169.254", "100.64.0.1", "fd00::1"]
)
async def test_a_redirect_to_a_private_address_is_not_followed(
    test_client, regular_user, web, private_ip
):
    url = "https://art.example.com/a.jpg"
    web.hosts["inside.example.com"] = private_ip
    web.pages[url] = (302, {"location": "https://inside.example.com/x.jpg"}, b"")
    web.pages["https://inside.example.com/x.jpg"] = (200, {}, _jpeg("red"))
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)

    _, job = await _save(
        test_client, cookies, source.uuid, {"artwork": {"source": "url", "value": url}}
    )

    assert job["artwork_failed"] is True
    assert web.requested == [url]


async def test_a_public_redirect_is_followed(test_client, regular_user, web):
    url = "https://art.example.com/a.jpg"
    web.pages[url] = (301, {"location": "/b.jpg"}, b"")
    web.pages["https://art.example.com/b.jpg"] = (200, {}, _jpeg("blue"))
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)

    _, job = await _save(
        test_client, cookies, source.uuid, {"artwork": {"source": "url", "value": url}}
    )

    assert job["artwork_failed"] is False
    result = await _get(job["result_song_id"])
    assert _color_of(open(result.artwork_full, "rb").read()) == "blue"


async def test_too_many_redirects_fail_the_art(test_client, regular_user, web):
    for i in range(5):
        web.pages[f"https://art.example.com/{i}.jpg"] = (
            302,
            {"location": f"https://art.example.com/{i + 1}.jpg"},
            b"",
        )
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "url", "value": "https://art.example.com/0.jpg"}},
    )

    assert job["artwork_failed"] is True
    assert len(web.requested) == 4


async def test_an_image_over_10_mb_is_not_read_to_the_end(
    test_client, regular_user, web
):
    url = "https://art.example.com/huge.jpg"
    # A real image padded past the limit: only the limit can refuse it.
    web.pages[url] = (200, {}, _jpeg("red") + b"\0" * (12 * 1024 * 1024))
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)

    _, job = await _save(
        test_client, cookies, source.uuid, {"artwork": {"source": "url", "value": url}}
    )

    assert job["status"] == "done"
    assert job["artwork_failed"] is True
    # Stopped at the limit rather than read to the end.
    assert web.chunks_read <= 10 * 1024 // 64 + 1


async def test_url_choice_on_an_admin_overwrite_trim_only_and_new_art(
    test_client, admin_user, web
):
    url = "https://is1-ssl.mzstatic.com/new/600x600bb.jpg"
    web.pages[url] = (200, {}, _jpeg("red"))
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, admin_user)

    _, trimmed = await _save(
        test_client, cookies, source.uuid, {"trim_end": 1.0}, overwrite=True
    )
    assert trimmed["status"] == "done"
    kept = _embedded((await _get(source.uuid)).file_path)
    assert kept is not None and _color_of(kept[1]) == "green"

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "url", "value": url}},
        overwrite=True,
    )

    assert job["status"] == "done"
    assert job["artwork_failed"] is False
    result = await _get(source.uuid)
    assert _color_of(open(result.artwork_full, "rb").read()) == "red"
    assert _color_of(_embedded(result.file_path)[1]) == "red"
    # The tag names the art at the size `artworkUrl100` means.
    assert result.properties["artworkUrl100"] == url.replace("600x600", "100x100")


@pytest.mark.parametrize(
    "error",
    [
        urllib3.exceptions.NewConnectionError(None, "refused"),
        urllib3.exceptions.SSLError("bad certificate"),
        urllib3.exceptions.ProtocolError("cut off"),
        UnicodeError("label too long"),
        RuntimeError("anything else"),
    ],
)
async def test_a_save_survives_any_failure_to_fetch_the_art(
    test_client, regular_user, web, monkeypatch, error
):
    def broken(*args):
        raise error

    monkeypatch.setattr(artwork, "_get_once", broken)
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "url", "value": "https://art.example.com/a.jpg"}},
    )

    assert job["status"] == "done"
    assert job["artwork_failed"] is True


async def test_an_image_over_40_megapixels_is_refused_by_the_job(
    test_client, regular_user, web
):
    buf = io.BytesIO()
    Image.new("L", (7000, 6000)).save(buf, "PNG")
    url = "https://art.example.com/bomb.png"
    web.pages[url] = (200, {}, buf.getvalue())
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)

    _, job = await _save(
        test_client, cookies, source.uuid, {"artwork": {"source": "url", "value": url}}
    )

    assert job["status"] == "done"
    assert job["artwork_failed"] is True
    result = await _get(job["result_song_id"])
    assert _color_of(open(result.artwork_full, "rb").read()) == "green"


async def test_the_upload_route_refuses_an_image_over_40_megapixels(
    test_client, admin_user
):
    source = await _song(None, ".mp3", None)
    buf = io.BytesIO()
    Image.new("L", (7000, 6000)).save(buf, "PNG")
    cookies = await login(test_client, admin_user)

    resp = await test_client.post(
        song_artwork_path(source.uuid),
        files={"file": ("big.png", buf.getvalue(), "image/png")},
        cookies=cookies,
    )

    assert resp.status_code == 422
    assert (await _get(source.uuid)).artwork_thumb is None


async def test_a_song_choice_the_caller_cannot_see_is_refused(
    test_client, regular_user, other_user, web
):
    source = await _song(None, ".mp3", "green")
    private = await _song(other_user.id, ".mp3", "blue")
    cookies = await login(test_client, regular_user)

    resp, _ = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "song", "value": private.uuid}},
    )

    assert resp.status_code == 404


async def test_a_song_choice_of_ones_own_private_song_works(
    test_client, regular_user, web
):
    source = await _song(None, ".mp3", "green")
    mine = await _song(regular_user.id, ".mp3", "red")
    cookies = await login(test_client, regular_user)

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "song", "value": mine.uuid}},
    )

    assert job["artwork_failed"] is False
    result = await _get(job["result_song_id"])
    assert _color_of(open(result.artwork_full, "rb").read()) == "red"


async def test_an_admin_cannot_edit_or_draft_another_users_private_song(
    test_client, admin_user, other_user
):
    private = await _song(other_user.id, ".mp3", "green")
    cookies = await login(test_client, admin_user)

    edit, _ = await _save(test_client, cookies, private.uuid, overwrite=True)
    copy, _ = await _save(test_client, cookies, private.uuid)
    draft = await test_client.put(
        edit_draft_path(private.uuid), json=PARAMS, cookies=cookies
    )

    assert edit.status_code == 404
    assert copy.status_code == 404
    assert draft.status_code == 404


async def test_a_failed_copy_save_leaves_no_art_behind(
    test_client, regular_user, web, monkeypatch
):
    from songbirdapi.routers import edit

    def broken(*a, **k):
        raise RuntimeError("tagging broke")

    monkeypatch.setattr(edit, "_retag_file", broken)
    url = "https://art.example.com/a.jpg"
    web.pages[url] = (200, {}, _jpeg("red"))
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)
    before = set(os.listdir(ARTWORK_DIR))

    _, job = await _save(
        test_client, cookies, source.uuid, {"artwork": {"source": "url", "value": url}}
    )

    assert job["status"] == "failed"
    assert set(os.listdir(ARTWORK_DIR)) == before


async def test_a_failed_overwrite_keeps_the_old_art(
    test_client, admin_user, web, monkeypatch
):
    from songbirdapi.routers import edit

    def broken(*a, **k):
        raise RuntimeError("tagging broke")

    monkeypatch.setattr(edit, "_retag_file", broken)
    url = "https://art.example.com/a.jpg"
    web.pages[url] = (200, {}, _jpeg("red"))
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, admin_user)

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "url", "value": url}},
        overwrite=True,
    )

    assert job["status"] == "failed"
    after = await _get(source.uuid)
    assert after.artwork_updated_at == source.artwork_updated_at
    assert _color_of(open(after.artwork_full, "rb").read()) == "green"
    assert [
        n for n in os.listdir(os.path.dirname(after.artwork_full)) if "tmp" in n
    ] == []


async def test_an_album_choice_keeps_its_provider_id(test_client, regular_user):
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)
    provider_id = str(900000000 + uuid.uuid4().int % 99999999)

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {
            "album": {
                "name": "Provider Album",
                "artist": "Artist",
                "provider_id": provider_id,
            }
        },
    )

    assert job["status"] == "done"
    result = await _get(job["result_song_id"])
    assert result.properties["collectionId"] == provider_id
    async with _TestingSession() as db:
        album = await db.get(Album, result.album_id)
    assert album.provider_id == provider_id


async def test_deleting_a_song_removes_its_art(test_client):
    song = await _song(None, ".mp3", "green")
    art_dir = os.path.join(ARTWORK_DIR, song.uuid)
    assert os.path.isdir(art_dir)

    async with _TestingSession() as db:
        await crud.delete_song(db, song.uuid)

    assert not os.path.exists(art_dir)


async def test_deleting_a_song_keeps_art_another_song_still_uses(test_client):
    song = await _song(None, ".mp3", "green")
    sharer = await _song(None, ".mp3", None)
    async with _TestingSession() as db:
        row = await crud.get_song(db, sharer.uuid)
        row.artwork_thumb = song.artwork_thumb
        row.artwork_full = song.artwork_full
        await db.commit()

    async with _TestingSession() as db:
        await crud.delete_song(db, song.uuid)

    assert os.path.exists(song.artwork_full)
    shutil.rmtree(os.path.join(ARTWORK_DIR, song.uuid), ignore_errors=True)


@pytest.mark.parametrize(
    "art_url,expected",
    [
        ("https://is1-ssl.mzstatic.com/image/a/100x100bb.jpg", 302),
        ("https://evil.example.com/a/100x100bb.jpg", 404),
        ("https://mzstatic.com.evil.example.com/a/100x100bb.jpg", 404),
        ("http://is1-ssl.mzstatic.com/image/a/100x100bb.jpg", 404),
    ],
)
async def test_the_art_route_redirects_only_to_itunes_art(
    test_client, art_url, expected
):
    song = await _song(None, ".mp3", None, {**PROPS, "artworkUrl100": art_url})

    resp = await test_client.get(
        song_artwork_path(song.uuid, "thumb"), follow_redirects=False
    )

    assert resp.status_code == expected


async def test_put_properties_refuses_an_unsafe_artwork_url(
    test_client, regular_user, web
):
    song = await _song(regular_user.id, ".mp3", None)
    cookies = await login(test_client, regular_user)

    resp = await test_client.put(
        PROPERTIES,
        json={
            "song_id": song.uuid,
            "properties": {**PROPS, "artworkUrl100": "https://192.168.0.1/a.jpg"},
        },
        cookies=cookies,
    )

    assert resp.status_code == 422
    assert web.requested == []


async def test_put_properties_caches_and_embeds_the_art_safely(
    test_client, regular_user, web
):
    url = "https://art.example.com/tag/100x100bb.jpg"
    web.pages[url] = (200, {}, _jpeg("red"))
    song = await _song(regular_user.id, ".mp3", None)
    cookies = await login(test_client, regular_user)

    resp = await test_client.put(
        PROPERTIES,
        json={"song_id": song.uuid, "properties": {**PROPS, "artworkUrl100": url}},
        cookies=cookies,
    )

    assert resp.status_code == 200
    after = await _get(song.uuid)
    assert _color_of(open(after.artwork_full, "rb").read()) == "red"
    mime, data = _embedded(after.file_path)
    assert mime == "image/jpeg"
    assert _color_of(data) == "red"
    assert web.requested == [url]


@pytest.mark.parametrize("reachable", [True, False])
async def test_put_properties_names_new_art_only_once_it_is_stored(
    test_client, admin_user, web, reachable
):
    old = "https://art.example.com/old/100x100bb.jpg"
    new = "https://art.example.com/new/100x100bb.jpg"
    web.pages[old] = (200, {}, _jpeg("green"))
    web.pages[new] = (200, {}, _jpeg("red")) if reachable else (404, {}, b"")
    song = await _song(admin_user.id, ".mp3", None)
    cookies = await login(test_client, admin_user)

    for url in (old, new):
        resp = await test_client.put(
            PROPERTIES,
            json={"song_id": song.uuid, "properties": {**PROPS, "artworkUrl100": url}},
            cookies=cookies,
        )
        assert resp.status_code == 200

    after = await _get(song.uuid)
    assert after.properties["artworkUrl100"] == (new if reachable else old)
    stored = _color_of(open(after.artwork_full, "rb").read())
    assert stored == ("red" if reachable else "green")


# --- the editor's eligibility badge counts the caller's draft ---

_SPARSE = {
    **PROPS,
    "primaryGenreName": "",
    "collectionName": "",
    "artworkUrl100": "",
}


async def _eligibility(test_client, cookies, song_id: str):
    return await test_client.get(f"{PROPERTIES}/{song_id}/eligible", cookies=cookies)


async def test_eligibility_counts_the_draft_fields_album_and_artwork(
    test_client, admin_user
):
    song = await _song(admin_user.id, color=None, properties=_SPARSE)
    art_from = await _song(admin_user.id, color="red")
    cookies = await login(test_client, admin_user)

    resp = await _eligibility(test_client, cookies, song.uuid)
    assert resp.json() == {
        "eligible": False,
        "missing_fields": ["collectionName", "primaryGenreName", "artwork"],
    }

    resp = await test_client.put(
        edit_draft_path(song.uuid),
        json={
            **PARAMS,
            "properties_overrides": {"primaryGenreName": "Rock"},
            "album": {"name": "New Album", "artist": "Artist"},
            "artwork": {"source": "song", "value": art_from.uuid},
        },
        cookies=cookies,
    )
    assert resp.status_code == 204

    resp = await _eligibility(test_client, cookies, song.uuid)
    assert resp.json() == {"eligible": True, "missing_fields": []}
    # The saved song is unchanged: publishing still goes by it.
    assert (await _get(song.uuid)).properties["primaryGenreName"] == ""


async def test_eligibility_ignores_another_users_draft(
    test_client, admin_user, other_user
):
    song = await _song(None, color=None, properties=_SPARSE)
    cookies = await login(test_client, other_user)
    resp = await test_client.put(
        edit_draft_path(song.uuid),
        json={**PARAMS, "properties_overrides": {"primaryGenreName": "Rock"}},
        cookies=cookies,
    )
    assert resp.status_code == 204

    admin_cookies = await login(test_client, admin_user)
    resp = await _eligibility(test_client, admin_cookies, song.uuid)
    assert "primaryGenreName" in resp.json()["missing_fields"]

    resp = await _eligibility(test_client, cookies, song.uuid)
    assert "primaryGenreName" not in resp.json()["missing_fields"]


async def test_eligibility_of_another_users_private_song_is_not_found(
    test_client, admin_user, other_user
):
    song = await _song(other_user.id, color=None, properties=_SPARSE)
    cookies = await login(test_client, admin_user)
    resp = await _eligibility(test_client, cookies, song.uuid)
    assert resp.status_code == 404


async def test_eligibility_ignores_an_api_art_url_override_as_a_save_does(
    test_client, admin_user
):
    song = await _song(admin_user.id, color=None, properties=_SPARSE)
    cookies = await login(test_client, admin_user)
    other = await _song(admin_user.id, color="red")
    resp = await test_client.put(
        edit_draft_path(song.uuid),
        json={
            **PARAMS,
            "properties_overrides": {
                "artworkUrl100": song_artwork_path(other.uuid, "thumb")
            },
        },
        cookies=cookies,
    )
    assert resp.status_code == 204

    resp = await _eligibility(test_client, cookies, song.uuid)
    assert "artwork" in resp.json()["missing_fields"]
