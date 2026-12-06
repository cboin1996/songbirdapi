"""Pure parts of the Lidarr importer: path safety and tag filling."""

import os

from songbirdapi.lidarr.importer import fill_missing, resolve_track_path


def test_path_rewritten_into_music_dir(tmp_path):
    music = tmp_path / "music"
    (music / "Artist" / "Album").mkdir(parents=True)
    f = music / "Artist" / "Album" / "01 - a.mp3"
    f.write_bytes(b"x")
    got = resolve_track_path("/music/Artist/Album/01 - a.mp3", "/music", str(music))
    assert got == os.path.realpath(f)


def test_path_outside_music_dir_refused(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    (tmp_path / "secret.mp3").write_bytes(b"x")
    assert resolve_track_path("/music/../secret.mp3", "/music", str(music)) is None
    assert resolve_track_path("/etc/passwd", "/music", str(music)) is None


def test_symlink_escape_refused(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    outside = tmp_path / "outside.mp3"
    outside.write_bytes(b"x")
    os.symlink(outside, music / "link.mp3")
    assert resolve_track_path("/music/link.mp3", "/music", str(music)) is None


def test_missing_file_refused(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    assert resolve_track_path("/music/nope.mp3", "/music", str(music)) is None


def test_prefix_must_match_whole_segment(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    assert resolve_track_path("/musicx/a.mp3", "/music", str(music)) is None


ITUNES_TRACK = {
    "trackName": "brutal",
    "artistName": "Olivia Rodrigo",
    "collectionName": "SOUR",
    "collectionId": 1560735414,
    "primaryGenreName": "Pop",
    "releaseDate": "2021-05-21T07:00:00Z",
    "artworkUrl100": "https://is1-ssl.mzstatic.com/a/100x100bb.jpg",
    "trackCount": 11,
}


def test_fill_only_missing_fields():
    props = {
        "trackName": "brutal",
        "artistName": "Olivia Rodrigo",
        "collectionName": "SOUR",
        "primaryGenreName": "Alternative",  # present: must stay
        "releaseDate": "",  # empty: filled
    }
    out = fill_missing(props, ITUNES_TRACK)
    assert out["primaryGenreName"] == "Alternative"
    assert out["releaseDate"] == ITUNES_TRACK["releaseDate"]
    assert out["artworkUrl100"] == ITUNES_TRACK["artworkUrl100"]
    assert out["collectionId"] == ITUNES_TRACK["collectionId"]
    assert out["trackCount"] == 11
    # never changes identity fields
    assert out["trackName"] == "brutal"
    # input not mutated
    assert props["releaseDate"] == ""


def test_fill_with_no_match_changes_nothing():
    props = {"trackName": "a", "artistName": "b"}
    assert fill_missing(props, None) == props
