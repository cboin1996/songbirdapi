"""A shared album or playlist as one zip, streamed as it is built.

Entries are stored (audio doesn't compress), so the zip costs a read and a
write per byte and no CPU. At most MAX_CONCURRENT zips stream at once in this
process; a caller that can't get a slot is told to come back, not queued.
"""

import os
import threading
import zipfile
from dataclasses import dataclass
from typing import Iterator

from .filenames import MAX_NAME, safe_name

MAX_CONCURRENT = 3
MAX_BYTES = 2 * 1024**3
CHUNK = 1024 * 1024
# A visitor that takes longer than this to accept one chunk has stopped
# reading; the zip ends so it can't hold a slot.
SEND_STALL_S = 60.0

_lock = threading.Lock()
_in_use = 0


def try_acquire() -> bool:
    global _in_use
    with _lock:
        if _in_use >= MAX_CONCURRENT:
            return False
        _in_use += 1
        return True


def release() -> None:
    global _in_use
    with _lock:
        _in_use = max(0, _in_use - 1)


def in_use() -> int:
    with _lock:
        return _in_use


def has_slot() -> bool:
    with _lock:
        return _in_use < MAX_CONCURRENT


@dataclass
class Entry:
    name: str
    path: str
    size: int


def entry_names(rows: list[tuple[dict | None, str]]) -> list[str]:
    """'NN - <track> - <artist><ext>' per (properties, file path), in order.

    Sanitised, at most 120 characters, and made unique with ' (2)', ' (3)' …
    (ignoring case, as some filesystems do).
    """
    width = max(2, len(str(len(rows))))
    taken: set[str] = set()
    names = []
    for i, (props, path) in enumerate(rows, start=1):
        p = props or {}
        ext = os.path.splitext(path)[1].lower() or ".mp3"
        track = str(p.get("trackName") or "song")
        artist = str(p.get("artistName") or "")
        stem = safe_name(
            f"{i:0{width}d} - {track}" + (f" - {artist}" if artist else "")
        )
        name, n = None, 1
        while name is None or name.lower() in taken:
            suffix = f" ({n})" if n > 1 else ""
            name = stem[: MAX_NAME - len(ext) - len(suffix)].rstrip(" .") + suffix + ext
            n += 1
        taken.add(name.lower())
        names.append(name)
    return names


def plan(rows: list[tuple[dict | None, str]]) -> list[Entry]:
    """Entries for the files that exist now, with their sizes read from disk."""
    entries = []
    for name, (_, path) in zip(entry_names(rows), rows):
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        entries.append(Entry(name=name, path=path, size=size))
    return entries


class _Sink:
    """A write-only, unseekable stream that hands its bytes to the generator."""

    def __init__(self) -> None:
        self.parts: list[bytes] = []
        self.total = 0

    def write(self, data) -> int:
        b = bytes(data)
        self.parts.append(b)
        self.total += len(b)
        return len(b)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        out = b"".join(self.parts)
        self.parts.clear()
        return out


def stream(entries: list[Entry], stats: dict) -> Iterator[bytes]:
    """The zip's bytes. Each file opens only when its turn comes; one that is
    gone by then is left out. `stats["bytes"]` counts what was produced."""
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED) as z:
        for entry in entries:
            try:
                f = open(entry.path, "rb")
            except OSError:
                continue
            with f:
                info = zipfile.ZipInfo(entry.name)
                info.compress_type = zipfile.ZIP_STORED
                info.file_size = entry.size
                with z.open(info, "w") as out:
                    while chunk := f.read(CHUNK):
                        out.write(chunk)
                        if sink.parts:
                            data = sink.take()
                            stats["bytes"] = sink.total
                            yield data
            if sink.parts:
                stats["bytes"] = sink.total
                yield sink.take()
    stats["bytes"] = sink.total
    tail = sink.take()
    if tail:
        yield tail
