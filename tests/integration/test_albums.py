"""Albums: which album the server puts a song on, and when an album goes away.

Songs are tagged through PUT /properties (the taggers are faked: these tests
are about the database, not the file) and read back through the library.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from songbirdapi import crud
from songbirdapi.models import Album, Role, Song, User
from songbirdapi.routes import (
    ALBUMS,
    AUTH_LOGIN,
    PROPERTIES,
    SONGS_LIBRARY,
    download_path,
    edit_job_path,
    edit_song_path,
    library_song_path,
)
from songbirdapi.security import hash_password

from .conftest import _TestingSession

pytestmark = pytest.mark.asyncio(loop_scope="session")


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
        "releaseDate": "2020-01-01",
        "releaseDateKey": "2020-01-01",
    }
    base.update(over)
    return base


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


@pytest_asyncio.fixture
async def listener(test_client):
    async with _TestingSession() as db:
        user = User(
            id=str(uuid.uuid4()),
            username=f"albums_{uuid.uuid4().hex[:6]}",
            email=f"albums_{uuid.uuid4().hex[:6]}@test.com",
            hashed_password=await hash_password("testpass123"),
            role=Role.user,
        )
        await crud.create_user(db, user)
    yield user
    async with _TestingSession() as db:
        await crud.delete_user(db, user.id)


@pytest_asyncio.fixture
async def songs(listener):
    """Factory for songs owned by the listener and in their library."""
    made: list[Song] = []

    async def make() -> Song:
        suffix = uuid.uuid4().hex
        path = f"/tmp/albums-{suffix}.mp3"
        open(path, "wb").close()
        async with _TestingSession() as db:
            song = Song(
                uuid=str(uuid.uuid4()),
                url=f"https://example.com/{suffix}",
                file_path=path,
                owner_id=listener.id,
            )
            await crud.insert_song(db, song)
            await crud.add_to_library(db, listener.id, song.uuid)
        made.append(song)
        return song

    yield make
    async with _TestingSession() as db:
        for song in made:
            await crud.delete_song(db, song.uuid)
    for song in made:
        if os.path.exists(song.file_path):
            os.remove(song.file_path)


async def login(client: AsyncClient, user) -> dict:
    resp = await client.post(
        AUTH_LOGIN, json={"username": user.username, "password": "testpass123"}
    )
    return dict(resp.cookies)


async def tag(client, cookies, song, **over):
    resp = await client.put(
        PROPERTIES,
        json={"song_id": song.uuid, "properties": props(**over)},
        cookies=cookies,
    )
    assert resp.status_code == 200, resp.text


async def library(client, cookies) -> dict[str, dict]:
    resp = await client.get(SONGS_LIBRARY, cookies=cookies)
    assert resp.status_code == 200
    return {row["uuid"]: row for row in resp.json()}


async def album_exists(album_id: str) -> bool:
    async with _TestingSession() as db:
        row = await db.execute(select(Album.id).where(Album.id == album_id))
        return row.scalar_one_or_none() is not None


# --- matching -----------------------------------------------------------------


async def test_same_itunes_id_is_one_album_whatever_the_name_says(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    await tag(
        test_client, cookies, a, collectionName="Abbey Road", collectionId="401186200"
    )
    await tag(
        test_client,
        cookies,
        b,
        collectionName="Abbey Road (Remastered)",
        collectionId="401186200",
    )
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album_id"] is not None
    assert lib[a.uuid]["album_id"] == lib[b.uuid]["album_id"]
    assert lib[a.uuid]["album"]["name"] == "Abbey Road"
    assert lib[a.uuid]["album"]["track_count"] == 10


async def test_empty_and_zero_ids_are_not_provider_ids(test_client, listener, songs):
    cookies = await login(test_client, listener)
    a, b, c = await songs(), await songs(), await songs()
    name = f"Bootleg {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, a, collectionName=name, collectionId="")
    await tag(test_client, cookies, b, collectionName=name, collectionId="0")
    await tag(test_client, cookies, c, collectionName=name, collectionId="98765")
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album_id"] == lib[b.uuid]["album_id"]
    assert lib[a.uuid]["album_id"] != lib[c.uuid]["album_id"]
    assert lib[a.uuid]["album"]["track_count"] is None


async def test_name_and_artist_match_ignores_case_and_spaces(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    name = f"Home Tapes {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, a, collectionName=name, artistName="The Band")
    await tag(
        test_client,
        cookies,
        b,
        collectionName=f"  {name.upper()} ",
        artistName="the band ",
    )
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album_id"] == lib[b.uuid]["album_id"]
    assert lib[a.uuid]["album"]["name"] == name
    assert lib[a.uuid]["album"]["artist"] == "The Band"


async def test_featured_artists_stay_on_the_album(test_client, listener, songs):
    cookies = await login(test_client, listener)
    a, b, c, d = await songs(), await songs(), await songs(), await songs()
    name = f"Collab {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, a, collectionName=name, artistName="Drake")
    await tag(
        test_client, cookies, b, collectionName=name, artistName="Drake feat. Rihanna"
    )
    await tag(
        test_client, cookies, c, collectionName=name, artistName="Drake (ft. Future)"
    )
    await tag(
        test_client,
        cookies,
        d,
        collectionName=name,
        artistName="Drake Featuring Wizkid",
    )
    lib = await library(test_client, cookies)
    ids = {lib[s.uuid]["album_id"] for s in (a, b, c, d)}
    assert len(ids) == 1
    assert lib[a.uuid]["album"]["artist"] == "Drake"


async def test_a_name_ending_in_ft_letters_is_not_a_feature(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a = await songs()
    await tag(
        test_client,
        cookies,
        a,
        collectionName=f"Discovery {uuid.uuid4().hex[:6]}",
        artistName="Daft Punk",
    )
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album"]["artist"] == "Daft Punk"


async def test_album_artist_tag_wins_over_track_artist(test_client, listener, songs):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    name = f"Compilation {uuid.uuid4().hex[:6]}"
    await tag(
        test_client,
        cookies,
        a,
        collectionName=name,
        artistName="One",
        collectionArtistName="Various Artists",
    )
    await tag(
        test_client,
        cookies,
        b,
        collectionName=name,
        artistName="Two",
        collectionArtistName="Various Artists",
    )
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album_id"] == lib[b.uuid]["album_id"]
    assert lib[a.uuid]["album"]["artist"] == "Various Artists"


async def test_no_album_name_means_no_album(test_client, listener, songs):
    cookies = await login(test_client, listener)
    a = await songs()
    await tag(test_client, cookies, a, collectionName="", collectionId="")
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album_id"] is None
    assert lib[a.uuid]["album"] is None


async def test_concurrent_tags_of_a_new_album_make_one_album(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    batch = [await songs() for _ in range(5)]
    album_id = str(1_000_000 + int(uuid.uuid4().int % 1_000_000))
    await asyncio.gather(
        *(tag(test_client, cookies, s, collectionId=album_id) for s in batch)
    )
    lib = await library(test_client, cookies)
    assert len({lib[s.uuid]["album_id"] for s in batch}) == 1


# --- moves and clean-up -------------------------------------------------------


async def test_retagging_moves_the_song_and_deletes_the_emptied_album(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a = await songs()
    await tag(test_client, cookies, a, collectionName=f"First {uuid.uuid4().hex[:6]}")
    first = (await library(test_client, cookies))[a.uuid]["album_id"]
    await tag(test_client, cookies, a, collectionName=f"Second {uuid.uuid4().hex[:6]}")
    second = (await library(test_client, cookies))[a.uuid]["album_id"]
    assert second != first
    assert not await album_exists(first)
    assert await album_exists(second)


async def test_deleting_the_last_song_deletes_the_album(
    test_client, admin_user, listener, songs
):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    name = f"Short-lived {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, a, collectionName=name)
    await tag(test_client, cookies, b, collectionName=name)
    album_id = (await library(test_client, cookies))[a.uuid]["album_id"]

    admin = await login(test_client, admin_user)
    assert (
        await test_client.delete(download_path(a.uuid), cookies=admin)
    ).status_code == 200
    assert await album_exists(album_id)
    assert (
        await test_client.delete(download_path(b.uuid), cookies=admin)
    ).status_code == 200
    assert not await album_exists(album_id)


async def test_a_song_outside_every_library_keeps_its_album_alive(
    test_client, admin_user, listener, songs
):
    """The editor's hidden "last save" copy is such a song."""
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    name = f"Kept {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, a, collectionName=name)
    await tag(test_client, cookies, b, collectionName=name)
    album_id = (await library(test_client, cookies))[a.uuid]["album_id"]
    await test_client.delete(library_song_path(b.uuid), cookies=cookies)

    admin = await login(test_client, admin_user)
    await test_client.delete(download_path(a.uuid), cookies=admin)
    assert await album_exists(album_id)


# --- search and the editor's pick -----------------------------------------------


@pytest_asyncio.fixture
async def other_listener(test_client):
    async with _TestingSession() as db:
        user = User(
            id=str(uuid.uuid4()),
            username=f"albums2_{uuid.uuid4().hex[:6]}",
            email=f"albums2_{uuid.uuid4().hex[:6]}@test.com",
            hashed_password=await hash_password("testpass123"),
            role=Role.user,
        )
        await crud.create_user(db, user)
    yield user
    async with _TestingSession() as db:
        await crud.delete_user(db, user.id)


@pytest.fixture
def fake_editor(monkeypatch):
    """The edit job's audio and tag steps, faked: these tests are about albums."""
    from songbirdapi.routers import edit

    async def copy(src, dest, params):
        open(dest, "wb").close()

    monkeypatch.setattr(edit, "apply_edits", copy)
    monkeypatch.setattr(edit, "_retag_file", lambda *a, **k: None)


_NO_AUDIO_EDIT = {
    "trim_start": 0,
    "trim_end": None,
    "volume": 1.0,
    "fades": [],
    "speed": 1.0,
    "normalize": False,
    "cuts": [],
}


async def search(client, cookies, q, limit=10, offset=0) -> dict:
    resp = await client.get(
        ALBUMS,
        params={"q": q, "limit": limit, "offset": offset},
        cookies=cookies,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def edit_album(client, cookies, song, album: dict) -> str:
    """Save an edit that picks `album`; returns the saved song's id."""
    resp = await client.post(
        edit_song_path(song.uuid),
        json={"params": {**_NO_AUDIO_EDIT, "album": album}},
        cookies=cookies,
    )
    assert resp.status_code == 202, resp.text
    job = await client.get(edit_job_path(resp.json()["job_id"]), cookies=cookies)
    body = job.json()
    assert body["status"] == "done", body
    return body["result_song_id"]


async def saved(song_id: str) -> Song:
    async with _TestingSession() as db:
        return await crud.get_song(db, song_id)


async def cleanup(song_id: str) -> None:
    async with _TestingSession() as db:
        song = await crud.get_song(db, song_id)
        if song:
            await crud.delete_song(db, song_id)
    if song and os.path.exists(song.file_path):
        os.remove(song.file_path)


async def test_search_finds_albums_in_my_library_by_name_or_artist(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a = await songs()
    word = uuid.uuid4().hex[:8]
    await tag(
        test_client, cookies, a, collectionName=f"Night {word}", artistName="Lumen"
    )
    by_name = await search(test_client, cookies, f"night {word}")
    assert [r["name"] for r in by_name["items"]] == [f"Night {word}"]
    assert by_name["items"][0]["artist"] == "Lumen"
    by_artist = await search(test_client, cookies, "lumen")
    assert f"Night {word}" in [r["name"] for r in by_artist["items"]]


async def test_search_pages_with_a_limit(test_client, listener, songs):
    cookies = await login(test_client, listener)
    word = uuid.uuid4().hex[:8]
    for n in ("A", "B", "C"):
        s = await songs()
        await tag(test_client, cookies, s, collectionName=f"{n} {word}")
    first = await search(test_client, cookies, word, limit=2)
    assert [r["name"] for r in first["items"]] == [f"A {word}", f"B {word}"]
    assert first["has_more"] is True
    rest = await search(test_client, cookies, word, limit=2, offset=2)
    assert [r["name"] for r in rest["items"]] == [f"C {word}"]
    assert rest["has_more"] is False


async def test_a_private_album_is_not_in_another_users_search(
    test_client, listener, other_listener, songs, fake_editor
):
    cookies = await login(test_client, listener)
    a = await songs()
    name = f"Secret {uuid.uuid4().hex[:8]}"
    await tag(test_client, cookies, a, collectionName=name)
    album_id = (await library(test_client, cookies))[a.uuid]["album_id"]

    other = await login(test_client, other_listener)
    assert (await search(test_client, other, name))["items"] == []
    b = await songs()  # any song the other user may edit
    resp = await test_client.post(
        edit_song_path(b.uuid),
        json={"params": {**_NO_AUDIO_EDIT, "album": {"id": album_id}}},
        cookies=other,
    )
    assert resp.status_code == 404


async def test_a_public_song_makes_its_album_visible_to_everyone(
    test_client, listener, other_listener, songs
):
    cookies = await login(test_client, listener)
    a = await songs()
    name = f"Shared {uuid.uuid4().hex[:8]}"
    await tag(test_client, cookies, a, collectionName=name)
    other = await login(test_client, other_listener)
    assert (await search(test_client, other, name))["items"] == []
    async with _TestingSession() as db:
        await crud.publish_song(db, a.uuid)
    assert [r["name"] for r in (await search(test_client, other, name))["items"]] == [
        name
    ]


async def test_picking_an_album_with_another_artist_lands_on_exactly_it(
    test_client, listener, songs, fake_editor
):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    name = f"Mixtape {uuid.uuid4().hex[:8]}"
    await tag(test_client, cookies, a, collectionName=name, artistName="Drake")
    await tag(
        test_client,
        cookies,
        b,
        collectionName="Elsewhere",
        collectionId="55501",
        artistName="Kanye West",
    )
    album_id = (await library(test_client, cookies))[a.uuid]["album_id"]

    new_id = await edit_album(test_client, cookies, b, {"id": album_id})
    try:
        lib = await library(test_client, cookies)
        assert lib[new_id]["album_id"] == album_id
        props = (await saved(new_id)).properties
        assert props["collectionName"] == name
        assert props["collectionArtistName"] == "Drake"
        assert props["collectionId"] == ""
        assert props["artistName"] == "Kanye West"

        # The tags it wrote put the song back on the same album when re-read.
        await tag(test_client, cookies, await saved(new_id), **props)
        assert (await library(test_client, cookies))[new_id]["album_id"] == album_id
    finally:
        await cleanup(new_id)


async def test_creating_a_new_album_moves_the_song_off_its_itunes_album(
    test_client, listener, songs, fake_editor
):
    cookies = await login(test_client, listener)
    a = await songs()
    itunes_id = str(2_000_000 + int(uuid.uuid4().int % 1_000_000))
    await tag(
        test_client,
        cookies,
        a,
        collectionName="Store Album",
        collectionId=itunes_id,
        artistName="Band",
    )
    old_album = (await library(test_client, cookies))[a.uuid]["album_id"]
    name = f"My Cut {uuid.uuid4().hex[:8]}"

    new_id = await edit_album(
        test_client, cookies, a, {"name": f"  {name} ", "artist": "Band"}
    )
    try:
        row = (await library(test_client, cookies))[new_id]
        assert row["album_id"] not in (None, old_album)
        assert row["album"]["name"] == name
        assert row["album"]["artist"] == "Band"
        props = (await saved(new_id)).properties
        assert props["collectionName"] == name
        assert props["collectionArtistName"] == "Band"
        assert props["collectionId"] == ""
    finally:
        await cleanup(new_id)


async def test_an_album_pick_needs_an_id_or_a_name(test_client, listener, songs):
    cookies = await login(test_client, listener)
    a = await songs()
    resp = await test_client.post(
        edit_song_path(a.uuid),
        json={"params": {**_NO_AUDIO_EDIT, "album": {"name": "  "}}},
        cookies=cookies,
    )
    assert resp.status_code == 422
