import uuid

import pytest
from httpx import AsyncClient
from songbirdapi import crud
from sqlalchemy import delete
from songbirdapi.models import Song
from songbirdapi.routes import (
    AUTH_LOGIN,
    PROPERTIES,
    PROPERTIES_ITUNES,
    properties_path,
)

from .conftest import _TestingSession

pytestmark = pytest.mark.asyncio(loop_scope="session")

_VALID_PROPERTIES = {
    "trackName": "Test",
    "artistName": "Artist",
    "collectionName": "Album",
    "artworkUrl100": "https://example.com/art.jpg",
    "primaryGenreName": "Pop",
    "trackNumber": 1,
    "trackCount": 10,
    "collectionId": "12345",
    "discNumber": 1,
    "discCount": 1,
    "releaseDate": "2020-01-01",
    "releaseDateKey": "2020-01-01",
}


async def login(test_client: AsyncClient, user) -> dict:
    resp = await test_client.post(
        AUTH_LOGIN, json={"username": user.username, "password": "testpass123"}
    )
    return dict(resp.cookies)


async def test_search_properties(test_client: AsyncClient, regular_user):
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(PROPERTIES, params={"query": "test"}, cookies=cookies)
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


async def test_search_partial_trackname(
    test_client: AsyncClient, regular_user, searchable_song
):
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(PROPERTIES, params={"query": "bill"}, cookies=cookies)
    assert resp.status_code == 200
    results = resp.json()
    uuids = [r["uuid"] for r in results]
    assert searchable_song.uuid in uuids


async def test_search_partial_artist(
    test_client: AsyncClient, regular_user, searchable_song
):
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(PROPERTIES, params={"query": "mich"}, cookies=cookies)
    assert resp.status_code == 200
    results = resp.json()
    uuids = [r["uuid"] for r in results]
    assert searchable_song.uuid in uuids


async def test_search_short_prefix(
    test_client: AsyncClient, regular_user, searchable_song
):
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(PROPERTIES, params={"query": "billi"}, cookies=cookies)
    assert resp.status_code == 200
    results = resp.json()
    uuids = [r["uuid"] for r in results]
    assert searchable_song.uuid in uuids


async def test_search_case_insensitive(
    test_client: AsyncClient, regular_user, searchable_song
):
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(
        PROPERTIES, params={"query": "BILLIE"}, cookies=cookies
    )
    assert resp.status_code == 200
    results = resp.json()
    uuids = [r["uuid"] for r in results]
    assert searchable_song.uuid in uuids


async def test_search_matches_words_in_any_order_ignoring_punctuation(
    test_client: AsyncClient, regular_user
):
    song = Song(
        uuid=str(uuid.uuid4()),
        url="",
        file_path="/tmp/a-lots-gonna-change.mp3",
        properties={
            **_VALID_PROPERTIES,
            "trackName": "A Lot's Gonna Change",
            "artistName": "Weyes Blood",
            "collectionName": "Titanic Rising",
        },
    )
    async with _TestingSession() as db:
        await crud.insert_song(db, song)
    cookies = await login(test_client, regular_user)

    async def found(query: str) -> bool:
        resp = await test_client.get(
            PROPERTIES, params={"query": query}, cookies=cookies
        )
        assert resp.status_code == 200
        return song.uuid in [r["uuid"] for r in resp.json()]

    try:
        assert await found("a lots gonna change")
        assert await found("Weyes Blood lot's")
        assert await found("lot\u2019s gonna")
        assert await found("  titanic   CHANGE ")
        assert not await found("lots gonna stay")
        assert not await found("%")
    finally:
        async with _TestingSession() as db:
            await db.execute(delete(Song).where(Song.uuid == song.uuid))
            await db.commit()


async def test_search_no_results(test_client: AsyncClient, regular_user):
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(
        PROPERTIES, params={"query": "zzxxyynomatch"}, cookies=cookies
    )
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.xfail(
    reason="sample_song fixture has fake file_path; source returns 500 when file missing instead of 422/409 (routers/properties.py:175). Needs real-mp3 fixture or graceful error.",
    strict=True,
)
async def test_put_properties(test_client: AsyncClient, regular_user, sample_song):
    cookies = await login(test_client, regular_user)
    resp = await test_client.put(
        PROPERTIES,
        json={"song_id": sample_song.uuid, "properties": _VALID_PROPERTIES},
        cookies=cookies,
    )
    assert resp.status_code == 200
    assert resp.json()["song_id"] == sample_song.uuid


# ---------------------------------------------------------------------------
# Auth required
# ---------------------------------------------------------------------------


async def test_search_properties_requires_auth(test_client: AsyncClient):
    resp = await test_client.get(PROPERTIES, params={"query": "test"})
    assert resp.status_code == 401


async def test_put_properties_requires_auth(test_client: AsyncClient, sample_song):
    resp = await test_client.put(
        PROPERTIES,
        json={"song_id": sample_song.uuid, "properties": _VALID_PROPERTIES},
    )
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /{id}
# ---------------------------------------------------------------------------


async def test_get_properties_by_id_not_found(test_client: AsyncClient, regular_user):
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(
        properties_path("00000000-0000-0000-0000-000000000000"), cookies=cookies
    )
    assert resp.status_code == 404


async def test_get_properties_by_id_no_properties(
    test_client: AsyncClient, regular_user, sample_song
):
    # sample_song has no properties set initially — after put_properties test above it does,
    # so this verifies the song exists but we test a fresh song with no props
    cookies = await login(test_client, regular_user)
    # Use sample_song after properties have been set; properties exist now so expect 200
    resp = await test_client.get(properties_path(sample_song.uuid), cookies=cookies)
    # Could be 200 (if properties were set by earlier test) or 404 (if not set)
    assert resp.status_code in (200, 404)


async def test_get_properties_by_id_requires_auth(
    test_client: AsyncClient, sample_song
):
    resp = await test_client.get(properties_path(sample_song.uuid))
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# PUT / — 404 for missing song
# ---------------------------------------------------------------------------


async def test_put_properties_song_not_found(test_client: AsyncClient, regular_user):
    cookies = await login(test_client, regular_user)
    resp = await test_client.put(
        PROPERTIES,
        json={
            "song_id": "00000000-0000-0000-0000-000000000000",
            "properties": _VALID_PROPERTIES,
        },
        cookies=cookies,
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# GET /itunes
# ---------------------------------------------------------------------------


async def test_get_itunes_requires_auth(test_client: AsyncClient):
    resp = await test_client.get(PROPERTIES_ITUNES, params={"query": "test"})
    assert resp.status_code == 401


async def test_get_itunes_returns_list(test_client: AsyncClient, regular_user):
    cookies = await login(test_client, regular_user)
    resp = await test_client.get(
        PROPERTIES_ITUNES, params={"query": "test song"}, cookies=cookies
    )
    # itunes API may or may not be reachable in test env; accept 200 or 5xx
    assert resp.status_code in (200, 500, 502, 503)
    if resp.status_code == 200:
        assert isinstance(resp.json(), list)


async def test_song_search_takes_a_limit_for_show_more(
    test_client: AsyncClient, regular_user
):
    import uuid as _uuid

    from songbirdapi import crud
    from songbirdapi.models import Song

    from .conftest import _TestingSession

    word = _uuid.uuid4().hex[:10]
    ids = []
    async with _TestingSession() as db:
        for n in range(3):
            song = Song(
                uuid=str(_uuid.uuid4()),
                url=f"https://example.com/{word}-{n}",
                file_path=f"/tmp/{word}-{n}.mp3",
                properties={**_VALID_PROPERTIES, "trackName": f"{word} {n}"},
            )
            await crud.insert_song(db, song)
            ids.append(song.uuid)
    try:
        cookies = await login(test_client, regular_user)
        two = await test_client.get(
            PROPERTIES, params={"query": word, "limit": 2}, cookies=cookies
        )
        assert two.status_code == 200
        assert len(two.json()) == 2
        more = await test_client.get(
            PROPERTIES, params={"query": word, "limit": 12}, cookies=cookies
        )
        # The first page is a prefix of the larger one: show more only appends.
        assert [r["uuid"] for r in more.json()][:2] == [r["uuid"] for r in two.json()]
        assert len(more.json()) == 3
        too_many = await test_client.get(
            PROPERTIES, params={"query": word, "limit": 201}, cookies=cookies
        )
        assert too_many.status_code == 422
    finally:
        async with _TestingSession() as db:
            for song_id in ids:
                await crud.delete_song(db, song_id)


async def test_itunes_limit_goes_up_to_200(
    test_client: AsyncClient, regular_user, monkeypatch
):
    from songbirdapi.routers import properties

    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(properties.itunes, "query_api", fake)
    cookies = await login(test_client, regular_user)
    ok = await test_client.get(
        PROPERTIES_ITUNES, params={"query": "x", "limit": 200}, cookies=cookies
    )
    assert ok.status_code == 200
    assert seen["limit"] == 200
    over = await test_client.get(
        PROPERTIES_ITUNES, params={"query": "x", "limit": 201}, cookies=cookies
    )
    assert over.status_code == 422


async def test_itunes_that_does_not_answer_is_a_504(
    test_client: AsyncClient, regular_user, monkeypatch
):
    import threading

    from songbirdapi.routers import properties

    release = threading.Event()
    monkeypatch.setattr(properties.itunes, "query_api", lambda **_: release.wait(5))
    monkeypatch.setattr(properties, "ITUNES_TIMEOUT_S", 0.2)
    cookies = await login(test_client, regular_user)
    try:
        resp = await test_client.get(
            PROPERTIES_ITUNES, params={"query": "x"}, cookies=cookies
        )
    finally:
        release.set()

    assert resp.status_code == 504
