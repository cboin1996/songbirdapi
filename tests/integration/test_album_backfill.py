"""The albums migration puts every existing song on its album.

This is the one test allowed to run Alembic: the rest of the suite builds its
schema with create_all, which never runs a migration's data step. It migrates a
scratch database to the revision before albums existed, seeds songs as the old
schema stored them, upgrades to head, and reads the albums back.

The parity test puts the same tags through live assignment (the path every tag
write takes) and checks both group the songs the same way, because the
migration repeats the key rules in SQL.
"""

import json
import os
import subprocess
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
from songbirdapi import albums, crud
from songbirdapi.models import Album, Song
from songbirdapi.settings import SongbirdServerConfig
from sqlalchemy import select

from .conftest import _TestingSession

pytestmark = pytest.mark.asyncio(loop_scope="session")

BEFORE_ALBUMS = "d5f6a7b8c9d0"
SCRATCH_DB = "songbirdapi_backfill_test"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _fixtures(tag: str) -> list[tuple[str, dict]]:
    """(label, properties) in creation order. `tag` keeps keys unique per run."""
    itunes_id = str(700_000_000 + int(uuid.UUID(tag).int % 99_999_999))
    return [
        (
            "a1",
            {
                "collectionName": f"Abbey Road {tag}",
                "collectionId": itunes_id,
                "artistName": "The Beatles",
                "trackCount": 17,
            },
        ),
        (
            "a2",
            {
                "collectionName": f"Abbey Road {tag} (Remastered)",
                "collectionId": itunes_id,
                "artistName": "The Beatles",
                "trackCount": 17,
            },
        ),
        (
            "b1",
            {
                "collectionName": f"Bootleg {tag}",
                "collectionId": "",
                "artistName": "The Band",
                "trackCount": 0,
            },
        ),
        (
            "b2",
            {
                "collectionName": f"  BOOTLEG {tag.upper()} ",
                "collectionId": "0",
                "artistName": "the band ",
                "trackCount": 0,
            },
        ),
        (
            "c1",
            {
                "collectionName": f"Collab {tag}",
                "collectionId": "",
                "artistName": "Drake",
            },
        ),
        (
            "c2",
            {
                "collectionName": f"Collab {tag}",
                "collectionId": "",
                "artistName": "Drake feat. Rihanna",
            },
        ),
        (
            "c3",
            {
                "collectionName": f"Collab {tag}",
                "collectionId": "",
                "artistName": "Drake (ft. Future)",
            },
        ),
        (
            "d1",
            {
                "collectionName": f"Discovery {tag}",
                "collectionId": "",
                "artistName": "Daft Punk",
            },
        ),
        (
            "e1",
            {
                "collectionName": f"Hits {tag}",
                "collectionId": "",
                "artistName": "One",
                "collectionArtistName": "Various Artists",
            },
        ),
        (
            "e2",
            {
                "collectionName": f"Hits {tag}",
                "collectionId": "",
                "artistName": "Two",
                "collectionArtistName": "Various Artists",
            },
        ),
        ("f1", {"collectionName": "", "collectionId": "", "artistName": "Nobody"}),
        # Whitespace beyond the space, trimmed as Python's str.strip() does.
        (
            "h1",
            {
                "collectionName": f"Tabbed {tag}\t",
                "collectionId": "",
                "artistName": "Tab",
            },
        ),
        (
            "h2",
            {
                "collectionName": f"\u00a0Tabbed {tag}\u3000",
                "collectionId": "",
                "artistName": "Tab\u00a0",
            },
        ),
        (
            "i1",
            {
                "collectionName": f"Nbsp {tag}",
                "collectionId": "",
                "artistName": "Nina\u00a0feat. X",
            },
        ),
        (
            "i2",
            {"collectionName": f"Nbsp {tag}", "collectionId": "", "artistName": "Nina"},
        ),
        # Track counts: a whole JSON float counts; out of range or junk doesn't.
        (
            "j1",
            {
                "collectionName": f"Float {tag}",
                "collectionId": str(int(itunes_id) + 1),
                "artistName": "F",
                "trackCount": 12.0,
            },
        ),
        (
            "k1",
            {
                "collectionName": f"Huge {tag}",
                "collectionId": str(int(itunes_id) + 2),
                "artistName": "H",
                "trackCount": "2147483648",
            },
        ),
        (
            "l1",
            {
                "collectionName": f"Padded {tag}",
                "collectionId": str(int(itunes_id) + 3),
                "artistName": "P",
                "trackCount": " 9 ",
            },
        ),
        (
            "m1",
            {
                "collectionName": f"Half {tag}",
                "collectionId": str(int(itunes_id) + 4),
                "artistName": "M",
                "trackCount": 9.5,
            },
        ),
        (
            "g1",
            {"collectionName": f"Café {tag}", "collectionId": "", "artistName": "Ens"},
        ),
        (
            "g2",
            {"collectionName": f"Café {tag}", "collectionId": "", "artistName": "Ens"},
        ),
        # An iTunes twin: where parity ends. The backfill keeps the two apart;
        # live assignment turns the plain album into the iTunes one.
        (
            "t1",
            {"collectionName": f"Twin {tag}", "collectionId": "", "artistName": "T"},
        ),
        (
            "t2",
            {
                "collectionName": f"Twin {tag}",
                "collectionId": str(int(itunes_id) + 5),
                "artistName": "T",
                "trackCount": 5,
            },
        ),
    ]


def _expected(tag: str, live: bool = False) -> dict[frozenset, tuple]:
    """Each album as (name, artist, track_count), keyed by the songs on it.
    `live`: as live assignment groups them, which joins iTunes twins."""
    if live:
        twins = {frozenset({"t1", "t2"}): (f"Twin {tag}", "T", 5)}
    else:
        twins = {
            frozenset({"t1"}): (f"Twin {tag}", "T", None),
            frozenset({"t2"}): (f"Twin {tag}", "T", 5),
        }
    return twins | {
        frozenset({"a1", "a2"}): (f"Abbey Road {tag}", "The Beatles", 17),
        frozenset({"b1", "b2"}): (f"Bootleg {tag}", "The Band", None),
        frozenset({"c1", "c2", "c3"}): (f"Collab {tag}", "Drake", None),
        frozenset({"d1"}): (f"Discovery {tag}", "Daft Punk", None),
        frozenset({"e1", "e2"}): (f"Hits {tag}", "Various Artists", None),
        frozenset({"g1", "g2"}): (f"Café {tag}", "Ens", None),
        frozenset({"h1", "h2"}): (f"Tabbed {tag}", "Tab", None),
        frozenset({"i1", "i2"}): (f"Nbsp {tag}", "Nina", None),
        frozenset({"j1"}): (f"Float {tag}", "F", 12),
        frozenset({"k1"}): (f"Huge {tag}", "H", None),
        frozenset({"l1"}): (f"Padded {tag}", "P", 9),
        frozenset({"m1"}): (f"Half {tag}", "M", None),
    }


def _alembic(*args: str) -> None:
    # Settings read the environment ignoring case, so drop every spelling first.
    env = {k: v for k, v in os.environ.items() if k.lower() != "postgres_db"}
    env["postgres_db"] = SCRATCH_DB
    result = subprocess.run(
        ["uv", "run", "alembic", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr[-3000:]


async def _admin_connect(db: str) -> asyncpg.Connection:
    cfg = SongbirdServerConfig()  # pyright: ignore
    return await asyncpg.connect(
        host=cfg.postgres_host,
        port=cfg.postgres_port,
        user=cfg.postgres_user,
        password=cfg.postgres_password,
        database=db,
    )


def _grouping(rows) -> dict[frozenset, tuple]:
    """rows: (label, album_id, name, artist, track_count)."""
    by_album: dict[str, list] = {}
    meta: dict[str, tuple] = {}
    for label, album_id, name, artist, count in rows:
        if album_id is None:
            continue
        by_album.setdefault(album_id, []).append(label)
        meta[album_id] = (name, artist, count)
    return {frozenset(labels): meta[a] for a, labels in by_album.items()}


@pytest.fixture
async def scratch_db():
    admin = await _admin_connect("postgres")
    await admin.execute(f"DROP DATABASE IF EXISTS {SCRATCH_DB} WITH (FORCE)")
    await admin.execute(f"CREATE DATABASE {SCRATCH_DB}")
    yield
    await admin.execute(f"DROP DATABASE IF EXISTS {SCRATCH_DB} WITH (FORCE)")
    await admin.close()


async def test_upgrade_puts_existing_songs_on_albums(scratch_db):
    tag = str(uuid.uuid4())
    _alembic("upgrade", BEFORE_ALBUMS)

    conn = await _admin_connect(SCRATCH_DB)
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    for i, (label, props) in enumerate(_fixtures(tag)):
        await conn.execute(
            "INSERT INTO songs (uuid, url, file_path, properties, created_at)"
            " VALUES ($1, $2, $3, $4::jsonb, $5)",
            label,
            f"https://example.com/{label}",
            f"/tmp/{label}.mp3",
            json.dumps(props),
            start + timedelta(minutes=i),
        )
    # A song link made before links could point at anything else.
    await conn.execute(
        "INSERT INTO users (id, username, email, hashed_password, role)"
        " VALUES ('u1', 'old', 'old@test.com', 'x', 'user')"
    )
    await conn.execute(
        "INSERT INTO song_share_tokens (token, song_id, created_by, expires_at)"
        " VALUES ('old-link', 'a1', 'u1', now() + interval '1 day')"
    )
    await conn.close()

    _alembic("upgrade", "head")
    # The downgrade must undo it cleanly, and a second upgrade give the same albums.
    _alembic("downgrade", BEFORE_ALBUMS)
    _alembic("upgrade", "head")

    conn = await _admin_connect(SCRATCH_DB)
    rows = await conn.fetch(
        "SELECT s.uuid, s.album_id, a.name, a.artist, a.track_count"
        " FROM songs s LEFT JOIN albums a ON a.id = s.album_id"
    )
    album_count = await conn.fetchval("SELECT count(*) FROM albums")
    keys = await conn.fetch("SELECT name, artist, match_key FROM albums")
    merges = await conn.fetchval("SELECT count(*) FROM album_merges")
    links = await conn.fetch(
        "SELECT song_id, album_id, playlist_id FROM song_share_tokens"
        " WHERE token = 'old-link'"
    )
    await conn.close()

    assert [tuple(link) for link in links] == [("a1", None, None)]
    assert _grouping(rows) == _expected(tag)
    assert {r[0] for r in rows if r[1] is None} == {"f1"}
    assert album_count == len(_expected(tag))
    assert merges == 0
    # The migration's frozen copy of the key agrees with the app's.
    assert [k["match_key"] for k in keys] == [
        albums.match_key(k["name"], k["artist"]) for k in keys
    ]


async def test_live_assignment_groups_like_the_backfill(test_client):
    # Parity holds for songs with no iTunes album of the same name. Where there
    # is one (the "t" songs), live assignment joins it and the backfill did not.
    tag = str(uuid.uuid4())
    made: list[tuple[str, str]] = []
    async with _TestingSession() as db:
        for label, props in _fixtures(tag):
            song = Song(
                uuid=str(uuid.uuid4()),
                url=f"https://example.com/{tag}/{label}",
                file_path=f"/tmp/{tag}-{label}.mp3",
                properties=props,
            )
            await crud.insert_song(db, song)
            made.append((label, song.uuid))
    try:
        async with _TestingSession() as db:
            rows = []
            for label, song_id in made:
                song = await crud.get_song(db, song_id)
                album = (
                    await db.execute(select(Album).where(Album.id == song.album_id))
                ).scalar_one_or_none()
                rows.append(
                    (
                        label,
                        song.album_id,
                        album.name if album else None,
                        album.artist if album else None,
                        album.track_count if album else None,
                    )
                )
        assert _grouping(rows) == _expected(tag, live=True)
    finally:
        async with _TestingSession() as db:
            for _, song_id in made:
                await crud.delete_song(db, song_id)
