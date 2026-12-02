"""Download file names: safe on every filesystem, with the file's real extension."""

import os
import re
import unicodedata
from urllib.parse import quote

MAX_NAME = 120
_UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


def safe_name(text: str) -> str:
    """Path separators and reserved characters become '-', control characters go,
    '..' can't survive, and the result is never empty or a dot name."""
    text = unicodedata.normalize("NFC", text or "")
    text = _UNSAFE.sub("-", text)
    while ".." in text:
        text = text.replace("..", ".")
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text or "song"


def song_filename(properties: dict | None, file_path: str) -> str:
    """'<track> - <artist><ext>', capped at 120 characters."""
    p = properties or {}
    ext = os.path.splitext(file_path)[1].lower() or ".mp3"
    track = str(p.get("trackName") or "song")
    artist = str(p.get("artistName") or "")
    stem = safe_name(f"{track} - {artist}" if artist else track)
    return stem[: MAX_NAME - len(ext)].rstrip(" .") + ext


def content_disposition(filename: str) -> str:
    """An attachment header any client reads: an ASCII name plus the UTF-8 one."""
    ascii_name = (
        unicodedata.normalize("NFKD", filename).encode("ascii", "ignore").decode()
        or "song"
    )
    return (
        f'attachment; filename="{ascii_name}"; '
        f"filename*=UTF-8''{quote(filename, safe='')}"
    )
