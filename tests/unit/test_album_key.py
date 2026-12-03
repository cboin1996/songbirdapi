"""The album match key, and the migration's frozen copy of it."""

import importlib.util
from pathlib import Path

import pytest

from songbirdapi import albums

_MIGRATION = (
    Path(__file__).parents[2] / "migrations/versions/7b1e4c2a9d10_album_match_key.py"
)


def _frozen():
    spec = importlib.util.spec_from_file_location("frozen_key", _MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._match_key


@pytest.mark.parametrize(
    "first,second",
    [
        (("Straße", "X"), ("STRASSE", "X")),
        (("Night Drive – EP", "X"), ("Night Drive", "X")),
        (("Night Drive — Single", "X"), ("Night Drive", "X")),
        (("Night‮Drive", "X"), ("NightDrive", "X")),
        (("Abbey Road", "The Beatles"), ("abbey road", "Beatles")),
    ],
)
def test_spellings_share_a_key(first, second):
    assert albums.match_key(*first) == albums.match_key(*second)


@pytest.mark.parametrize(
    "first,second",
    [
        (("- EP", "X"), ("", "X")),
        (("+", "X"), ("÷", "X")),
        (("Альбом", "Группа"), ("Albom", "Gruppa")),
        (("Song", "+"), ("Song", "÷")),
    ],
)
def test_different_albums_keep_different_keys(first, second):
    assert albums.match_key(*first) != albums.match_key(*second)


@pytest.mark.parametrize(
    "name,artist",
    [
        ("Straße", "X"),
        ("Night Drive – EP", "The Ones"),
        ("- EP", "X"),
        ("Альбом", "Группа"),
        ("東京", "アーティスト"),
        ("+", "÷"),
        ("Café & Co.", "Ens"),
        ("Night‮Drive​", "The‍Ones"),
    ],
)
def test_the_migration_keys_like_the_app(name, artist):
    assert _frozen()(name, artist) == albums.match_key(name, artist)
