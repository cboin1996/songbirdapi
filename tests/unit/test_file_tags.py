"""Writing the album tags into audio files."""

import eyed3

from songbirdapi.file_tags import write_album_tags


def _id3v22_mp3() -> bytes:
    """An MP3 with an ID3 v2.2 tag (a title), which eyed3 reads but can't save."""
    title = b"\x00Song"
    frame = b"TT2" + len(title).to_bytes(3, "big") + title
    header = b"ID3\x02\x00\x00" + bytes([0, 0, 0, len(frame)])
    audio = b"\xff\xfb\x90\x00" + b"\x00" * 413
    return header + frame + audio


def test_an_id3_v22_file_is_saved_as_v23_with_its_other_tags(tmp_path):
    path = tmp_path / "old.mp3"
    path.write_bytes(_id3v22_mp3())

    assert write_album_tags(str(path), "Album", "Artist") is True

    tag = eyed3.load(str(path)).tag
    assert tag.version == (2, 3, 0)
    assert (tag.title, tag.album, tag.album_artist) == ("Song", "Album", "Artist")
