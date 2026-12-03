"""Album and playlist share links: who can make one, what it shows, and what
can be fetched through it (anonymously)."""

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import AsyncClient
from songbirdapi import crud
from songbirdapi.models import Role, Song, User
from songbirdapi.routes import (
    AUTH_LOGIN,
    PROPERTIES,
    SONGS_LIBRARY,
    playlist_path,
    playlist_songs_bulk_path,
    PLAYLISTS,
    share_album_path,
    share_download_path,
    share_info_path,
    share_playlist_path,
    share_song_artwork_path,
    share_song_download_path,
    share_song_path,
)
from songbirdapi.security import hash_password

from .conftest import _TestingSession

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.fixture(autouse=True)
def fake_taggers(monkeypatch):
    from songbirdapi.routers import properties

    for name in (
        "mp3ID3Tagger",
        "m4a_tagger",
        "mp3ID3TaggerNoArtwork",
        "m4aID3TaggerNoArtwork",
    ):
        monkeypatch.setattr(properties.itunes, name, lambda *a, **k: True)


async def _user(prefix: str) -> User:
    async with _TestingSession() as db:
        user = User(
            id=str(uuid.uuid4()),
            username=f"{prefix}_{uuid.uuid4().hex[:6]}",
            email=f"{prefix}_{uuid.uuid4().hex[:6]}@test.com",
            hashed_password=await hash_password("testpass123"),
            role=Role.user,
        )
        await crud.create_user(db, user)
    return user


@pytest_asyncio.fixture
async def owner(test_client):
    user = await _user("sharer")
    yield user
    async with _TestingSession() as db:
        await crud.delete_user(db, user.id)


@pytest_asyncio.fixture
async def stranger(test_client):
    user = await _user("stranger")
    yield user
    async with _TestingSession() as db:
        await crud.delete_user(db, user.id)


@pytest_asyncio.fixture
async def songs(owner):
    """Songs in the owner's library, with a real file; private until published."""
    made: list[Song] = []

    async def make(ext: str = ".m4a") -> Song:
        suffix = uuid.uuid4().hex
        path = f"/tmp/share-{suffix}{ext}"
        with open(path, "wb") as f:
            f.write(b"audio-" + suffix.encode())
        async with _TestingSession() as db:
            song = Song(
                uuid=str(uuid.uuid4()),
                url=f"https://example.com/{suffix}",
                file_path=path,
                owner_id=owner.id,
                # Explicit, so "the oldest" duplicate is the one made first.
                created_at=datetime.now(timezone.utc),
            )
            await crud.insert_song(db, song)
            await crud.add_to_library(db, owner.id, song.uuid)
        made.append(song)
        return song

    yield make
    async with _TestingSession() as db:
        for song in made:
            if await crud.get_song(db, song.uuid):
                await crud.delete_song(db, song.uuid)
    for song in made:
        if os.path.exists(song.file_path):
            os.remove(song.file_path)


async def login(client: AsyncClient, user) -> dict:
    resp = await client.post(
        AUTH_LOGIN, json={"username": user.username, "password": "testpass123"}
    )
    return dict(resp.cookies)


def props(**over) -> dict:
    base = {
        "trackName": "Track",
        "artistName": "Artist",
        "collectionName": "Album",
        "artworkUrl100": "",
        "primaryGenreName": "Pop",
        "trackNumber": 1,
        "trackCount": 10,
        "collectionId": "",
        "discNumber": 1,
        "discCount": 1,
        "releaseDate": "2020",
        "releaseDateKey": "releaseDate",
    }
    base.update(over)
    return base


async def tag(client, cookies, song, **over):
    resp = await client.put(
        PROPERTIES,
        json={"song_id": song.uuid, "properties": props(**over)},
        cookies=cookies,
    )
    assert resp.status_code == 200, resp.text


async def publish(song_id: str) -> None:
    async with _TestingSession() as db:
        await crud.publish_song(db, song_id)


async def album_of(client, cookies, song) -> str:
    resp = await client.get(SONGS_LIBRARY, cookies=cookies)
    return {r["uuid"]: r for r in resp.json()}[song.uuid]["album_id"]


async def make_playlist(client, cookies, song_ids) -> str:
    resp = await client.post(PLAYLISTS, json={"name": "Mix"}, cookies=cookies)
    assert resp.status_code in (200, 201), resp.text
    pid = resp.json()["id"]
    resp = await client.post(
        playlist_songs_bulk_path(pid), json={"song_uuids": song_ids}, cookies=cookies
    )
    assert resp.status_code in (200, 201, 204), resp.text
    return pid


async def share(client, cookies, path) -> dict:
    resp = await client.post(path, cookies=cookies)
    assert resp.status_code == 200, resp.text
    return resp.json()


def signed_out(client) -> None:
    """Drop the session cookie a login left on the client: the next call is anonymous."""
    client.cookies.clear()


async def info(client, token) -> dict:
    signed_out(client)
    resp = await client.get(share_info_path(token))
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- song links are unchanged --------------------------------------------------------


async def test_a_song_link_still_works(test_client, owner, songs):
    cookies = await login(test_client, owner)
    s = await songs()
    await tag(test_client, cookies, s, trackName="Solo")
    link = await share(test_client, cookies, share_song_path(s.uuid))
    body = await info(test_client, link["token"])
    assert body["kind"] == "song"
    assert body["song_id"] == s.uuid
    assert body["properties"]["trackName"] == "Solo"
    resp = await test_client.get(share_download_path(link["token"]))
    assert resp.status_code == 200
    # Seven days for a song.
    expires = datetime.fromisoformat(link["expires_at"])
    assert (
        timedelta(days=6, hours=23)
        < expires - datetime.now(timezone.utc)
        <= timedelta(days=7)
    )


# --- who can share ---------------------------------------------------------------------


async def test_only_the_owner_can_share_a_playlist(test_client, owner, stranger, songs):
    cookies = await login(test_client, owner)
    s = await songs()
    await publish(s.uuid)
    pid = await make_playlist(test_client, cookies, [s.uuid])
    other = await login(test_client, stranger)
    resp = await test_client.post(share_playlist_path(pid), cookies=other)
    assert resp.status_code == 404
    link = await share(test_client, cookies, share_playlist_path(pid))
    # A day for a collection.
    expires = datetime.fromisoformat(link["expires_at"])
    assert (
        timedelta(hours=23) < expires - datetime.now(timezone.utc) <= timedelta(days=1)
    )


async def test_an_album_is_shared_by_anyone_who_can_see_it(
    test_client, owner, stranger, songs
):
    cookies = await login(test_client, owner)
    s = await songs()
    await tag(test_client, cookies, s, collectionName=f"Priv {uuid.uuid4().hex[:6]}")
    album_id = await album_of(test_client, cookies, s)
    other = await login(test_client, stranger)
    assert (
        await test_client.post(share_album_path(album_id), cookies=other)
    ).status_code == 404
    await publish(s.uuid)
    assert (
        await test_client.post(share_album_path(album_id), cookies=other)
    ).status_code == 200
    assert (
        await test_client.post(share_album_path("nope"), cookies=other)
    ).status_code == 404
    signed_out(test_client)
    assert (await test_client.post(share_album_path(album_id))).status_code == 401


# --- what a link shows -------------------------------------------------------------------


async def test_a_playlist_link_is_live_and_leaves_private_songs_out(
    test_client, owner, songs
):
    cookies = await login(test_client, owner)
    a, private, b, c = await songs(), await songs(), await songs(), await songs()
    for s, name in ((a, "A"), (private, "Mine"), (b, "B"), (c, "C")):
        await tag(test_client, cookies, s, trackName=name)
    for s in (a, b, c):
        await publish(s.uuid)
    pid = await make_playlist(test_client, cookies, [a.uuid, private.uuid, b.uuid])
    token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]

    body = await info(test_client, token)
    assert body["kind"] == "playlist"
    assert body["name"] == "Mix"
    assert [s["song_id"] for s in body["songs"]] == [a.uuid, b.uuid]
    assert body["songs"][0]["properties"]["trackName"] == "A"

    # Edits show: the link reads the playlist when opened.
    await test_client.post(
        playlist_songs_bulk_path(pid), json={"song_uuids": [c.uuid]}, cookies=cookies
    )
    assert [s["song_id"] for s in (await info(test_client, token))["songs"]] == [
        a.uuid,
        b.uuid,
        c.uuid,
    ]


async def test_an_album_link_lists_every_public_song_once_and_no_private_edit(
    test_client, owner, stranger, songs
):
    cookies = await login(test_client, owner)
    name = f"Whole {uuid.uuid4().hex[:6]}"
    one, two, two_again, mine = (
        await songs(),
        await songs(),
        await songs(),
        await songs(),
    )
    await tag(test_client, cookies, one, collectionName=name, trackName="One")
    await tag(
        test_client, cookies, two, collectionName=name, trackName="Two", trackNumber=2
    )
    await tag(
        test_client,
        cookies,
        two_again,
        collectionName=name,
        trackName="two",
        trackNumber=2,
    )
    await tag(
        test_client, cookies, mine, collectionName=name, trackName="Mine", trackNumber=3
    )
    for s in (one, two, two_again):
        await publish(s.uuid)
    album_id = await album_of(test_client, cookies, one)

    # Shared by someone with none of it in their library: still the whole album.
    other = await login(test_client, stranger)
    token = (await share(test_client, other, share_album_path(album_id)))["token"]
    body = await info(test_client, token)
    assert body["kind"] == "album"
    assert body["name"] == name
    assert body["artist"] == "Artist"
    assert [s["song_id"] for s in body["songs"]] == [one.uuid, two.uuid]
    # Only the listed songs download: not the collapsed duplicate, not the private one.
    signed_out(test_client)
    assert (
        await test_client.get(share_song_download_path(token, two.uuid))
    ).status_code == 200
    for hidden in (two_again, mine):
        assert (
            await test_client.get(share_song_download_path(token, hidden.uuid))
        ).status_code == 404
    assert (
        await test_client.get(share_song_artwork_path(token, mine.uuid))
    ).status_code == 404


async def test_nothing_public_makes_no_link(test_client, owner, songs):
    cookies = await login(test_client, owner)
    private = await songs()
    await tag(test_client, cookies, private, trackName="Mine")
    pid = await make_playlist(test_client, cookies, [private.uuid])
    resp = await test_client.post(share_playlist_path(pid), cookies=cookies)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "nothing public to share"


async def test_a_link_says_which_songs_have_stored_art(test_client, owner, songs):
    cookies = await login(test_client, owner)
    s = await songs()
    await tag(test_client, cookies, s, trackName="A")
    await publish(s.uuid)
    pid = await make_playlist(test_client, cookies, [s.uuid])
    token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]
    assert (await info(test_client, token))["songs"][0]["artwork_cached"] is False
    song_token = (await share(test_client, cookies, share_song_path(s.uuid)))["token"]
    assert (await info(test_client, song_token))["artwork_cached"] is False

    async with _TestingSession() as db:
        (await crud.get_song(db, s.uuid)).artwork_thumb = "/nowhere/thumb.jpg"
        await db.commit()
    assert (await info(test_client, token))["songs"][0]["artwork_cached"] is True
    assert (await info(test_client, song_token))["artwork_cached"] is True


async def test_a_deleted_or_emptied_collection_is_gone(test_client, owner, songs):
    cookies = await login(test_client, owner)
    a = await songs()
    await tag(test_client, cookies, a, trackName="A")
    await publish(a.uuid)
    pid = await make_playlist(test_client, cookies, [a.uuid])
    token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]

    # No public songs left: gone.
    await test_client.delete(f"{playlist_path(pid)}/songs/{a.uuid}", cookies=cookies)
    assert (await test_client.get(share_info_path(token))).status_code == 410
    # Deleted: the link went with it.
    await test_client.delete(playlist_path(pid), cookies=cookies)
    assert (await test_client.get(share_info_path(token))).status_code == 404


async def test_an_expired_collection_link_is_gone(test_client, owner, songs):
    from songbirdapi.models import SongShareToken
    from sqlalchemy import update

    cookies = await login(test_client, owner)
    a = await songs()
    await tag(test_client, cookies, a, trackName="A")
    await publish(a.uuid)
    pid = await make_playlist(test_client, cookies, [a.uuid])
    token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]
    async with _TestingSession() as db:
        await db.execute(
            update(SongShareToken)
            .where(SongShareToken.token == token)
            .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
        await db.commit()
    assert (await test_client.get(share_info_path(token))).status_code == 410
    assert (
        await test_client.get(share_song_download_path(token, a.uuid))
    ).status_code == 410


# --- per-song routes through a collection link -------------------------------------------


async def test_songs_download_anonymously_through_a_collection_link_only_if_in_it(
    test_client, owner, songs
):
    cookies = await login(test_client, owner)
    a, outside = await songs(".m4a"), await songs()
    await tag(test_client, cookies, a, trackName="Yes/No", artistName="Band")
    await tag(test_client, cookies, outside, trackName="Out")
    for s in (a, outside):
        await publish(s.uuid)
    pid = await make_playlist(test_client, cookies, [a.uuid])
    token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]

    signed_out(test_client)
    resp = await test_client.get(share_song_download_path(token, a.uuid))
    assert resp.status_code == 200
    assert resp.content.startswith(b"audio-")
    # The real file's extension, not a hard-coded .mp3.
    assert 'filename="Yes-No - Band.m4a"' in resp.headers["content-disposition"]

    assert (
        await test_client.get(share_song_download_path(token, outside.uuid))
    ).status_code == 404
    assert (
        await test_client.get(share_song_artwork_path(token, outside.uuid))
    ).status_code == 404


async def test_song_and_collection_routes_reject_each_others_links(
    test_client, owner, songs
):
    cookies = await login(test_client, owner)
    a = await songs()
    await tag(test_client, cookies, a, trackName="A")
    await publish(a.uuid)
    pid = await make_playlist(test_client, cookies, [a.uuid])
    collection = (await share(test_client, cookies, share_playlist_path(pid)))["token"]
    song = (await share(test_client, cookies, share_song_path(a.uuid)))["token"]

    assert (await test_client.get(share_download_path(collection))).status_code == 404
    assert (
        await test_client.get(share_song_download_path(song, a.uuid))
    ).status_code == 404


# --- the zip -----------------------------------------------------------------------------


async def _zip_entries(resp) -> dict[str, bytes]:
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
        infos = z.infolist()
        assert all(i.compress_type == zipfile.ZIP_STORED for i in infos)
        return {i.filename: z.read(i) for i in infos}


async def test_the_zip_names_entries_safely_with_real_extensions(
    test_client, owner, songs
):
    from songbirdapi.routes import share_zip_path

    cookies = await login(test_client, owner)
    evil, same_a, same_b, mp3 = (
        await songs(".m4a"),
        await songs(".m4a"),
        await songs(".m4a"),
        await songs(".mp3"),
    )
    await tag(test_client, cookies, evil, trackName="../evil", artistName="x/y")
    await tag(test_client, cookies, same_a, trackName="Same", artistName="Band")
    await tag(test_client, cookies, same_b, trackName="Same", artistName="Band")
    await tag(test_client, cookies, mp3, trackName="A" * 300, artistName="Band")
    for s in (evil, same_a, same_b, mp3):
        await publish(s.uuid)
    pid = await make_playlist(
        test_client, cookies, [evil.uuid, same_a.uuid, same_b.uuid, mp3.uuid]
    )
    token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]

    signed_out(test_client)
    resp = await test_client.get(share_zip_path(token))
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/zip"
    assert 'filename="Mix.zip"' in resp.headers["content-disposition"]
    entries = await _zip_entries(resp)
    names = list(entries)
    assert names[:3] == [
        "01 - .-evil - x-y.m4a",
        "02 - Same - Band.m4a",
        "03 - Same - Band.m4a",  # the track number keeps same-name tracks apart
    ]
    assert names[3].startswith("04 - AAAA") and names[3].endswith(".mp3")
    assert len(names[3]) == 120
    assert entries["02 - Same - Band.m4a"].startswith(b"audio-")


async def test_entry_names_are_capped_and_stay_apart_by_number():
    from songbirdapi.share_zip import entry_names

    long = {"trackName": "B" * 300, "artistName": "Band"}
    names = entry_names([(long, "/a.m4a"), (long, "/b.M4A"), ({}, "/c")])
    assert [len(n) for n in names[:2]] == [120, 120]
    assert len(set(n.lower() for n in names)) == 3
    assert names[1].endswith(".m4a")
    assert names[2] == "03 - song.mp3"


async def test_a_vanished_file_is_skipped(test_client, owner, songs):
    from songbirdapi.routes import share_zip_path

    cookies = await login(test_client, owner)
    a, gone = await songs(), await songs()
    await tag(test_client, cookies, a, trackName="Here")
    await tag(test_client, cookies, gone, trackName="Gone", trackNumber=2)
    for s in (a, gone):
        await publish(s.uuid)
    pid = await make_playlist(test_client, cookies, [a.uuid, gone.uuid])
    token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]
    os.remove(gone.file_path)

    signed_out(test_client)
    resp = await test_client.get(share_zip_path(token))
    assert resp.status_code == 200
    assert list(await _zip_entries(resp)) == ["01 - Here - Artist.m4a"]


async def test_over_2_gb_is_refused_with_413(test_client, owner, songs):
    from songbirdapi.routes import share_zip_check_path, share_zip_path

    cookies = await login(test_client, owner)
    big = await songs()
    with open(big.file_path, "r+b") as f:
        f.truncate(2 * 1024**3 + 1)  # sparse: no real disk used
    await tag(test_client, cookies, big, trackName="Huge")
    await publish(big.uuid)
    pid = await make_playlist(test_client, cookies, [big.uuid])
    token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]

    signed_out(test_client)
    assert (await test_client.get(share_zip_path(token))).status_code == 413
    assert (await test_client.get(share_zip_check_path(token))).status_code == 413


async def test_a_fourth_zip_at_once_gets_429(test_client, owner, songs):
    from songbirdapi import share_zip
    from songbirdapi.routes import share_zip_check_path, share_zip_path

    cookies = await login(test_client, owner)
    a = await songs()
    await tag(test_client, cookies, a, trackName="A")
    await publish(a.uuid)
    pid = await make_playlist(test_client, cookies, [a.uuid])
    token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]
    signed_out(test_client)
    assert (await test_client.get(share_zip_check_path(token))).status_code == 204

    held = [share_zip.try_acquire() for _ in range(3)]
    try:
        assert all(held)
        resp = await test_client.get(share_zip_path(token))
        assert resp.status_code == 429
        assert resp.json()["detail"] == "busy, try again in a minute"
        assert (await test_client.get(share_zip_check_path(token))).status_code == 429
        # A browser that followed the link is sent back to the page, with why.
        page = await test_client.get(
            share_zip_path(token), headers={"accept": "text/html,*/*"}
        )
        assert page.status_code == 429
        assert page.headers["content-type"].startswith("text/html")
        assert f'content="0;url=/share/{token}?zip=busy"' in page.text
    finally:
        for ok in held:
            if ok:
                share_zip.release()
    # A finished zip gives its slot back.
    assert (await test_client.get(share_zip_path(token))).status_code == 200
    assert (await test_client.get(share_zip_path(token))).status_code == 200
    assert share_zip.in_use() == 0


async def _raw_get(path: str, receive, send) -> None:
    """One GET straight into the app, so a test controls when the visitor
    goes away and how fast it reads."""
    from songbirdapi.server import app

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 1),
        "server": ("test", 443),
    }
    await app(scope, receive, send)


async def _zip_token(test_client, owner, songs) -> str:
    from songbirdapi.routes import share_playlist_path

    cookies = await login(test_client, owner)
    a = await songs()
    await tag(test_client, cookies, a, trackName="A")
    await publish(a.uuid)
    pid = await make_playlist(test_client, cookies, [a.uuid])
    token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]
    signed_out(test_client)
    return token


async def test_a_visitor_leaving_before_the_first_byte_gives_the_slot_back(
    test_client, owner, songs
):
    import anyio

    from songbirdapi import share_zip
    from songbirdapi.routes import share_zip_path

    token = await _zip_token(test_client, owner, songs)

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        await anyio.sleep(1)  # the visitor is gone before the headers are out

    try:
        with anyio.fail_after(5):
            await _raw_get(share_zip_path(token), receive, send)
        assert share_zip.in_use() == 0
    finally:
        while share_zip.in_use():
            share_zip.release()


async def test_a_visitor_that_stops_reading_gives_the_slot_back(
    test_client, owner, songs, monkeypatch
):
    import anyio

    from songbirdapi import share_zip
    from songbirdapi.routes import share_zip_path

    token = await _zip_token(test_client, owner, songs)
    monkeypatch.setattr(share_zip, "SEND_STALL_S", 0.2)
    sent: list[dict] = []

    async def receive():
        await anyio.sleep_forever()  # never disconnects

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body":
            await anyio.sleep_forever()  # and never reads

    try:
        with anyio.fail_after(5):
            await _raw_get(share_zip_path(token), receive, send)
        assert sent[0]["type"] == "http.response.start"
        assert (b"x-accel-buffering", b"no") in sent[0]["headers"]
        assert share_zip.in_use() == 0
    finally:
        while share_zip.in_use():
            share_zip.release()


async def test_a_song_link_has_no_zip(test_client, owner, songs):
    from songbirdapi.routes import share_zip_path

    cookies = await login(test_client, owner)
    a = await songs()
    await tag(test_client, cookies, a, trackName="A")
    token = (await share(test_client, cookies, share_song_path(a.uuid)))["token"]
    signed_out(test_client)
    assert (await test_client.get(share_zip_path(token))).status_code == 404


# --- signed-in visitors ------------------------------------------------------------------


async def _library_ids(client, cookies) -> set[str]:
    resp = await client.get(SONGS_LIBRARY, cookies=cookies)
    return {r["uuid"] for r in resp.json()}


async def test_add_to_library_from_a_link_adds_its_public_songs_only(
    test_client, owner, stranger, songs
):
    from songbirdapi.routes import share_library_path

    cookies = await login(test_client, owner)
    pub, priv = await songs(), await songs()
    await tag(test_client, cookies, pub, trackName="Pub", collectionName="Shared LP")
    await tag(
        test_client,
        cookies,
        priv,
        trackName="Priv",
        trackNumber=2,
        collectionName="Shared LP",
    )
    await publish(pub.uuid)
    album_id = await album_of(test_client, cookies, pub)
    token = (await share(test_client, cookies, share_album_path(album_id)))["token"]

    signed_out(test_client)
    assert (await test_client.post(share_library_path(token))).status_code == 401

    visitor = await login(test_client, stranger)
    resp = await test_client.post(share_library_path(token), cookies=visitor)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"added": 1}
    assert await _library_ids(test_client, visitor) == {pub.uuid}
    # Again: nothing new.
    resp = await test_client.post(share_library_path(token), cookies=visitor)
    assert resp.json() == {"added": 0}


async def test_save_as_my_playlist_copies_order_name_and_library(
    test_client, owner, stranger, songs
):
    from songbirdapi.routes import playlist_songs_path, share_save_playlist_path

    cookies = await login(test_client, owner)
    a, b, c, priv = await songs(), await songs(), await songs(), await songs()
    for i, s in enumerate((a, b, c, priv), start=1):
        await tag(test_client, cookies, s, trackName=f"T{i}", trackNumber=i)
    for s in (a, b, c):
        await publish(s.uuid)
    pid = await make_playlist(test_client, cookies, [c.uuid, priv.uuid, a.uuid, b.uuid])
    token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]

    visitor = await login(test_client, stranger)
    names = []
    for _ in range(3):
        resp = await test_client.post(share_save_playlist_path(token), cookies=visitor)
        assert resp.status_code == 200, resp.text
        names.append(resp.json()["name"])
        mine = resp.json()["id"]
        order = await test_client.get(playlist_songs_path(mine), cookies=visitor)
        assert [s["uuid"] for s in order.json()] == [c.uuid, a.uuid, b.uuid]
    # The owner's own name, then numbered copies on a clash.
    assert names == ["Mix", "Mix (2)", "Mix (3)"]
    assert await _library_ids(test_client, visitor) == {a.uuid, b.uuid, c.uuid}


async def test_save_as_my_playlist_is_for_playlist_links_and_signed_in(
    test_client, owner, stranger, songs
):
    from songbirdapi.routes import share_save_playlist_path

    cookies = await login(test_client, owner)
    a = await songs()
    await tag(test_client, cookies, a, trackName="A")
    await publish(a.uuid)
    album_token = (
        await share(
            test_client,
            cookies,
            share_album_path(await album_of(test_client, cookies, a)),
        )
    )["token"]
    pid = await make_playlist(test_client, cookies, [a.uuid])
    pl_token = (await share(test_client, cookies, share_playlist_path(pid)))["token"]

    signed_out(test_client)
    assert (
        await test_client.post(share_save_playlist_path(pl_token))
    ).status_code == 401
    visitor = await login(test_client, stranger)
    resp = await test_client.post(
        share_save_playlist_path(album_token), cookies=visitor
    )
    assert resp.status_code == 404


async def test_bulk_add_after_a_single_song_appends_in_order(test_client, owner, songs):
    """Position 0 is a real position: the next songs go after it, not beside it."""
    from songbirdapi.routes import playlist_songs_path

    cookies = await login(test_client, owner)
    a, b, c = await songs(), await songs(), await songs()
    pid = await make_playlist(test_client, cookies, [a.uuid])
    resp = await test_client.post(
        playlist_songs_bulk_path(pid),
        json={"song_uuids": [b.uuid, c.uuid]},
        cookies=cookies,
    )
    assert resp.status_code in (200, 201, 204)
    async with _TestingSession() as db:
        from sqlalchemy import select
        from songbirdapi.models import PlaylistSong

        rows = (
            await db.execute(
                select(PlaylistSong.song_uuid, PlaylistSong.position)
                .where(PlaylistSong.playlist_id == pid)
                .order_by(PlaylistSong.position)
            )
        ).all()
    assert [tuple(r) for r in rows] == [(a.uuid, 0), (b.uuid, 1), (c.uuid, 2)]
    order = await test_client.get(playlist_songs_path(pid), cookies=cookies)
    assert [s["uuid"] for s in order.json()] == [a.uuid, b.uuid, c.uuid]
