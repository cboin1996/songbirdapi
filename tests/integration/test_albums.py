"""Albums: which album the server puts a song on, and when an album goes away.

Songs are tagged through PUT /properties (the taggers are faked: these tests
are about the database, not the file) and read back through the library.
"""

import asyncio
from datetime import datetime, timezone
import os
import time
import uuid

import eyed3
import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from songbirdapi import albums, crud
from songbirdapi.models import Album, Role, Song, User
from songbirdapi.routes import (
    DOWNLOAD,
    IMPORT,
    import_job_path,
    library_restore_path,
    ALBUMS,
    album_library_path,
    album_missing_path,
    album_path,
    AUTH_LOGIN,
    PROPERTIES,
    SONGS_LIBRARY,
    download_path,
    edit_job_path,
    edit_song_path,
    LIBRARY_PUBLISH,
    library_song_path,
)
from songbirdapi.security import hash_password
from songbirdapi.settings import SongbirdServerConfig

from .conftest import _TestingSession
from .test_imports import MINIMAL_MP3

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

    async def make(user=None) -> Song:
        user = user or listener
        suffix = uuid.uuid4().hex
        path = f"/tmp/albums-{suffix}.mp3"
        open(path, "wb").close()
        async with _TestingSession() as db:
            song = Song(
                uuid=str(uuid.uuid4()),
                url=f"https://example.com/{suffix}",
                file_path=path,
                owner_id=user.id,
                # Explicit, so "the oldest" duplicate is the one made first.
                created_at=datetime.now(timezone.utc),
            )
            await crud.insert_song(db, song)
            await crud.add_to_library(db, user.id, song.uuid)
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


async def test_a_plain_album_reports_the_track_count_its_tags_agree_on(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a = await songs()
    name = f"Tagged {uuid.uuid4().hex[:6]}"
    await tag(
        test_client,
        cookies,
        a,
        collectionName=name,
        collectionId="",
        trackName="One",
        trackCount=9,
    )
    found = await test_client.get(ALBUMS, params={"q": name}, cookies=cookies)
    (album,) = found.json()["items"]
    assert (album["track_count"], album["song_count"]) == (9, 1)
    async with _TestingSession() as db:
        assert (await db.get(Album, album["id"])).track_count is None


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


async def test_a_multi_disc_songs_count_is_not_stored_as_an_itunes_albums(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a = await songs()
    await tag(
        test_client,
        cookies,
        a,
        collectionName=f"Box {uuid.uuid4().hex[:6]}",
        collectionId=itunes_id(),
        trackCount=16,
        discNumber=2,
        discCount=4,
    )
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album"]["track_count"] is None


async def test_empty_and_zero_ids_are_not_provider_ids(test_client, listener, songs):
    cookies = await login(test_client, listener)
    a, b, c = await songs(), await songs(), await songs()
    name = f"Bootleg {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, a, collectionName=name, collectionId="")
    await tag(test_client, cookies, b, collectionName=name, collectionId="0")
    # A real id, on another name so it can't take over the plain album.
    await tag(
        test_client, cookies, c, collectionName=f"{name} (Live)", collectionId="98765"
    )
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album_id"] == lib[b.uuid]["album_id"]
    async with _TestingSession() as db:
        plain = await db.get(Album, lib[a.uuid]["album_id"])
        real = await db.get(Album, lib[c.uuid]["album_id"])
    assert (plain.provider, plain.provider_id, plain.track_count) == (None, None, None)
    assert (real.provider, real.provider_id) == ("itunes", "98765")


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


async def test_concurrent_tags_of_a_new_album_make_one_album(test_client, monkeypatch):
    """Five transactions that all find no album, then all insert it."""
    from songbirdapi import albums

    props = {
        "collectionName": f"Race {uuid.uuid4().hex[:8]}",
        "artistName": "Band",
        "collectionId": str(1_000_000 + int(uuid.uuid4().int % 1_000_000)),
    }
    all_missed = asyncio.Barrier(5)
    real_find = albums._find
    waited: set = set()

    async def find(*args):
        found = await real_find(*args)
        if asyncio.current_task() not in waited:
            waited.add(asyncio.current_task())
            assert found is None
            await all_missed.wait()
        return found

    monkeypatch.setattr(albums, "_find", find)

    async def one() -> str:
        async with _TestingSession() as db:
            album_id = await albums.find_or_create_album(db, props)
            await db.commit()
            return album_id

    ids = await asyncio.wait_for(asyncio.gather(*(one() for _ in range(5))), 20)
    try:
        assert len(set(ids)) == 1
    finally:
        async with _TestingSession() as db:
            await albums.prune_album(db, ids[0])


@pytest.mark.parametrize(
    "first, second",
    [
        (("Home Tapes", "The Eagles"), ("home tapes", "Eagles")),
        (("Sigh No More", "Mumford & Sons"), ("Sigh No More", "Mumford and Sons")),
        (("I Love You.", "Neighbourhood"), ("I Love You", "Neighbourhood")),
        (("Bouquet - EP", "Smokers"), ("Bouquet", "Smokers")),
        (("Bouquet - Single", "Smokers"), ("Bouquet", "Smokers")),
        (("Café Hits: Greatest", "Ens"), ("Cafe Hits - Greatest", "Ens")),
    ],
)
async def test_spellings_of_one_album_share_it(
    test_client, listener, songs, first, second
):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    suffix = uuid.uuid4().hex[:6]
    for song, (name, artist) in ((a, first), (b, second)):
        await tag(
            test_client,
            cookies,
            song,
            collectionName=name,
            artistName=f"{artist} {suffix}",
        )
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album_id"] == lib[b.uuid]["album_id"]


@pytest.mark.parametrize(
    "first, second",
    [
        ("Bangerz", "Bangerz (Deluxe Version)"),
        ("+", "\u00f7"),
        ("\u304c", "\u304b"),
        ("\u041c\u043e\u0440\u0435", "\u0413\u043e\u0440\u0435"),
    ],
)
async def test_different_albums_stay_apart(test_client, listener, songs, first, second):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    artist = f"Apart {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, a, collectionName=first, artistName=artist)
    await tag(test_client, cookies, b, collectionName=second, artistName=artist)
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album_id"] != lib[b.uuid]["album_id"]


async def test_of_two_albums_already_split_by_spelling_the_oldest_takes_new_songs(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a, b, c = await songs(), await songs(), await songs()
    suffix = uuid.uuid4().hex[:6]
    await tag(
        test_client, cookies, a, collectionName="Split", artistName=f"Old {suffix}"
    )
    await tag(
        test_client, cookies, b, collectionName="Other", artistName=f"Old {suffix}"
    )
    lib = await library(test_client, cookies)
    # As albums made before keys existed: two spellings, two rows. The one
    # written second is the older, so age decides, not insert order.
    async with _TestingSession() as db:
        other = await db.get(Album, lib[b.uuid]["album_id"])
        first = await db.get(Album, lib[a.uuid]["album_id"])
        other.name, other.match_key = "Split.", first.match_key
        other.created_at = datetime(2001, 1, 1, tzinfo=timezone.utc)
        await db.commit()
    await tag(
        test_client, cookies, c, collectionName="split", artistName=f"Old {suffix}"
    )
    lib = await library(test_client, cookies)
    assert lib[c.uuid]["album_id"] == lib[b.uuid]["album_id"]


async def test_concurrent_tags_of_spellings_of_a_new_album_make_one_album(test_client):
    from songbirdapi import albums

    suffix = uuid.uuid4().hex[:8]
    names = [f"Rush {suffix}", f"rush {suffix}.", f"The Rush {suffix}"]

    async def one(name: str) -> str:
        async with _TestingSession() as db:
            album_id = await albums.find_or_create_album(
                db, {"collectionName": name, "artistName": "Band", "collectionId": ""}
            )
            await db.commit()
            return album_id

    ids = await asyncio.wait_for(asyncio.gather(*(one(n) for n in names * 2)), 20)
    try:
        assert len(set(ids)) == 1
    finally:
        async with _TestingSession() as db:
            await albums.prune_album(db, ids[0])


# --- joining iTunes albums by name ---------------------------------------------


def itunes_id() -> str:
    return str(100_000_000 + uuid.uuid4().int % 800_000_000)


async def test_a_song_with_no_itunes_id_joins_the_itunes_album_and_takes_its_tags(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    suffix, pid = uuid.uuid4().hex[:6], itunes_id()
    await tag(
        test_client,
        cookies,
        a,
        collectionName=f"Night Drive {suffix}",
        artistName="The Ones",
        collectionId=pid,
    )
    with open(b.file_path, "wb") as f:
        f.write(MINIMAL_MP3)
    spelled = dict(collectionName=f"night drive {suffix}.", artistName="Ones")
    await tag(test_client, cookies, b, **spelled)
    lib = await library(test_client, cookies)
    assert lib[b.uuid]["album_id"] == lib[a.uuid]["album_id"]
    stored = lib[b.uuid]["properties"]
    assert stored["collectionName"] == f"Night Drive {suffix}"
    assert stored["collectionArtistName"] == "The Ones"
    assert stored["collectionId"] == pid
    await albums.file_writes_done()
    written = eyed3.load(b.file_path).tag
    assert (written.album, written.album_artist) == (
        f"Night Drive {suffix}",
        "The Ones",
    )
    # Saving the stamped tags again leaves it there.
    await tag(test_client, cookies, b, **stored)
    lib = await library(test_client, cookies)
    assert lib[b.uuid]["album_id"] == lib[a.uuid]["album_id"]


async def test_of_two_itunes_albums_with_one_name_the_oldest_is_joined(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a, b, c = await songs(), await songs(), await songs()
    name = f"Twice {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, a, collectionName=name, collectionId=itunes_id())
    await tag(test_client, cookies, b, collectionName=name, collectionId=itunes_id())
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album_id"] != lib[b.uuid]["album_id"]
    # The one written second is the older: age decides, not the order rows went in.
    async with _TestingSession() as db:
        older = await db.get(Album, lib[b.uuid]["album_id"])
        older.created_at = datetime(2001, 1, 1, tzinfo=timezone.utc)
        await db.commit()
    await tag(test_client, cookies, c, collectionName=name)
    lib = await library(test_client, cookies)
    assert lib[c.uuid]["album_id"] == lib[b.uuid]["album_id"]


async def test_another_users_private_itunes_album_is_not_joined(
    test_client, listener, songs, other_listener
):
    cookies = await login(test_client, listener)
    a = await songs()
    name = f"Secret {uuid.uuid4().hex[:6]}"
    pid = itunes_id()
    # Private to the listener: owned and only in their library.
    await tag(test_client, cookies, a, collectionName=name, collectionId=pid)
    theirs = await songs(other_listener)
    test_client.cookies.clear()
    other = await login(test_client, other_listener)
    await tag(test_client, other, theirs, collectionName=name)
    mine = (await library(test_client, other))[theirs.uuid]
    assert mine["properties"]["collectionId"] == ""
    test_client.cookies.clear()
    assert mine["album_id"] != (await library(test_client, cookies))[a.uuid]["album_id"]


async def test_tagging_a_song_of_a_plain_album_from_itunes_turns_it_into_that_album(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    name, pid = f"Imported {uuid.uuid4().hex[:6]}", itunes_id()
    await tag(test_client, cookies, a, collectionName=name)
    await tag(test_client, cookies, b, collectionName=name)
    before = (await library(test_client, cookies))[a.uuid]["album_id"]
    await tag(
        test_client, cookies, a, collectionName=name, collectionId=pid, trackCount=12
    )
    lib = await library(test_client, cookies)
    assert lib[a.uuid]["album_id"] == lib[b.uuid]["album_id"] == before
    assert lib[b.uuid]["album"]["track_count"] == 12
    async with _TestingSession() as db:
        assert (await db.get(Album, before)).provider_id == pid


async def test_promotion_keeps_the_albums_name(test_client, listener, songs):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    name = f"Kept {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, a, collectionName=name)
    await tag(
        test_client,
        cookies,
        b,
        collectionName=f"{name.upper()}.",
        collectionId=itunes_id(),
    )
    lib = await library(test_client, cookies)
    assert lib[b.uuid]["album_id"] == lib[a.uuid]["album_id"]
    assert lib[a.uuid]["album"]["name"] == name


async def test_another_users_private_plain_album_is_not_taken_over(
    test_client, listener, songs, other_listener
):
    cookies = await login(test_client, listener)
    mine = await songs()
    name = f"Mine {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, mine, collectionName=name)
    before = (await library(test_client, cookies))[mine.uuid]["album_id"]
    theirs = await songs(other_listener)
    test_client.cookies.clear()
    other = await login(test_client, other_listener)
    await tag(
        test_client,
        other,
        theirs,
        collectionName=f"{name}\u202e!",
        collectionId=itunes_id(),
    )
    assert (await library(test_client, other))[theirs.uuid]["album_id"] != before
    async with _TestingSession() as db:
        album = await db.get(Album, before)
        assert (album.name, album.provider, album.provider_id) == (name, None, None)
    # Saving my song again leaves it, and its tags, alone.
    test_client.cookies.clear()
    cookies = await login(test_client, listener)
    await tag(test_client, cookies, mine, collectionName=name)
    row = (await library(test_client, cookies))[mine.uuid]
    assert row["album_id"] == before
    assert row["properties"]["collectionId"] == ""


async def test_invisible_direction_marks_are_dropped_from_album_names(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a = await songs()
    name = f"Plain {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, a, collectionName=f"\u202e{name}\u200b")
    assert (await library(test_client, cookies))[a.uuid]["album"]["name"] == name


async def test_an_album_an_older_api_wrote_without_a_key_is_found_and_keyed(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    name = f"Keyless {uuid.uuid4().hex[:6]}"
    await tag(test_client, cookies, a, collectionName=name, artistName="Old")
    album_id = (await library(test_client, cookies))[a.uuid]["album_id"]
    async with _TestingSession() as db:
        (await db.get(Album, album_id)).match_key = ""
        await db.commit()
    await tag(test_client, cookies, b, collectionName=name, artistName="Old")
    assert (await library(test_client, cookies))[b.uuid]["album_id"] == album_id
    async with _TestingSession() as db:
        album = await db.get(Album, album_id)
        assert album.match_key == albums.match_key(name, "Old")


async def test_a_private_song_joining_a_public_itunes_album_stays_private(
    test_client, listener, songs, other_listener
):
    cookies = await login(test_client, listener)
    shared = await songs()
    name, pid = f"Shared {uuid.uuid4().hex[:6]}", itunes_id()
    await tag(test_client, cookies, shared, collectionName=name, collectionId=pid)
    await publish(shared.uuid)
    mine = await songs()
    await tag(test_client, cookies, mine, collectionName=name.lower())
    row = (await library(test_client, cookies))[mine.uuid]
    assert (
        row["album_id"]
        == (await library(test_client, cookies))[shared.uuid]["album_id"]
    )
    assert (await saved(mine.uuid)).owner_id == listener.id
    test_client.cookies.clear()
    other = await login(test_client, other_listener)
    listed = await catalog(test_client, other, row["album_id"])
    assert mine.uuid not in {s["uuid"] for s in listed["songs"]}


async def test_a_public_song_does_not_join_an_itunes_album_of_private_songs(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    private = await songs()
    name, pid = f"Hidden {uuid.uuid4().hex[:6]}", itunes_id()
    await tag(test_client, cookies, private, collectionName=name, collectionId=pid)
    public = await songs()
    await publish(public.uuid)
    # As an admin's retag of a shared song does.
    async with _TestingSession() as db:
        row = await db.get(Song, public.uuid)
        row.properties = props(collectionName=name)
        await albums.assign_album(db, row)
        await db.commit()
    lib = await library(test_client, cookies)
    assert lib[public.uuid]["album_id"] != lib[private.uuid]["album_id"]
    assert lib[public.uuid]["properties"]["collectionId"] == ""


async def test_a_stamp_rolled_back_leaves_the_file_alone(test_client, listener, songs):
    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    name, pid = f"Rolled {uuid.uuid4().hex[:6]}", itunes_id()
    await tag(test_client, cookies, a, collectionName=name, collectionId=pid)
    with open(b.file_path, "wb") as f:
        f.write(MINIMAL_MP3)
    async with _TestingSession() as db:
        row = await db.get(Song, b.uuid)
        row.properties = props(collectionName=name.lower())
        await albums.assign_album(db, row)
        assert row.properties["collectionId"] == pid
        await db.rollback()
    await albums.file_writes_done()
    written = eyed3.load(b.file_path).tag
    assert written is None or written.album != name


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


# --- one album: the catalog list, counts, add to library ---------------------------


async def publish(song_id: str) -> None:
    async with _TestingSession() as db:
        await crud.publish_song(db, song_id)


async def remove_from_library(user_id: str, song_id: str) -> None:
    async with _TestingSession() as db:
        await crud.remove_from_library(db, user_id, song_id)


async def catalog(client, cookies, album_id) -> dict:
    resp = await client.get(album_path(album_id), cookies=cookies)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_after_an_edit_the_catalog_lists_the_track_once(
    test_client, listener, songs, fake_editor
):
    cookies = await login(test_client, listener)
    a = await songs()
    name = f"Edited {uuid.uuid4().hex[:8]}"
    await tag(test_client, cookies, a, collectionName=name, trackName="One")
    await publish(a.uuid)
    album_id = (await library(test_client, cookies))[a.uuid]["album_id"]

    new_id = await edit_album(test_client, cookies, a, {"id": album_id})
    try:
        body = await catalog(test_client, cookies, album_id)
        assert [(s["uuid"], s["in_library"]) for s in body["songs"]] == [(new_id, True)]
        assert body["album"]["in_library_count"] == 1
    finally:
        await cleanup(new_id)


async def test_catalog_lists_my_songs_then_public_ones_and_collapses_duplicates(
    test_client, listener, other_listener, songs
):
    cookies = await login(test_client, listener)
    name = f"Catalog {uuid.uuid4().hex[:8]}"
    one, two, two_again, three = (
        await songs(),
        await songs(),
        await songs(),
        await songs(),
    )
    await tag(
        test_client, cookies, one, collectionName=name, trackName="One", trackNumber=1
    )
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
        test_client,
        cookies,
        three,
        collectionName=name,
        trackName="Three",
        trackNumber=3,
    )
    for s in (one, two, two_again):
        await publish(s.uuid)
    album_id = (await library(test_client, cookies))[one.uuid]["album_id"]

    # The other listener holds track 3 (private to the first: not theirs) and
    # nothing else; they see the public songs, the older "Two" once.
    other = await login(test_client, other_listener)
    body = await catalog(test_client, other, album_id)
    assert [s["uuid"] for s in body["songs"]] == [one.uuid, two.uuid]
    assert body["album"]["in_library_count"] == 0
    assert body["album"]["song_count"] == 2

    # Mine first: track 3 is in my library, the public 1 and 2 are not.
    await remove_from_library(listener.id, one.uuid)
    await remove_from_library(listener.id, two.uuid)
    await remove_from_library(listener.id, two_again.uuid)
    body = await catalog(test_client, cookies, album_id)
    assert [(s["uuid"], s["in_library"]) for s in body["songs"]] == [
        (three.uuid, True),
        (one.uuid, False),
        (two.uuid, False),
    ]


async def test_search_shows_in_library_x_of_y_or_a_song_count(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    word = uuid.uuid4().hex[:8]
    itunes_id = str(3_000_000 + int(uuid.uuid4().int % 1_000_000))
    a, b, c = await songs(), await songs(), await songs()
    await tag(
        test_client,
        cookies,
        a,
        collectionName=f"Store {word}",
        collectionId=itunes_id,
        trackCount=12,
        trackName="A",
    )
    await tag(
        test_client,
        cookies,
        b,
        collectionName=f"Store {word}",
        collectionId=itunes_id,
        trackCount=12,
        trackName="B",
        trackNumber=2,
    )
    await tag(
        test_client,
        cookies,
        c,
        collectionName=f"Tape {word}",
        trackName="C",
        trackCount=0,
    )

    items = {r["name"]: r for r in (await search(test_client, cookies, word))["items"]}
    assert items[f"Store {word}"]["in_library_count"] == 2
    assert items[f"Store {word}"]["track_count"] == 12
    assert items[f"Store {word}"]["song_count"] == 2
    assert items[f"Tape {word}"]["track_count"] is None
    assert items[f"Tape {word}"]["song_count"] == 1


async def test_add_album_to_library_adds_its_public_songs(
    test_client, listener, other_listener, songs
):
    cookies = await login(test_client, listener)
    name = f"Adds {uuid.uuid4().hex[:8]}"
    one, two, private = await songs(), await songs(), await songs()
    await tag(test_client, cookies, one, collectionName=name, trackName="One")
    await tag(
        test_client, cookies, two, collectionName=name, trackName="Two", trackNumber=2
    )
    await tag(
        test_client,
        cookies,
        private,
        collectionName=name,
        trackName="Mine",
        trackNumber=3,
    )
    await publish(one.uuid)
    await publish(two.uuid)
    album_id = (await library(test_client, cookies))[one.uuid]["album_id"]

    other = await login(test_client, other_listener)
    resp = await test_client.post(album_library_path(album_id), cookies=other)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"added": 2}
    assert set(await library(test_client, other)) >= {one.uuid, two.uuid}
    assert private.uuid not in await library(test_client, other)
    body = await catalog(test_client, other, album_id)
    assert body["album"]["in_library_count"] == 2
    # Again: nothing new.
    resp = await test_client.post(album_library_path(album_id), cookies=other)
    assert resp.json() == {"added": 0}
    for s in (one, two):
        await remove_from_library(other_listener.id, s.uuid)


async def test_another_users_private_album_is_404(
    test_client, listener, other_listener, songs
):
    cookies = await login(test_client, listener)
    a = await songs()
    await tag(test_client, cookies, a, collectionName=f"Hidden {uuid.uuid4().hex[:8]}")
    album_id = (await library(test_client, cookies))[a.uuid]["album_id"]
    other = await login(test_client, other_listener)
    assert (
        await test_client.get(album_path(album_id), cookies=other)
    ).status_code == 404
    assert (
        await test_client.post(album_library_path(album_id), cookies=other)
    ).status_code == 404
    assert (
        await test_client.get(album_path("nope"), cookies=cookies)
    ).status_code == 404


# --- missing tracks (iTunes lookup, stubbed at its HTTP boundary) --------------------


def _provider_id() -> str:
    return str(4_000_000 + int(uuid.uuid4().int % 1_000_000))


def _itunes_track(n: int, name: str, provider_id: str, disc: int = 1) -> dict:
    return {
        "wrapperType": "track",
        "kind": "song",
        "trackName": name,
        "artistName": "Band",
        "collectionName": "Store Album",
        "collectionId": int(provider_id),
        "artworkUrl100": "https://example.com/a.jpg",
        "primaryGenreName": "Rock",
        "trackNumber": n,
        "trackCount": 4,
        "discNumber": disc,
        "discCount": 1,
        "releaseDate": "2001-05-01T07:00:00Z",
    }


@pytest.fixture
def itunes(monkeypatch):
    """The lookup's HTTP call, faked. Set .body or .error; .calls counts requests."""
    from songbirdapi import itunes_lookup

    class Fake:
        body: dict = {"results": []}
        error: Exception | None = None
        delay = 0.0
        calls = 0

    fake = Fake()

    def get(url, params, timeout):
        fake.calls += 1
        assert url == "https://itunes.apple.com/lookup"
        assert params["id"].isdigit()
        assert timeout == itunes_lookup.TIMEOUT_S
        time.sleep(fake.delay)
        if fake.error:
            raise fake.error
        return fake.body

    monkeypatch.setattr(itunes_lookup, "_http_get", get)
    return fake


async def _store_album(client, cookies, songs, provider_id, tracks):
    """Songs on one iTunes album; tracks: (number, name). Returns the album id."""
    made = []
    for n, name, *disc in tracks:
        s = await songs()
        await tag(
            client,
            cookies,
            s,
            collectionName="Store Album",
            collectionId=provider_id,
            artistName="Band",
            trackName=name,
            trackNumber=n,
            trackCount=10,
            discNumber=disc[0] if disc else 1,
        )
        made.append(s)
    return (await library(client, cookies))[made[0].uuid]["album_id"]


async def test_missing_tracks_match_by_disc_and_track_number(
    test_client, listener, songs, itunes
):
    cookies = await login(test_client, listener)
    pid = _provider_id()
    # Track 3 is on disc 2, so only disc 2's third track stands for it.
    album_id = await _store_album(
        test_client, cookies, songs, pid, [(1, "One"), (3, "Three (Remix)", 2)]
    )
    itunes.body = {
        "results": [
            {"wrapperType": "collection", "collectionId": int(pid), "trackCount": 4},
            _itunes_track(1, "One", pid),
            _itunes_track(2, "Two", pid),
            _itunes_track(3, "Three", pid),
            _itunes_track(3, "Three", pid, disc=2),
            _itunes_track(4, "Four", pid),
        ]
    }
    resp = await test_client.get(album_missing_path(album_id), cookies=cookies)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error"] is False
    assert [(t["discNumber"], t["trackNumber"]) for t in body["missing"]] == [
        (1, 2),
        (1, 3),
        (1, 4),
    ]
    assert body["missing"][0]["releaseDate"] == "2001"
    assert len(body["songs"]) == 2
    # The provider's count replaces the tags' 10.
    assert body["album"]["track_count"] == 4
    assert (await catalog(test_client, cookies, album_id))["album"]["track_count"] == 4


async def test_missing_tracks_match_by_name_when_a_number_is_zero(
    test_client, listener, songs, itunes
):
    cookies = await login(test_client, listener)
    pid = _provider_id()
    album_id = await _store_album(
        test_client, cookies, songs, pid, [(0, "  Intro "), (2, "Two")]
    )
    itunes.body = {
        "results": [
            {"wrapperType": "collection", "collectionId": int(pid), "trackCount": 3},
            _itunes_track(1, "intro", pid),
            _itunes_track(2, "Two", pid),
            _itunes_track(3, "Outro", pid),
        ]
    }
    body = (await test_client.get(album_missing_path(album_id), cookies=cookies)).json()
    assert [t["trackName"] for t in body["missing"]] == ["Outro"]


async def test_a_slow_itunes_gives_the_server_tracks_and_an_error_flag(
    test_client, listener, songs, itunes, monkeypatch
):
    from songbirdapi import itunes_lookup

    monkeypatch.setattr(itunes_lookup, "TIMEOUT_S", 0.2)
    cookies = await login(test_client, listener)
    album_id = await _store_album(
        test_client, cookies, songs, _provider_id(), [(1, "One")]
    )
    itunes.delay = 0.6
    resp = await test_client.get(album_missing_path(album_id), cookies=cookies)
    assert resp.status_code == 200
    body = resp.json()
    assert body["error"] is True
    assert body["missing"] is None
    assert [s["properties"]["trackName"] for s in body["songs"]] == ["One"]
    assert body["album"]["track_count"] == 10


async def test_the_lookup_is_cached_by_provider_id(
    test_client, listener, songs, itunes
):
    cookies = await login(test_client, listener)
    pid = _provider_id()
    album_id = await _store_album(test_client, cookies, songs, pid, [(1, "One")])
    itunes.body = {
        "results": [_itunes_track(1, "One", pid), _itunes_track(2, "Two", pid)]
    }
    for _ in range(2):
        resp = await test_client.get(album_missing_path(album_id), cookies=cookies)
        assert [t["trackName"] for t in resp.json()["missing"]] == ["Two"]
    assert itunes.calls == 1


async def test_a_failed_lookup_is_not_repeated_straight_away(
    test_client, listener, songs, itunes
):
    import requests

    cookies = await login(test_client, listener)
    album_id = await _store_album(
        test_client, cookies, songs, _provider_id(), [(1, "One")]
    )
    itunes.error = requests.ConnectionError("down")
    for _ in range(2):
        resp = await test_client.get(album_missing_path(album_id), cookies=cookies)
        assert resp.json()["error"] is True
    assert itunes.calls == 1


def _itunes_album(provider_id: str, name: str, artist: str, count: int = 3) -> dict:
    return {
        "wrapperType": "collection",
        "collectionId": int(provider_id),
        "collectionName": name,
        "artistName": artist,
        "trackCount": count,
    }


@pytest.fixture
def store(monkeypatch):
    """iTunes with album search and lookup, faked at the HTTP boundary.
    .found answers a search; .tracks[id] answers that album's lookup."""
    from songbirdapi import itunes_lookup

    class Fake:
        found: list = []
        tracks: dict = {}
        error: Exception | None = None
        searches: list = []

    fake = Fake()
    fake.found, fake.tracks, fake.searches = [], {}, []

    def get(url, params, timeout):
        if fake.error:
            raise fake.error
        if url == "https://itunes.apple.com/search":
            assert params["entity"] == "album"
            fake.searches.append(params["term"])
            return {"results": fake.found}
        return {"results": fake.tracks[params["id"]]}

    monkeypatch.setattr(itunes_lookup, "_http_get", get)
    return fake


async def _tape(client, cookies, songs, name):
    """One song, track 1, on an album with no provider id."""
    s = await songs()
    await tag(
        client,
        cookies,
        s,
        collectionName=name,
        artistName="Band",
        trackName="One",
        trackNumber=1,
        collectionId="",
    )
    return (await library(client, cookies))[s.uuid]["album_id"]


async def test_an_album_with_no_provider_is_matched_by_name_and_artist(
    test_client, listener, songs, store
):
    cookies = await login(test_client, listener)
    name = f"Tape {uuid.uuid4().hex[:8]}"
    album_id = await _tape(test_client, cookies, songs, name)
    other, pid = _provider_id(), _provider_id() + "1"
    store.found = [
        _itunes_album(other, f"{name} (Deluxe)", "Band"),
        _itunes_album(pid, name.upper(), "band", 2),
    ]
    store.tracks[pid] = [_itunes_track(1, "One", pid), _itunes_track(2, "Two", pid)]

    body = (await test_client.get(album_missing_path(album_id), cookies=cookies)).json()

    assert store.searches == [f"{name} Band"]
    assert body["match"]["provider_id"] == pid
    assert [t["trackName"] for t in body["missing"]] == ["Two"]
    # A download of a missing track joins this album, not the store's.
    assert body["missing"][0]["collectionName"] == name
    assert body["missing"][0]["collectionArtistName"] == "Band"
    assert body["missing"][0]["collectionId"] == ""
    # A guess changes nothing stored; the count reported is the song's own tag.
    assert body["album"]["track_count"] == 10
    async with _TestingSession() as db:
        assert (await db.get(Album, album_id)).track_count is None
    assert body["album"]["provider"] is None


async def test_without_the_exact_name_and_artist_no_itunes_album_matches(
    test_client, listener, songs, store
):
    cookies = await login(test_client, listener)
    name = f"Tape {uuid.uuid4().hex[:8]}"
    album_id = await _tape(test_client, cookies, songs, name)
    near, theirs = _provider_id(), _provider_id() + "1"
    store.found = [
        _itunes_album(near, f"{name} (Deluxe)", "Band"),
        _itunes_album(theirs, name, "Somebody Else"),
    ]

    # Asking for one of them by id changes nothing.
    for params in ({}, {"provider_id": near}, {"provider_id": theirs}):
        resp = await test_client.get(
            album_missing_path(album_id), params=params, cookies=cookies
        )
        body = resp.json()
        assert body["match"] is None
        assert body["missing"] is None
        assert body["error"] is False


async def test_of_two_itunes_albums_with_the_exact_name_the_asked_one_is_used(
    test_client, listener, songs, store
):
    cookies = await login(test_client, listener)
    name = f"Tape {uuid.uuid4().hex[:8]}"
    album_id = await _tape(test_client, cookies, songs, name)
    first, second = _provider_id(), _provider_id() + "1"
    store.found = [
        _itunes_album(first, name, "Band", 1),
        _itunes_album(second, name, "Band", 2),
    ]
    store.tracks[second] = [
        _itunes_track(1, "One", second),
        _itunes_track(2, "Two", second),
    ]

    body = (
        await test_client.get(
            album_missing_path(album_id),
            params={"provider_id": second},
            cookies=cookies,
        )
    ).json()
    assert body["match"]["provider_id"] == second
    assert [t["trackName"] for t in body["missing"]] == ["Two"]


async def test_the_search_drops_edition_words_but_the_match_does_not(
    test_client, listener, songs, store
):
    cookies = await login(test_client, listener)
    name = f"Tape {uuid.uuid4().hex[:8]}"
    full = f"{name} (Deluxe) [Live] 2009"
    album_id = await _tape(test_client, cookies, songs, full)
    plain, exact = _provider_id(), _provider_id() + "1"
    store.found = [
        _itunes_album(plain, name, "Band"),
        _itunes_album(exact, full, "Band"),
    ]
    store.tracks[exact] = [_itunes_track(1, "One", exact)]

    body = (await test_client.get(album_missing_path(album_id), cookies=cookies)).json()

    assert store.searches == [f"{name} Band"]
    assert body["match"]["provider_id"] == exact


async def test_a_failed_album_search_gives_the_error_flag(
    test_client, listener, songs, store
):
    import requests

    cookies = await login(test_client, listener)
    album_id = await _tape(test_client, cookies, songs, f"Tape {uuid.uuid4().hex[:8]}")
    store.error = requests.ConnectionError("down")
    body = (await test_client.get(album_missing_path(album_id), cookies=cookies)).json()
    assert body["error"] is True
    assert body["missing"] is None
    assert [s["properties"]["trackName"] for s in body["songs"]] == ["One"]


async def test_a_provider_id_that_is_no_itunes_id_is_refused(
    test_client, listener, songs, store
):
    cookies = await login(test_client, listener)
    album_id = await _tape(test_client, cookies, songs, f"Tape {uuid.uuid4().hex[:8]}")
    resp = await test_client.get(
        album_missing_path(album_id), params={"provider_id": "0x"}, cookies=cookies
    )
    assert resp.status_code == 422


async def test_an_album_of_only_private_songs_says_so(test_client, listener, songs):
    cookies = await login(test_client, listener)
    mine, public = f"Tape {uuid.uuid4().hex[:8]}", f"Store {uuid.uuid4().hex[:8]}"
    private_id = await _tape(test_client, cookies, songs, mine)
    s = await songs()
    await tag(test_client, cookies, s, collectionName=public, artistName="Band")
    await publish(s.uuid)
    public_id = (await library(test_client, cookies))[s.uuid]["album_id"]

    assert (await catalog(test_client, cookies, private_id))["album"]["private"] is True
    assert (await catalog(test_client, cookies, public_id))["album"]["private"] is False


async def test_store_albums_are_matched_to_albums_on_songbird(
    test_client, listener, other_listener, songs, itunes
):
    cookies = await login(test_client, listener)
    pid = _provider_id()
    by_id = await _store_album(test_client, cookies, songs, pid, [(1, "One")])
    name = f"Tape {uuid.uuid4().hex[:8]}"
    by_name = await _tape(test_client, cookies, songs, name)
    asked = {
        "items": [
            {"provider_id": pid, "name": "Renamed", "artist": "Nobody"},
            {"provider_id": "123", "name": name.upper(), "artist": "BAND"},
            {"provider_id": "456", "name": "Not here", "artist": "Band"},
        ]
    }
    body = (
        await test_client.post(f"{ALBUMS}/match", json=asked, cookies=cookies)
    ).json()
    assert body["matches"] == [
        {"provider_id": pid, "album_id": by_id, "song_count": 1, "in_library_count": 1},
        {
            "provider_id": "123",
            "album_id": by_name,
            "song_count": 1,
            "in_library_count": 1,
        },
    ]
    # Private songs only: another user matches nothing.
    other = await login(test_client, other_listener)
    body = (await test_client.post(f"{ALBUMS}/match", json=asked, cookies=other)).json()
    assert body["matches"] == []


async def test_a_store_album_spelled_differently_is_on_songbird(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    suffix = uuid.uuid4().hex[:8]
    s = await songs()
    await tag(
        test_client,
        cookies,
        s,
        collectionName=f"Babel {suffix}",
        artistName="Mumford and Sons",
    )
    album_id = (await library(test_client, cookies))[s.uuid]["album_id"]
    asked = {
        "items": [
            {
                "provider_id": "321",
                "name": f"Babel {suffix}",
                "artist": "Mumford & Sons",
            }
        ]
    }
    body = (
        await test_client.post(f"{ALBUMS}/match", json=asked, cookies=cookies)
    ).json()
    assert [m["album_id"] for m in body["matches"]] == [album_id]


async def test_a_plain_album_finds_its_itunes_album_and_tracks_despite_spelling(
    test_client, listener, songs, store
):
    cookies = await login(test_client, listener)
    name = f"Tape {uuid.uuid4().hex[:8]}"
    album_id = await _tape(test_client, cookies, songs, name)
    pid = _provider_id()
    store.found = [_itunes_album(pid, f"The {name}.", "band", 2)]
    # Numberless on iTunes, so only the name can say "One" is here.
    store.tracks[pid] = [_itunes_track(0, "One!", pid), _itunes_track(2, "Two", pid)]

    body = (await test_client.get(album_missing_path(album_id), cookies=cookies)).json()

    assert body["match"]["provider_id"] == pid
    assert [t["trackName"] for t in body["missing"]] == ["Two"]


async def test_album_search_names_the_album_a_spelling_would_join(
    test_client, listener, other_listener, songs
):
    cookies = await login(test_client, listener)
    suffix = uuid.uuid4().hex[:8]
    s = await songs()
    await tag(
        test_client, cookies, s, collectionName=f"Bouquet {suffix}", artistName="Band"
    )
    album_id = (await library(test_client, cookies))[s.uuid]["album_id"]
    typed = {"q": f"bouquet {suffix} - EP", "track_artist": "The Band feat. X"}

    body = (await test_client.get(ALBUMS, params=typed, cookies=cookies)).json()
    assert body["key_match"]["id"] == album_id

    for params, who in (
        ({**typed, "q": f"Bouquet {suffix} (Live)"}, listener),
        ({"q": f"Bouquet {suffix}"}, listener),
        (typed, other_listener),
    ):
        test_client.cookies.clear()
        theirs = await login(test_client, who)
        body = (await test_client.get(ALBUMS, params=params, cookies=theirs)).json()
        assert body["key_match"] is None


async def test_missing_tracks_of_another_users_private_album_is_404(
    test_client, listener, other_listener, songs, itunes
):
    cookies = await login(test_client, listener)
    album_id = await _store_album(
        test_client, cookies, songs, _provider_id(), [(1, "One")]
    )
    other = await login(test_client, other_listener)
    resp = await test_client.get(album_missing_path(album_id), cookies=other)
    assert resp.status_code == 404
    assert itunes.calls == 0


async def test_a_public_song_names_a_provider_album_that_only_private_songs_named(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    pid = _provider_id()
    private, public = await songs(), await songs()
    await tag(
        test_client,
        cookies,
        private,
        collectionName="Made Up",
        artistName="Nobody",
        collectionId=pid,
    )
    await tag(
        test_client,
        cookies,
        public,
        collectionName="Real Name",
        artistName="Real Band",
        collectionId=pid,
    )
    mine = await library(test_client, cookies)
    album_id = mine[public.uuid]["album_id"]
    assert (await catalog(test_client, cookies, album_id))["album"]["name"] == "Made Up"

    resp = await test_client.post(
        LIBRARY_PUBLISH, json={"song_ids": [public.uuid]}, cookies=cookies
    )
    assert resp.json() == {"published": 1}, resp.text
    album = (await catalog(test_client, cookies, album_id))["album"]
    assert (album["name"], album["artist"]) == ("Real Name", "Real Band")


async def test_the_rerun_script_assigns_songs_left_without_an_album(
    test_client, listener, songs
):
    from songbirdapi import database
    from songbirdapi.scripts.assign_albums import assign_missing
    from sqlalchemy import update

    cookies = await login(test_client, listener)
    a = await songs()
    name = f"Orphan {uuid.uuid4().hex[:8]}"
    # As an older API image writes tags: properties only.
    async with _TestingSession() as db:
        await db.execute(
            update(Song)
            .where(Song.uuid == a.uuid)
            .values(properties={"collectionName": name, "artistName": "Band"})
        )
        await db.commit()
    database.init_engine(SongbirdServerConfig().postgres_dsn)  # pyright: ignore
    try:
        assert await assign_missing() >= 1
    finally:
        await database.dispose_engine()
    album_id = (await library(test_client, cookies))[a.uuid]["album_id"]
    assert (await catalog(test_client, cookies, album_id))["album"]["name"] == name


async def test_the_editors_hidden_last_save_keeps_its_album_alive(
    test_client, admin_user, listener, songs, fake_editor
):
    cookies = await login(test_client, listener)
    a = await songs()
    await tag(test_client, cookies, a, collectionName=f"Kept {uuid.uuid4().hex[:6]}")
    album_id = (await library(test_client, cookies))[a.uuid]["album_id"]
    new_id = await edit_album(test_client, cookies, a, {"id": album_id})
    assert a.uuid not in await library(test_client, cookies)
    try:
        admin = await login(test_client, admin_user)
        resp = await test_client.delete(download_path(new_id), cookies=admin)
        assert resp.status_code == 200, resp.text
        assert (await saved(a.uuid)).album_id == album_id
        assert await album_exists(album_id)
    finally:
        await cleanup(new_id)


# --- every other write and delete path ----------------------------------------


async def _edit_twice(client, cookies, song) -> tuple[str, str, str, str]:
    """a on its own album, saved as b on a second, saved as c on a third:
    (b, c, b's album, c's album)."""
    tail = uuid.uuid4().hex[:8]
    await tag(client, cookies, song, collectionName=f"First {tail}")
    b = await edit_album(client, cookies, song, {"name": f"Second {tail}"})
    b_album = (await saved(b)).album_id
    c = await edit_album(client, cookies, await saved(b), {"name": f"Third {tail}"})
    return b, c, b_album, (await saved(c)).album_id


async def test_the_edit_cap_deletes_the_grandparent_and_its_album(
    test_client, listener, songs, fake_editor
):
    cookies = await login(test_client, listener)
    b, c, b_album, c_album = await _edit_twice(test_client, cookies, await songs())
    d = await edit_album(test_client, cookies, await saved(c), {"id": c_album})
    try:
        assert await saved(b) is None
        assert not await album_exists(b_album)
    finally:
        for song_id in (d, c):
            await cleanup(song_id)


async def test_publishing_an_edit_chain_deletes_the_emptied_album(
    test_client, listener, songs, fake_editor
):
    cookies = await login(test_client, listener)
    b, c, b_album, c_album = await _edit_twice(test_client, cookies, await songs())
    try:
        resp = await test_client.post(
            LIBRARY_PUBLISH, json={"song_ids": [c]}, cookies=cookies
        )
        assert resp.json() == {"published": 1}, resp.text
        assert await saved(b) is None
        assert not await album_exists(b_album)
        assert (await saved(c)).album_id == c_album
    finally:
        for song_id in (c, b):
            await cleanup(song_id)


async def test_restoring_deletes_the_orphaned_edit_and_its_album(
    test_client, listener, songs, fake_editor
):
    cookies = await login(test_client, listener)
    a = await songs()
    tail = uuid.uuid4().hex[:8]
    await tag(test_client, cookies, a, collectionName=f"Before {tail}")
    b = await edit_album(test_client, cookies, a, {"name": f"After {tail}"})
    b_album = (await saved(b)).album_id
    try:
        resp = await test_client.post(
            library_restore_path(b), json={"target": a.uuid}, cookies=cookies
        )
        assert resp.status_code == 204, resp.text
        assert await saved(b) is None
        assert not await album_exists(b_album)
    finally:
        await cleanup(b)


def _fake_tags(monkeypatch, album: str) -> str:
    """The file tag readers, faked to find these tags. Returns the track name."""
    from songbirdcore import itunes as core

    track = f"Track {uuid.uuid4().hex[:8]}"
    props = {
        "trackName": track,
        "artistName": "Band",
        "collectionName": album,
        "collectionId": "",
    }

    class Model:
        def model_dump(self):
            return dict(props)

    monkeypatch.setattr(core, "mp3_tag_reader", lambda path: (Model(), None))
    return track


async def test_an_import_lands_on_its_album(test_client, admin_user, monkeypatch):
    name = f"Imported {uuid.uuid4().hex[:8]}"
    _fake_tags(monkeypatch, name)
    cookies = await login(test_client, admin_user)
    resp = await test_client.post(
        IMPORT,
        files={"file": ("song.mp3", b"ID3audio", "audio/mpeg")},
        cookies=cookies,
    )
    assert resp.status_code == 202, resp.text
    job = (
        await test_client.get(import_job_path(resp.json()["job_id"]), cookies=cookies)
    ).json()
    assert job["status"] == "done", job
    try:
        song = await saved(job["song_id"])
        assert (await catalog(test_client, cookies, song.album_id))["album"][
            "name"
        ] == name
    finally:
        await cleanup(job["song_id"])


async def test_an_import_with_no_itunes_id_joins_the_itunes_album(
    test_client, admin_user, songs, monkeypatch
):
    name, pid = f"Joined {uuid.uuid4().hex[:8]}", itunes_id()
    cookies = await login(test_client, admin_user)
    first = await songs(admin_user)
    await tag(
        test_client,
        cookies,
        first,
        collectionName=name,
        collectionId=pid,
        artistName="Band",
    )
    album_id = (await library(test_client, cookies))[first.uuid]["album_id"]
    _fake_tags(monkeypatch, name.lower() + ".")
    resp = await test_client.post(
        IMPORT,
        files={"file": ("song.mp3", b"ID3audio", "audio/mpeg")},
        cookies=cookies,
    )
    assert resp.status_code == 202, resp.text
    job = (
        await test_client.get(import_job_path(resp.json()["job_id"]), cookies=cookies)
    ).json()
    assert job["status"] == "done", job
    try:
        song = await saved(job["song_id"])
        assert song.album_id == album_id
        assert song.properties["collectionName"] == name
        assert song.properties["collectionId"] == pid
    finally:
        await cleanup(job["song_id"])


async def test_the_rekey_script_mends_keys_an_older_api_left_empty(
    test_client, listener, songs
):
    from songbirdapi import database
    from songbirdapi.scripts.rekey_albums import rekey

    cookies = await login(test_client, listener)
    a = await songs()
    name = f"Rekey {uuid.uuid4().hex[:8]}"
    await tag(test_client, cookies, a, collectionName=name, artistName="Band")
    album_id = (await library(test_client, cookies))[a.uuid]["album_id"]
    async with _TestingSession() as db:
        (await db.get(Album, album_id)).match_key = ""
        await db.commit()
    database.init_engine(SongbirdServerConfig().postgres_dsn)  # pyright: ignore
    try:
        assert await rekey() >= 1
    finally:
        await database.dispose_engine()
    async with _TestingSession() as db:
        album = await db.get(Album, album_id)
        assert album.match_key == albums.match_key(name, "Band")


async def test_the_rerun_script_joins_songs_to_their_itunes_album(
    test_client, listener, songs
):
    from songbirdapi import database
    from songbirdapi.scripts.assign_albums import assign_missing
    from sqlalchemy import update

    cookies = await login(test_client, listener)
    a, b = await songs(), await songs()
    name, pid = f"Script {uuid.uuid4().hex[:8]}", itunes_id()
    await tag(
        test_client, cookies, a, collectionName=name, collectionId=pid, artistName="B"
    )
    async with _TestingSession() as db:
        await db.execute(
            update(Song)
            .where(Song.uuid == b.uuid)
            .values(properties={"collectionName": name.upper(), "artistName": "B"})
        )
        await db.commit()
    database.init_engine(SongbirdServerConfig().postgres_dsn)  # pyright: ignore
    try:
        assert await assign_missing() >= 1
    finally:
        await database.dispose_engine()
    lib = await library(test_client, cookies)
    assert lib[b.uuid]["album_id"] == lib[a.uuid]["album_id"]


async def test_a_download_lands_on_the_album_its_file_names(
    test_client, listener, monkeypatch, tmp_path
):
    from songbirdapi.routers import downloads

    name = f"Fetched {uuid.uuid4().hex[:8]}"
    _fake_tags(monkeypatch, name)
    path = tmp_path / "fetched.mp3"
    path.write_bytes(b"ID3audio")
    monkeypatch.setattr(downloads.youtube, "run_download", lambda **k: str(path))
    cookies = await login(test_client, listener)
    resp = await test_client.post(
        DOWNLOAD,
        json={"url": f"https://example.com/{uuid.uuid4().hex}"},
        cookies=cookies,
    )
    assert resp.status_code == 200, resp.text
    (song_id,) = resp.json()["song_ids"]
    try:
        song = await saved(song_id)
        assert (await catalog(test_client, cookies, song.album_id))["album"][
            "name"
        ] == name
    finally:
        await cleanup(song_id)


async def test_two_users_typing_the_same_album_share_it_but_see_their_own(
    test_client, listener, other_listener, songs
):
    mine, theirs = await songs(), await songs()
    async with _TestingSession() as db:
        song = await crud.get_song(db, theirs.uuid)
        song.owner_id = other_listener.id
        await crud.remove_from_library(db, listener.id, theirs.uuid)
        await crud.add_to_library(db, other_listener.id, theirs.uuid)
        await db.commit()
    name = f"Common {uuid.uuid4().hex[:8]}"
    cookies = await login(test_client, listener)
    await tag(test_client, cookies, mine, collectionName=name, artistName="Band")
    album_id = (await library(test_client, cookies))[mine.uuid]["album_id"]
    other = await login(test_client, other_listener)
    await tag(test_client, other, theirs, collectionName=name, artistName="Band")
    assert (await library(test_client, other))[theirs.uuid]["album_id"] == album_id
    listed = (await catalog(test_client, other, album_id))["songs"]
    assert [s["uuid"] for s in listed] == [theirs.uuid]
    cookies = await login(test_client, listener)
    listed = (await catalog(test_client, cookies, album_id))["songs"]
    assert [s["uuid"] for s in listed] == [mine.uuid]
