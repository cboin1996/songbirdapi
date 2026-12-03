"""Merging one album into another: what moves, what stays, who may."""

import asyncio
import uuid

import eyed3
import pytest
from sqlalchemy import select
from songbirdapi import albums, crud
from songbirdapi.scripts import merge_albums
from songbirdapi.models import (
    Album,
    AlbumMerge,
    EditJob,
    ErrorLog,
    Song,
    SongShareToken,
)
from songbirdapi.routes import (
    admin_album_merge_path,
    album_library_path,
    album_missing_path,
    album_path,
    edit_job_path,
    edit_song_path,
    share_album_path,
    share_info_path,
)

from .conftest import _TestingSession
from .test_albums import (  # noqa: F401 (fixtures)
    fake_taggers,
    library,
    listener,
    login,
    other_listener,
    publish,
    songs,
    store,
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
    async with _TestingSession() as db:
        assert await db.get(Album, old) and await db.get(Album, new)
        records = await db.execute(
            select(AlbumMerge.id).where(AlbumMerge.merged_id.in_([old, new]))
        )
        assert records.first() is None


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


async def test_a_merged_albums_id_opens_the_survivor_everywhere(
    test_client, listener, admin_user, songs, store
):
    cookies = await login(test_client, listener)
    a, _, old, new = await two_albums(test_client, cookies, songs)
    c = await songs()
    await tag(test_client, cookies, c, collectionName=f"Third {uuid.uuid4().hex[:8]}")
    last = (await library(test_client, cookies))[c.uuid]["album_id"]
    # A into B, then B into C: A's id still opens C.
    await merge(test_client, admin_user, old, new)
    await merge(test_client, admin_user, new, last)
    await publish(a.uuid)
    cookies = await login(test_client, listener)

    for merged in (old, new):
        resp = await test_client.get(album_path(merged), cookies=cookies)
        assert resp.status_code == 200, resp.text
        assert resp.json()["album"]["id"] == last
    resp = await test_client.get(album_missing_path(old), cookies=cookies)
    assert resp.json()["album"]["id"] == last
    resp = await test_client.post(album_library_path(old), cookies=cookies)
    assert resp.status_code == 200, resp.text
    link = await test_client.post(share_album_path(old), json={}, cookies=cookies)
    assert link.status_code == 200, link.text
    async with _TestingSession() as db:
        token = await db.get(SongShareToken, link.json()["token"])
        assert token.album_id == last


async def test_an_album_picked_before_it_was_merged_means_the_survivor(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    a, b, old, new = await two_albums(test_client, cookies, songs)
    picked_tags = dict((await stored(a.uuid)).properties)
    await merge(test_client, admin_user, old, new)
    # As a queued edit job does when it runs: old tags, old pinned id.
    late = await songs()
    async with _TestingSession() as db:
        await crud.update_song_properties(db, late.uuid, picked_tags, album_id=old)
    survivor = (await stored(b.uuid)).properties
    row = await stored(late.uuid)
    assert row.album_id == new
    assert row.properties["collectionName"] == survivor["collectionName"]
    # And as the editor's pick when the edit is asked for.
    cookies = await login(test_client, listener)
    resp = await test_client.post(
        edit_song_path(a.uuid), json={"params": {"album": {"id": old}}}, cookies=cookies
    )
    assert resp.status_code == 202, resp.text
    job = await test_client.get(edit_job_path(resp.json()["job_id"]), cookies=cookies)
    async with _TestingSession() as db:
        queued = await db.get(EditJob, job.json()["job_id"])
        assert queued.params["album_id"] == new


async def test_a_merged_away_itunes_id_lands_on_the_survivor(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    a, b, plain, itunes = await two_albums(test_client, cookies, songs)
    gone_id = (await stored(b.uuid)).properties["collectionId"]
    tags = dict((await stored(b.uuid)).properties)
    # The iTunes album merged away, into the plain one.
    await merge(test_client, admin_user, itunes, plain)
    cookies = await login(test_client, listener)
    late = await songs()
    await tag(test_client, cookies, late, **tags)
    row = await stored(late.uuid)
    assert row.album_id == plain
    assert row.properties["collectionName"].startswith("Rumours (Local)")
    assert row.properties["collectionId"] == ""
    async with _TestingSession() as db:
        found = await db.execute(select(Album.id).where(Album.provider_id == gone_id))
        assert found.first() is None


async def test_the_merge_script_previews_then_merges_and_can_be_rerun(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a, b, old, new = await two_albums(test_client, cookies, songs)
    await tag(
        test_client,
        cookies,
        b,
        **{**(await stored(b.uuid)).properties, "trackName": "TRACK"},
    )
    await publish(a.uuid)
    link = await test_client.post(share_album_path(old), json={}, cookies=cookies)
    assert link.status_code == 200, link.text
    pairs = merge_albums.read_pairs(f"# twins\n\n{old} {new}\n")
    said: list[str] = []

    assert await merge_albums.run(pairs, True, said.append) == (1, 0, 1)
    text = "\n".join(said)
    assert "songs to move: 1" in text
    assert "share links to move: 1" in text
    assert "same title on both: track" in text
    assert (await stored(a.uuid)).album_id == old

    assert await merge_albums.run(pairs, False, said.append) == (1, 0, 1)
    assert (await stored(a.uuid)).album_id == new
    assert await merge_albums.run(pairs, False, said.append) == (0, 1, 0)


async def test_a_file_that_cannot_be_retagged_is_logged_and_the_merge_stands(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    a, _, old, new = await two_albums(test_client, cookies, songs)
    with open(a.file_path, "wb") as f:
        f.write(b"not audio")

    resp = await merge(test_client, admin_user, old, new)
    assert resp.status_code == 200
    assert (await stored(a.uuid)).album_id == new
    # As the endpoint's background retag does, after the merge.
    assert await albums.retag_files([a.uuid]) == [a.file_path]
    async with _TestingSession() as db:
        logged = await db.execute(
            select(ErrorLog.message).where(ErrorLog.message.contains(a.file_path))
        )
        assert logged.scalars().all()


async def third_album(client, cookies, songs, name="Third") -> tuple[Song, str]:
    c = await songs()
    await tag(client, cookies, c, collectionName=f"{name} {uuid.uuid4().hex[:8]}")
    return c, (await library(client, cookies))[c.uuid]["album_id"]


async def test_the_dry_run_counts_as_if_the_earlier_pairs_had_run(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    _, _, a, b = await two_albums(test_client, cookies, songs)
    _, c = await third_album(test_client, cookies, songs)
    pairs = [(a, b), (a, c), (b, c)]
    said: list[str] = []
    planned = await merge_albums.run(pairs, True, said.append)
    assert planned == (2, 1, 3)
    assert "already merged into" in "\n".join(said)
    assert await merge_albums.run(pairs, False, said.append) == planned


async def test_a_survivor_merged_by_an_earlier_pair_means_where_it_went(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    x, _, a, b = await two_albums(test_client, cookies, songs)
    _, c = await third_album(test_client, cookies, songs)
    pairs = [(a, b), (c, a)]
    said: list[str] = []
    assert await merge_albums.run(pairs, True, said.append) == (2, 0, 2)
    assert await merge_albums.run(pairs, False, said.append) == (2, 0, 2)
    async with _TestingSession() as db:
        assert await db.get(Album, b)
        assert await db.get(Album, c) is None


async def test_the_script_can_retag_the_files_of_pairs_already_merged(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    a, _, old, new = await two_albums(test_client, cookies, songs)
    with open(a.file_path, "wb") as f:
        f.write(MINIMAL_MP3)
    # Merged, but the retag never ran (the run stopped, say).
    async with _TestingSession() as db:
        await albums.merge(db, old, new, None)
    said: list[str] = []
    result = await merge_albums.run([(old, new)], False, said.append, retag=True)
    assert result[0] == 1
    assert eyed3.load(a.file_path).tag.album.startswith("Rumours ")
    assert await merge_albums.run([(new, old)], False, said.append, retag=True) == (
        0,
        1,
        0,
    )


async def test_the_scripts_summary_counts_files_it_could_not_retag(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a, _, old, new = await two_albums(test_client, cookies, songs)
    with open(a.file_path, "wb") as f:
        f.write(b"not audio")
    said: list[str] = []
    await merge_albums.run([(old, new)], False, said.append)
    assert said[-1] == "merged 1 pairs (1 songs), skipped 0, 1 files not retagged"
    await merge_albums.run([(old, new)], False, said.append, retag=True)
    # --retag covers the whole survivor: the other song has no file at all.
    assert said[-1].endswith(", 2 files not retagged")


async def test_the_dry_run_prints_names_without_terminal_codes_and_flags_symbols(
    test_client, listener, songs
):
    cookies = await login(test_client, listener)
    a, _, old, _ = await two_albums(test_client, cookies, songs)
    await tag(
        test_client,
        cookies,
        a,
        **{**(await stored(a.uuid)).properties, "trackName": "evil\x1b[2K"},
    )
    c = await songs()
    await tag(
        test_client,
        cookies,
        c,
        collectionName=f"Sym {uuid.uuid4().hex[:6]}",
        artistName="+",
    )
    sym = (await library(test_client, cookies))[c.uuid]["album_id"]
    said: list[str] = []
    await merge_albums.run([(old, sym)], True, said.append)
    text = "\n".join(said)
    assert "\x1b" not in text
    assert "evil\\u001b[2K" in text
    assert "matched by '+' as written only" in text


async def test_a_chain_of_merges_stays_one_step(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    _, _, a, b = await two_albums(test_client, cookies, songs)
    _, c = await third_album(test_client, cookies, songs)
    await merge(test_client, admin_user, a, b)
    await merge(test_client, admin_user, b, c)
    async with _TestingSession() as db:
        record = (
            await db.execute(select(AlbumMerge).where(AlbumMerge.merged_id == a))
        ).scalar_one()
        assert record.survivor_id == c


async def test_a_song_spelled_like_the_merged_album_lands_on_the_survivor(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    a, b, old, new = await two_albums(test_client, cookies, songs)
    old_tags = dict((await stored(a.uuid)).properties)
    await merge(test_client, admin_user, old, new)
    cookies = await login(test_client, listener)
    late = await songs()
    await tag(test_client, cookies, late, **{**old_tags, "trackName": "Late"})
    row = await stored(late.uuid)
    assert row.album_id == new
    assert (
        row.properties["collectionName"]
        == (await stored(b.uuid)).properties["collectionName"]
    )
    async with _TestingSession() as db:
        found = await db.execute(
            select(Album.id).where(Album.name == old_tags["collectionName"])
        )
        assert found.first() is None


async def hold_rows(*album_ids: str):
    """A session holding the albums' rows, so a merge waits after its key locks."""
    db = _TestingSession()
    await db.execute(select(Album).where(Album.id.in_(album_ids)).with_for_update())
    return db


async def test_a_song_tagged_while_a_merge_runs_lands_on_the_survivor(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    a, _, old, new = await two_albums(test_client, cookies, songs)
    holder = await hold_rows(old, new)
    merging = asyncio.create_task(merge(test_client, admin_user, old, new))
    await asyncio.sleep(0.5)
    late = await songs()

    async def assign():
        async with _TestingSession() as db:
            row = await db.get(Song, late.uuid)
            row.properties = dict((await stored(a.uuid)).properties)
            await albums.assign_album(db, row)
            await db.commit()

    # Waits on the merge's key lock, so it sees the merge done.
    assigning = asyncio.create_task(assign())
    await asyncio.sleep(0.5)
    assert not merging.done() and not assigning.done()
    await holder.rollback()
    await holder.close()
    assert (await asyncio.wait_for(merging, 20)).status_code == 200
    await asyncio.wait_for(assigning, 20)
    assert (await stored(late.uuid)).album_id == new


async def test_merges_in_opposite_directions_at_once_end_with_one_album(
    test_client, listener, admin_user, songs
):
    cookies = await login(test_client, listener)
    _, _, a, b = await two_albums(test_client, cookies, songs)
    holder = await hold_rows(a, b)
    there = asyncio.create_task(merge(test_client, admin_user, a, b))
    back = asyncio.create_task(merge(test_client, admin_user, b, a))
    await asyncio.sleep(0.5)
    await holder.rollback()
    await holder.close()
    codes = sorted(
        r.status_code for r in await asyncio.wait_for(asyncio.gather(there, back), 20)
    )
    assert codes == [200, 404]


async def test_a_merged_itunes_id_is_not_followed_to_an_album_the_owner_cant_see(
    test_client, listener, admin_user, songs, other_listener
):
    cookies = await login(test_client, listener)
    _, b, plain, itunes = await two_albums(test_client, cookies, songs)
    tags = dict((await stored(b.uuid)).properties)
    await merge(test_client, admin_user, itunes, plain)
    theirs = await songs(other_listener)
    test_client.cookies.clear()
    other = await login(test_client, other_listener)
    await tag(test_client, other, theirs, **tags)
    row = await stored(theirs.uuid)
    assert row.album_id != plain
    assert row.properties["collectionName"] == tags["collectionName"]
