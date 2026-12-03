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


def _tagged(name, track_count, **over):
    return {"trackName": name, "trackCount": track_count, **over}


@pytest.mark.parametrize(
    "songs,total",
    [
        ([_tagged("a", 10)], 10),
        ([_tagged("a", "9"), _tagged("b", 9)], 9),
        # A song with no count of its own doesn't argue with the others.
        ([_tagged("a", 9), {"trackName": "b"}], 9),
        ([_tagged("a", 9, discNumber=1, discCount=1)], 9),
        ([_tagged("a", 9), _tagged("b", 12)], None),
        # Counts are per disc, so the total needs a song from every disc.
        ([_tagged("a", 9, discCount=2)], None),
        (
            [
                _tagged("a", 9, discNumber=1, discCount=2),
                _tagged("b", "7", discNumber="2/2", discCount="2"),
            ],
            16,
        ),
        # The same name on two discs is two tracks.
        (
            [
                _tagged("a", 1, discNumber=1, discCount=2),
                _tagged("a", 1, discNumber=2, discCount=2),
            ],
            2,
        ),
        # A disc whose songs disagree, or hold more than it has.
        (
            [
                _tagged("a", 9, discNumber=1, discCount=2),
                _tagged("b", 8, discNumber=1, discCount=2),
                _tagged("c", 7, discNumber=2, discCount=2),
            ],
            None,
        ),
        (
            [
                _tagged("a", 1, discNumber=1, discCount=2),
                _tagged("b", 1, discNumber=1, discCount=2),
                _tagged("c", 7, discNumber=2, discCount=2),
            ],
            None,
        ),
        # Songs that disagree on how many discs there are.
        (
            [
                _tagged("a", 9, discNumber=1, discCount=2),
                _tagged("b", 7, discNumber=2, discCount=3),
            ],
            None,
        ),
        ([_tagged("a", 9, discNumber="2/2")], None),
        # More rows than the count, or a song twice: a tick could be false.
        ([_tagged("a", 1), _tagged("b", 1)], None),
        ([_tagged("Dreams", 3), _tagged("dreams", 3)], None),
        ([{"trackName": "a"}], None),
        ([None], None),
        ([], None),
    ],
)
def test_a_plain_albums_length_as_its_songs_tags_tell_it(songs, total):
    assert albums.tagged_track_count(songs) == total
