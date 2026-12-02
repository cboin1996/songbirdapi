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
