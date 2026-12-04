"""What the editor searches: artist and genre suggestions, and songbird songs."""

import uuid

import pytest
from songbirdapi import crud
from songbirdapi.models import Song
from songbirdapi.routes import PROPERTIES, PROPERTIES_SUGGESTIONS

from .conftest import _TestingSession
from .test_edit_artwork import PROPS, login, other_user  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.fixture
async def library(test_client, regular_user, other_user):
    """Songs under a word no other test uses: public originals, a public edit,
    one of the caller's private copies and another user's private song."""
    word = uuid.uuid4().hex[:8]
    made: list[str] = []

    async def add(artist, owner_id=None, parent=None, genre="Pop", track="t", **extra):
        song = Song(
            uuid=str(uuid.uuid4()),
            url=f"https://example.com/{uuid.uuid4().hex}",
            file_path=f"/tmp/{uuid.uuid4().hex}.mp3",
            properties={
                **PROPS,
                "trackName": f"{word} {track}",
                "artistName": artist,
                "primaryGenreName": genre,
            },
            owner_id=owner_id,
            parent_song_id=parent,
            root_song_id=parent,
            **extra,
        )
        async with _TestingSession() as db:
            await crud.insert_song(db, song)
        made.append(song.uuid)
        return song

    songs = {"word": word}
    songs["a1"] = await add(f"{word} Alpha", track="one", genre=f"{word}core")
    songs["a2"] = await add(f"{word} Alpha", track="two", genre=f"{word}core")
    songs["beta"] = await add(f"{word} Beta", track="three", genre=f"{word}gaze")
    songs["public_edit"] = await add(
        f"{word} Edited", parent=songs["a1"].uuid, track="edited"
    )
    songs["mine"] = await add(
        f"{word} Mine",
        owner_id=regular_user.id,
        parent=songs["beta"].uuid,
        track="mine",
        artwork_thumb="/tmp/none/thumb.jpg",
    )
    songs["theirs"] = await add(
        f"{word} Theirs", owner_id=other_user.id, track="theirs"
    )
    yield songs
    async with _TestingSession() as db:
        for song_id in reversed(made):
            await crud.delete_song(db, song_id)


async def _suggest(test_client, user, field, query):
    cookies = await login(test_client, user)
    return await test_client.get(
        PROPERTIES_SUGGESTIONS,
        params={"field": field, "query": query},
        cookies=cookies,
    )


async def test_artist_suggestions_are_ordered_by_count_over_songs_i_can_see(
    test_client, regular_user, library
):
    word = library["word"]

    resp = await _suggest(test_client, regular_user, "artistName", word.upper())

    assert resp.status_code == 200
    assert resp.json() == [
        {"value": f"{word} Alpha", "count": 2},
        {"value": f"{word} Beta", "count": 1},
        {"value": f"{word} Mine", "count": 1},
    ]


async def test_genre_suggestions_match_any_part(test_client, regular_user, library):
    word = library["word"]

    resp = await _suggest(test_client, regular_user, "primaryGenreName", "core")

    values = {v["value"]: v["count"] for v in resp.json()}
    assert values[f"{word}core"] == 2


@pytest.mark.parametrize("query", ["%", "_", "\\"])
async def test_wildcards_are_matched_literally(
    test_client, regular_user, library, query
):
    resp = await _suggest(
        test_client, regular_user, "artistName", f"{library['word']}{query}"
    )

    assert resp.status_code == 200
    assert resp.json() == []


async def test_suggestions_are_capped_at_eight(test_client, regular_user):
    word = uuid.uuid4().hex[:8]
    ids = []
    async with _TestingSession() as db:
        for n in range(10):
            song = Song(
                uuid=str(uuid.uuid4()),
                url=f"https://example.com/{word}-{n}",
                file_path=f"/tmp/{word}-{n}.mp3",
                properties={"artistName": f"{word} {n}"},
            )
            await crud.insert_song(db, song)
            ids.append(song.uuid)
    try:
        resp = await _suggest(test_client, regular_user, "artistName", word)
        assert len(resp.json()) == 8
    finally:
        async with _TestingSession() as db:
            for song_id in ids:
                await crud.delete_song(db, song_id)


async def test_only_artist_and_genre_have_suggestions(test_client, regular_user):
    resp = await _suggest(test_client, regular_user, "trackName", "a")

    assert resp.status_code == 422


async def test_suggestions_require_auth(test_client):
    resp = await test_client.get(
        PROPERTIES_SUGGESTIONS, params={"field": "artistName", "query": "a"}
    )

    assert resp.status_code == 401


async def test_song_search_covers_songs_i_can_see(test_client, regular_user, library):
    cookies = await login(test_client, regular_user)

    resp = await test_client.get(
        PROPERTIES, params={"query": library["word"]}, cookies=cookies
    )

    hits = {h["uuid"]: h for h in resp.json()}
    assert set(hits) == {library[k].uuid for k in ("a1", "a2", "beta", "mine")}
    assert hits[library["a1"].uuid]["album_id"] == library["a1"].album_id
    assert hits[library["a1"].uuid]["album_id"] is not None
    assert hits[library["a1"].uuid]["artwork_cached"] is False
    assert hits[library["mine"].uuid]["artwork_cached"] is True


async def test_song_search_pages_with_an_offset(test_client, regular_user, library):
    cookies = await login(test_client, regular_user)

    async def page(offset):
        resp = await test_client.get(
            PROPERTIES,
            params={"query": library["word"], "limit": 3, "offset": offset},
            cookies=cookies,
        )
        assert resp.status_code == 200
        return [h["uuid"] for h in resp.json()]

    first, second = await page(0), await page(3)

    assert len(first) == 3
    assert len(second) == 1
    assert not set(first) & set(second)
    negative = await test_client.get(
        PROPERTIES, params={"query": "x", "offset": -1}, cookies=cookies
    )
    assert negative.status_code == 422


async def test_song_search_treats_wildcards_literally(
    test_client, regular_user, library
):
    cookies = await login(test_client, regular_user)

    async def search(query: str) -> list:
        resp = await test_client.get(
            PROPERTIES, params={"query": query}, cookies=cookies
        )
        return resp.json()

    # Punctuation is dropped from words, so a wildcard in a word is no wildcard;
    # a query of punctuation alone is matched as written.
    assert await search(f"{library['word']}%") == await search(library["word"])
    assert await search("%") == []
    assert await search("_") == []
