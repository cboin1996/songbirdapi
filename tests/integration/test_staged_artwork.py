"""Staged artwork: an editor upload that changes nothing until a save uses it."""

import io
import os
import time
import uuid

import pytest
from PIL import Image
from songbirdapi import crud, staging
from songbirdapi.routes import (
    EDIT_STAGED_ARTWORK,
    edit_draft_path,
    staged_artwork_path,
)

from .conftest import _TestingSession
from .test_edit_artwork import (  # noqa: F401  (_cleanup is an autouse fixture)
    PARAMS,
    _cleanup,
    _color_of,
    _embedded,
    _get,
    _jpeg,
    _save,
    _song,
    login,
    other_user,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _stage(test_client, cookies, data: bytes, name="art.jpg", mime="image/jpeg"):
    return await test_client.post(
        EDIT_STAGED_ARTWORK, files={"file": (name, data, mime)}, cookies=cookies
    )


async def _staged(test_client, cookies, color: str) -> str:
    resp = await _stage(test_client, cookies, _jpeg(color))
    assert resp.status_code == 200
    return resp.json()["id"]


async def _draft(test_client, cookies, song_id, staged_id) -> None:
    resp = await test_client.put(
        edit_draft_path(song_id),
        json={**PARAMS, "artwork": {"source": "staged", "value": staged_id}},
        cookies=cookies,
    )
    assert resp.status_code == 204


def _clear_staging(user_id: str) -> None:
    folder = os.path.join(staging.staging_dir(), user_id)
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        os.remove(os.path.join(folder, name))


@pytest.fixture(autouse=True)
def _fresh_staging(regular_user, admin_user):
    for user in (regular_user, admin_user):
        _clear_staging(user.id)
    yield
    for user in (regular_user, admin_user):
        _clear_staging(user.id)


async def test_staging_returns_an_id_its_owner_can_preview(
    test_client, regular_user, other_user
):
    cookies = await login(test_client, regular_user)

    staged_id = await _staged(test_client, cookies, "red")

    preview = await test_client.get(staged_artwork_path(staged_id), cookies=cookies)
    assert preview.status_code == 200
    assert preview.headers["content-type"] == "image/jpeg"
    assert preview.headers["x-content-type-options"] == "nosniff"
    assert preview.headers["cache-control"] == "private, no-store"
    assert _color_of(preview.content) == "red"
    other = await test_client.get(
        staged_artwork_path(staged_id), cookies=await login(test_client, other_user)
    )
    assert other.status_code == 404


async def test_staging_refuses_what_is_not_a_sane_image(test_client, regular_user):
    cookies = await login(test_client, regular_user)
    big = io.BytesIO()
    Image.new("L", (7000, 6000)).save(big, "PNG")

    text = await _stage(test_client, cookies, b"not an image", "a.txt", "text/plain")
    bomb = await _stage(test_client, cookies, big.getvalue(), "big.png", "image/png")
    huge = await _stage(test_client, cookies, b"\xff\xd8\xff" + b"\0" * (11 << 20))

    assert text.status_code == 400
    assert bomb.status_code == 422
    assert huge.status_code == 413


async def test_staged_choice_on_a_copy_save(test_client, regular_user):
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)
    staged_id = await _staged(test_client, cookies, "red")

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "staged", "value": staged_id}},
    )

    assert job["status"] == "done"
    assert job["artwork_failed"] is False
    result = await _get(job["result_song_id"])
    assert result.properties["artworkUrl100"] == ""
    assert result.artwork_updated_at > source.artwork_updated_at
    assert _color_of(open(result.artwork_full, "rb").read()) == "red"
    assert _color_of(_embedded(result.file_path)[1]) == "red"
    # Used and named by no draft: gone.
    assert not staging.exists(regular_user.id, staged_id)


async def test_staged_choice_on_an_admin_overwrite(test_client, admin_user):
    source = await _song(None, ".m4a", "green")
    cookies = await login(test_client, admin_user)
    staged_id = await _staged(test_client, cookies, "blue")

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "staged", "value": staged_id}},
        overwrite=True,
    )

    assert job["status"] == "done"
    result = await _get(source.uuid)
    assert _color_of(open(result.artwork_full, "rb").read()) == "blue"
    assert _color_of(_embedded(result.file_path)[1]) == "blue"
    assert result.properties["artworkUrl100"] == ""


async def test_another_users_staged_id_is_refused(
    test_client, regular_user, other_user
):
    source = await _song(None, ".mp3", "green")
    theirs = await _staged(test_client, await login(test_client, other_user), "red")
    cookies = await login(test_client, regular_user)

    save, _ = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "staged", "value": theirs}},
    )
    draft = await test_client.put(
        edit_draft_path(source.uuid),
        json={**PARAMS, "artwork": {"source": "staged", "value": theirs}},
        cookies=cookies,
    )

    assert save.status_code == 404
    assert draft.status_code == 404
    _clear_staging(other_user.id)


@pytest.mark.parametrize("bad", ["../../etc/passwd", "ABC", str(uuid.uuid4()).upper()])
async def test_a_staged_id_that_is_not_a_uuid_is_refused(
    test_client, regular_user, bad
):
    source = await _song(None, ".mp3", None)
    cookies = await login(test_client, regular_user)

    save, _ = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "staged", "value": bad}},
    )
    preview = await test_client.get(staged_artwork_path(bad), cookies=cookies)

    assert save.status_code == 422
    assert preview.status_code in (404, 422)


async def test_a_save_strips_the_source_draft_and_keeps_a_file_another_draft_names(
    test_client, regular_user
):
    source = await _song(None, ".mp3", "green")
    elsewhere = await _song(None, ".mp3", None)
    cookies = await login(test_client, regular_user)
    staged_id = await _staged(test_client, cookies, "red")
    await _draft(test_client, cookies, source.uuid, staged_id)
    await _draft(test_client, cookies, elsewhere.uuid, staged_id)

    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "staged", "value": staged_id}},
    )

    assert job["status"] == "done"
    source_draft = await test_client.get(edit_draft_path(source.uuid), cookies=cookies)
    assert source_draft.json()["params"]["artwork"] is None
    assert staging.exists(regular_user.id, staged_id)


async def test_a_user_keeps_at_most_five_and_a_draft_keeps_its_file(
    test_client, regular_user
):
    song = await _song(None, ".mp3", None)
    cookies = await login(test_client, regular_user)
    kept = await _staged(test_client, cookies, "red")
    await _draft(test_client, cookies, song.uuid, kept)
    ids = []
    for _ in range(4):
        ids.append(await _staged(test_client, cookies, "blue"))
        time.sleep(0.01)

    newest = await _staged(test_client, cookies, "green")

    assert staging.exists(regular_user.id, kept)
    assert not staging.exists(regular_user.id, ids[0])
    assert all(staging.exists(regular_user.id, i) for i in ids[1:])
    assert staging.exists(regular_user.id, newest)


async def test_old_unreferenced_files_are_swept_on_stage_and_at_startup(
    test_client, regular_user
):
    song = await _song(None, ".mp3", None)
    cookies = await login(test_client, regular_user)
    old = await _staged(test_client, cookies, "red")
    old_in_draft = await _staged(test_client, cookies, "red")
    old_too = await _staged(test_client, cookies, "red")
    await _draft(test_client, cookies, song.uuid, old_in_draft)
    eight_days = time.time() - 8 * 24 * 3600
    for staged_id in (old, old_in_draft, old_too):
        path = staging.path_of(regular_user.id, staged_id)
        os.utime(path, (eight_days, eight_days))

    await _staged(test_client, cookies, "blue")

    assert not staging.exists(regular_user.id, old)
    assert not staging.exists(regular_user.id, old_too)
    assert staging.exists(regular_user.id, old_in_draft)

    lone = await _staged(test_client, cookies, "red")
    path = staging.path_of(regular_user.id, lone)
    os.utime(path, (eight_days, eight_days))
    async with _TestingSession() as db:
        await staging.sweep_all(db)
    assert not staging.exists(regular_user.id, lone)
    assert staging.exists(regular_user.id, old_in_draft)


async def test_get_draft_drops_a_staged_id_whose_file_is_gone(
    test_client, regular_user
):
    song = await _song(None, ".mp3", None)
    cookies = await login(test_client, regular_user)
    staged_id = await _staged(test_client, cookies, "red")
    await _draft(test_client, cookies, song.uuid, staged_id)
    os.remove(staging.path_of(regular_user.id, staged_id))

    resp = await test_client.get(edit_draft_path(song.uuid), cookies=cookies)

    assert resp.status_code == 200
    assert resp.json()["params"]["artwork"] is None


async def test_get_draft_tolerates_a_bad_artwork_and_old_drafts(
    test_client, regular_user
):
    bad = await _song(None, ".mp3", None)
    old = await _song(None, ".mp3", None)
    async with _TestingSession() as db:
        await crud.upsert_edit_draft(
            db,
            regular_user.id,
            bad.uuid,
            {**PARAMS, "volume": 1.5, "artwork": {"source": "bogus", "value": 3}},
        )
        await crud.upsert_edit_draft(db, regular_user.id, old.uuid, dict(PARAMS))
    cookies = await login(test_client, regular_user)

    bad_resp = await test_client.get(edit_draft_path(bad.uuid), cookies=cookies)
    old_resp = await test_client.get(edit_draft_path(old.uuid), cookies=cookies)

    assert bad_resp.status_code == 200
    assert bad_resp.json()["params"]["artwork"] is None
    assert bad_resp.json()["params"]["volume"] == 1.5
    assert old_resp.status_code == 200
    assert old_resp.json()["params"]["artwork"] is None


async def test_a_save_goes_on_without_a_staged_file_that_is_gone(
    test_client, regular_user
):
    source = await _song(None, ".mp3", "green")
    cookies = await login(test_client, regular_user)
    staged_id = await _staged(test_client, cookies, "red")
    os.remove(staging.path_of(regular_user.id, staged_id))

    await _draft(test_client, cookies, source.uuid, staged_id)
    _, job = await _save(
        test_client,
        cookies,
        source.uuid,
        {"artwork": {"source": "staged", "value": staged_id}},
    )

    assert job["status"] == "done"
    assert job["artwork_failed"] is True
    result = await _get(job["result_song_id"])
    assert _color_of(_embedded(result.file_path)[1]) == "green"


async def test_staging_sweeps_other_users_once_an_hour(
    test_client, regular_user, admin_user, monkeypatch
):
    theirs = await _staged(test_client, await login(test_client, admin_user), "red")
    path = staging.path_of(admin_user.id, theirs)
    eight_days = time.time() - 8 * 24 * 3600
    os.utime(path, (eight_days, eight_days))
    monkeypatch.setattr(staging, "_swept_all", float("-inf"))

    await _staged(test_client, await login(test_client, regular_user), "blue")

    assert not staging.exists(admin_user.id, theirs)
