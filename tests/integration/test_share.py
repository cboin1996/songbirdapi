import pytest
from httpx import AsyncClient
from songbirdapi.routes import (
    AUTH_LOGIN,
    download_path,
    share_download_path,
    share_info_path,
    share_song_path,
    song_path,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def login(test_client: AsyncClient, user) -> dict:
    resp = await test_client.post(
        AUTH_LOGIN, json={"username": user.username, "password": "testpass123"}
    )
    return dict(resp.cookies)


async def test_create_share_link(test_client: AsyncClient, regular_user, sample_song):
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(share_song_path(sample_song.uuid), cookies=cookies)
    assert resp.status_code in (200, 201)
    body = resp.json()
    assert "token" in body


async def test_share_info_no_auth(test_client: AsyncClient, regular_user, sample_song):
    cookies = await login(test_client, regular_user)
    create_resp = await test_client.post(
        share_song_path(sample_song.uuid), cookies=cookies
    )
    token = create_resp.json()["token"]

    resp = await test_client.get(share_info_path(token))
    assert resp.status_code == 200
    body = resp.json()
    assert "song_id" in body
    assert "token" in body


async def test_create_share_link_nonexistent_song(
    test_client: AsyncClient, regular_user
):
    cookies = await login(test_client, regular_user)
    resp = await test_client.post(share_song_path("nonexistent"), cookies=cookies)
    assert resp.status_code == 404


async def test_share_info_bad_token(test_client: AsyncClient):
    resp = await test_client.get(share_info_path("badtoken"))
    assert resp.status_code == 404


async def test_create_share_requires_auth(test_client: AsyncClient, sample_song):
    resp = await test_client.post(share_song_path(sample_song.uuid))
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /{token}/download
# ---------------------------------------------------------------------------


async def test_download_shared_bad_token(test_client: AsyncClient):
    resp = await test_client.get(share_download_path("badtoken"))
    assert resp.status_code == 404


async def test_download_shared_no_file(
    test_client: AsyncClient, regular_user, sample_song
):
    # sample_song.file_path is /tmp/test-song.mp3 which doesn't actually exist on disk
    cookies = await login(test_client, regular_user)
    create_resp = await test_client.post(
        share_song_path(sample_song.uuid), cookies=cookies
    )
    assert create_resp.status_code in (200, 201)
    token = create_resp.json()["token"]

    resp = await test_client.get(share_download_path(token))
    # file doesn't exist on disk — expect 404
    assert resp.status_code == 404


async def test_making_a_link_drops_long_expired_ones(
    test_client: AsyncClient, regular_user, sample_song
):
    from datetime import datetime, timedelta, timezone

    from songbirdapi import crud
    from songbirdapi.models import SongShareToken
    from sqlalchemy import update

    from .conftest import _TestingSession

    cookies = await login(test_client, regular_user)
    old, recent = [
        (
            await test_client.post(share_song_path(sample_song.uuid), cookies=cookies)
        ).json()["token"]
        for _ in range(2)
    ]
    now = datetime.now(timezone.utc)
    async with _TestingSession() as db:
        for token, age in ((old, timedelta(days=2)), (recent, timedelta(hours=1))):
            await db.execute(
                update(SongShareToken)
                .where(SongShareToken.token == token)
                .values(expires_at=now - age)
            )
        await db.commit()
    await test_client.post(share_song_path(sample_song.uuid), cookies=cookies)
    async with _TestingSession() as db:
        assert await crud.get_share_token(db, old) is None
        assert await crud.get_share_token(db, recent) is not None
