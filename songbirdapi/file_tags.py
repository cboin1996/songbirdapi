"""The album name and album artist inside an audio file, and nothing else.

songbirdcore's taggers rewrite every tag from a full model and may fetch art;
moving a song between albums needs neither.
"""

import logging
import os

import eyed3
from mutagen.mp4 import MP4
from songbirdcore import itunes

logger = logging.getLogger(__name__)


def write_album_tags(file_path: str, name: str, artist: str) -> bool:
    """False, and logged, when the file couldn't be written: the database
    decides which album a song is on, so the caller carries on."""
    ext = os.path.splitext(file_path)[1].lower()
    try:
        if ext == ".mp3":
            audio = eyed3.load(file_path)
            if audio is None:
                raise ValueError("not an mp3 file")
            if audio.tag is None:
                audio.initTag()
            audio.tag.album = name
            audio.tag.album_artist = artist
            # eyed3 reads ID3 v2.2 but can't write it.
            old = audio.tag.version[:2] == (2, 2)
            audio.tag.save(version=eyed3.id3.ID3_V2_3 if old else None)
        elif ext == ".m4a":
            audio = MP4(file_path)
            audio["\xa9alb"] = [name]
            audio["aART"] = [artist]
            audio.save()
        else:
            return False
        return True
    except Exception:
        logger.exception("could not write album tags to %s", file_path)
        return False


def tagger_for(file_path: str):
    """songbirdcore's tag writer for the file's type, which leaves art alone."""
    if os.path.splitext(file_path)[1].lower() == ".mp3":
        return itunes.mp3ID3TaggerNoArtwork
    return itunes.m4aID3TaggerNoArtwork
