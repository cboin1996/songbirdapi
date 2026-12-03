"""Merging one album into another: what moves, what stays, who may."""

import asyncio
import uuid

import eyed3
import pytest
from sqlalchemy import select
from songbirdapi import albums, crud
from songbirdapi.models import Album, AlbumMerge, Song
from songbirdapi.routes import (
    ALBUMS,
    admin_album_merge_path,
    album_path,
    share_album_path,
    share_info_path,
)

from .conftest import _TestingSession
from .test_albums import (  # noqa: F401 (fixtures)
    fake_taggers,
    library,
    listener,
    login,
    publish,
    songs,
    tag,
)
from .test_imports import MINIMAL_MP3

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def two_albums(client, cookies, songs):
    """(song on the album to merge away, song on the survivor, their album ids)."""
    suffix = uuid.uuid4().hex[:8]
    a, b = await songs(), await songs()
    await tag(
        client,
        cookies,
        a,
        collectionName=f"Rumours (Local) {suffix}",
        artistName="Mac",
        trackNumber=3,
    )
    await tag(
        client,
        cookies,
        b,
        collectionName=f"Rumours {suffix}",
        artistName="Fleetwood Mac",
        collectionId=str(100_000_000 + uuid.uuid4().int % 800_000_000),
    )
    lib = await library(client, cookies)
    return a, b, lib[a.uuid]["album_id"], lib[b.uuid]["album_id"]


async def merge(client, user, from_id, into_id):
    client.cookies.clear()
    cookies = await login(client, user)
    resp = await client.post(
        admin_album_merge_path(from_id), json={"into": into_id}, cookies=cookies
    )
    client.cookies.clear()
    return resp


async def stored(song_id: str) -> Song:
    async with _TestingSession() as db:
        return await crud.get_song(db, song_id)


async def test_a_merge_moves_songs_tags_files_and_share_links(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    a, b, old, new = await two_albums(test_client, cookies, songs)
    with open(a.file_path, "wb") as f:
        f.write(MINIMAL_MP3)
    # The editor's hidden last save: in nobody's library.
    hidden = await songs()
    async with _TestingSession() as db:
        row = await db.get(Song, hidden.uuid)
        row.album_id, row.owner_id = old, listener.id
        row.properties = {"collectionName": "stale", "trackNumber": 9}
        await db.commit()
        await crud.remove_from_library(db, listener.id, hidden.uuid)
    await publish(a.uuid)
    await publish(b.uuid)
    link = await test_client.post(share_album_path(old), json={}, cookies=cookies)
    assert link.status_code == 200, link.text
    before = await library(test_client, cookies)
    survivor = before[b.uuid]["album"]

    resp = await merge(test_client, admin_user, old, new)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"survivor_id": new, "songs_moved": 2, "share_links_moved": 1}
    for song_id in (a.uuid, hidden.uuid):
        song = await stored(song_id)
        assert song.album_id == new
        assert song.properties["collectionName"] == survivor["name"]
        assert (
            song.properties["collectionId"]
            == (await stored(b.uuid)).properties["collectionId"]
        )
    assert (await stored(a.uuid)).properties["trackNumber"] == 3
    written = eyed3.load(a.file_path).tag
    assert (written.album, written.album_artist) == (survivor["name"], "Fleetwood Mac")
    cookies = await login(test_client, listener)
    assert set(await library(test_client, cookies)) == set(before)
    info = await test_client.get(share_info_path(link.json()["token"]))
    assert info.status_code == 200, info.text
    async with _TestingSession() as db:
        assert await db.get(Album, old) is None
        record = (
            await db.execute(select(AlbumMerge).where(AlbumMerge.merged_id == old))
        ).scalar_one()
        assert (record.survivor_id, record.merged_by) == (new, admin_user.id)


async def test_a_private_song_stays_private_through_a_merge(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    a, _, old, new = await two_albums(test_client, cookies, songs)
    await merge(test_client, admin_user, old, new)
    assert (await stored(a.uuid)).owner_id == listener.id
    admin = await login(test_client, admin_user)
    resp = await test_client.get(album_path(new), cookies=admin)
    assert resp.status_code == 404


async def test_refused_merges_change_nothing(test_client, listener, admin_user, songs):
    cookies = await login(test_client, listener)
    a, _, old, new = await two_albums(test_client, cookies, songs)
    for from_id, into, code in (
        (old, old, 400),
        (old, "nope", 404),
        ("nope", new, 404),
    ):
        assert (await merge(test_client, admin_user, from_id, into)).status_code == code
    assert (await merge(test_client, listener, old, new)).status_code == 403
    assert (await stored(a.uuid)).album_id == old


async def test_a_song_landing_on_the_album_as_it_is_merged_moves_too(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    a, _, old, new = await two_albums(test_client, cookies, songs)
    late = await songs()
    async with _TestingSession() as db:
        row = await db.get(Song, late.uuid)
        row.properties = dict((await stored(a.uuid)).properties)
        await albums.assign_album(db, row)
        assert row.album_id == old
        merging = asyncio.create_task(merge(test_client, admin_user, old, new))
        await asyncio.sleep(0.5)
        assert not merging.done()
        await db.commit()
    assert (await asyncio.wait_for(merging, 20)).status_code == 200
    assert (await stored(late.uuid)).album_id == new


async def test_a_file_that_cannot_be_retagged_is_logged_and_the_merge_stands(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    a, _, old, new = await two_albums(test_client, cookies, songs)
    with open(a.file_path, "wb") as f:
        f.write(b"not audio")

    assert await albums.retag_files([a.uuid]) == [a.file_path]
    assert (await merge(test_client, admin_user, old, new)).status_code == 200
    assert (await stored(a.uuid)).album_id == new
