"""Song art: fetching it from a URL, decoding it, storing it and embedding it
in the audio file.

Every art URL the API fetches goes through `fetch_image` and every image it
decodes through `render`, so neither can be aimed at the server's own network
or fed an image built to exhaust its memory.
"""

import asyncio
import http.client
import io
import ipaddress
import logging
import os
import re
import shutil
import socket
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from typing import Iterator
from urllib.parse import urljoin, urlsplit

import urllib3
from mutagen.id3 import APIC, ID3, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4Cover

logger = logging.getLogger("uvicorn.error")

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_REDIRECTS = 3
CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 10.0
# The whole art step of a save, fetch and decode together.
ART_DEADLINE = 30.0
FULL_SIZE = 600
THUMB_SIZE = 200
_REDIRECTS = {301, 302, 303, 307, 308}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_V4_COMPATIBLE = ipaddress.ip_network("::/96")

# Art has its own threads: a slow host must not tie up the ones logins hash
# passwords on. Decoding is capped separately, as each can take a few hundred MB.
_fetch_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="art-fetch")
_render_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="art-render")

_MAGIC = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"RIFF")


class ArtworkError(ValueError):
    """The art couldn't be fetched or decoded. Safe to show its message."""


class UnsupportedFormat(ArtworkError):
    """Not an image type the API takes."""


class UnsafeUrl(ArtworkError):
    """A URL the API refuses to fetch."""


# --- URLs -----------------------------------------------------------------


_API_ART_PATH = re.compile(
    r"^/v1/(songs/[^/]+/artwork|share/.+/artwork|edit/staged-artwork)(/|$)"
)


def is_api_art_url(url: str | None) -> bool:
    """The API's own art URL (relative, or one of its art routes on any
    origin), as old drafts saved it. Such a value means "the art the song
    already has"."""
    if not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return not parts.scheme or bool(_API_ART_PATH.match(parts.path))


def _refused(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        # IPv6 forms that carry an IPv4 address are judged by it.
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip.sixtofour:
            ip = ip.sixtofour
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip in _V4_COMPATIBLE:
            return True
    # is_global is False for loopback, private, link-local, ULA, CGNAT
    # (100.64/10), documentation and reserved ranges.
    return not ip.is_global or ip.is_multicast


def _split(url: str) -> tuple[str, int]:
    """(host, port) of a URL the API may fetch, refusing it otherwise."""
    try:
        parts = urlsplit(url)
        port = parts.port or 443
    except ValueError:
        raise UnsafeUrl("not a valid URL")
    if parts.scheme != "https":
        raise UnsafeUrl("artwork URLs must be https")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host or parts.username or parts.password:
        raise UnsafeUrl("not a valid URL")
    if host == "localhost" or host.endswith(".localhost"):
        raise UnsafeUrl("artwork URL points at a private address")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and _refused(literal):
        raise UnsafeUrl("artwork URL points at a private address")
    return host, port


def canonical_url(url: str) -> str:
    """An iTunes art URL at the size `artworkUrl100` names."""
    return re.sub(r"/\d+x\d+bb(?=\.)", "/100x100bb", url)


def check_url(url: str) -> None:
    """Refuse at request time what can be refused without DNS: anything but
    https, credentials in the URL, localhost and private address literals.
    The fetch checks every hop again after resolving it."""
    _split(url)


# --- fetching -------------------------------------------------------------


def _resolve(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ArtworkError("artwork host not found")
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _get_once(
    url: str, ip: str, host: str, port: int, deadline: float
) -> tuple[int, dict, Iterator[bytes]]:
    """One GET to `ip`, with TLS checked against `host`. Connecting to the
    address that was checked, rather than resolving again, means DNS can't
    answer differently the second time. At `deadline` the socket is shut
    down, so a host that trickles bytes can't hold the thread."""
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    conn = urllib3.connection.HTTPSConnection(
        ip,
        port=port,
        server_hostname=host,
        assert_hostname=host,
        timeout=CONNECT_TIMEOUT,
    )
    watchdog = None

    def finish() -> None:
        if watchdog:
            watchdog.cancel()
        conn.close()

    try:
        conn.connect()
        sock = conn.sock
        sock.settimeout(READ_TIMEOUT)

        def cut() -> None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        watchdog = threading.Timer(max(0.0, deadline - time.monotonic()), cut)
        watchdog.daemon = True
        watchdog.start()
        conn.request(
            "GET",
            path,
            headers={"Host": host if port == 443 else f"{host}:{port}"},
            preload_content=False,
            decode_content=True,
        )
        resp = conn.getresponse()
    except BaseException:
        finish()
        raise
    headers = {k.lower(): v for k, v in resp.headers.items()}

    def chunks() -> Iterator[bytes]:
        try:
            yield from resp.stream(64 * 1024)
        finally:
            resp.close()
            finish()

    return resp.status, headers, chunks()


def _close(body: Iterator[bytes]) -> None:
    close = getattr(body, "close", None)
    if close:
        close()


def _open(url: str, deadline: float) -> tuple[int, dict, Iterator[bytes]]:
    """GET a URL at the first of its host's addresses that answers, after
    checking every one of them."""
    host, port = _split(url)
    addresses = _resolve(host, port)
    if not addresses or any(
        _refused(ipaddress.ip_address(a.split("%")[0])) for a in addresses
    ):
        raise UnsafeUrl("artwork URL points at a private address")
    for address in addresses[:-1]:
        try:
            return _get_once(url, address, host, port, deadline)
        except (urllib3.exceptions.HTTPError, OSError):
            if time.monotonic() >= deadline:
                break
    return _get_once(url, addresses[-1], host, port, deadline)


def _fetch(url: str, deadline: float) -> bytes:
    for _ in range(MAX_REDIRECTS + 1):
        status, headers, body = _open(url, deadline)
        if status in _REDIRECTS:
            _close(body)
            location = headers.get("location")
            if not location:
                raise ArtworkError("redirect without a location")
            url = urljoin(url, location)
            continue
        if status != 200:
            _close(body)
            raise ArtworkError(f"artwork URL answered {status}")
        data = bytearray()
        for chunk in body:
            data += chunk
            if len(data) > MAX_IMAGE_BYTES:
                _close(body)
                raise ArtworkError("artwork is larger than 10 MB")
            if time.monotonic() >= deadline:
                _close(body)
                raise ArtworkError("artwork took too long")
        # A body cut off by the deadline can end like a complete one.
        if time.monotonic() >= deadline:
            raise ArtworkError("artwork took too long")
        return bytes(data)
    raise ArtworkError("too many redirects")


def fetch_image(url: str) -> bytes:
    """The bytes at an https URL on a public address: at most MAX_REDIRECTS
    redirects, each checked like the first, at most MAX_IMAGE_BYTES read and
    at most ART_DEADLINE spent. Every failure is an ArtworkError. Blocking:
    call it off the event loop."""
    deadline = time.monotonic() + ART_DEADLINE
    try:
        return _fetch(url, deadline)
    except ArtworkError:
        raise
    except (
        urllib3.exceptions.HTTPError,
        http.client.HTTPException,
        OSError,
        ValueError,
    ) as exc:
        if time.monotonic() >= deadline:
            raise ArtworkError("artwork took too long") from None
        raise ArtworkError(f"could not fetch artwork: {type(exc).__name__}") from None


# --- decoding -------------------------------------------------------------


def render(data: bytes) -> tuple[bytes, bytes]:
    """(full, thumb) JPEG bytes from an image file's bytes. The size is read
    before any pixel is decoded. Blocking: call it off the event loop."""
    from PIL import Image

    if not any(data.startswith(m) for m in _MAGIC):
        raise UnsupportedFormat("Unsupported image format")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            img = Image.open(io.BytesIO(data))
            width, height = img.size
            if width * height > MAX_PIXELS:
                raise ArtworkError("image is larger than 40 megapixels")
            if img.format == "JPEG":
                img.draft("RGB", (FULL_SIZE, FULL_SIZE))
            img = img.convert("RGB")
        except ArtworkError:
            raise
        except (Exception, Image.DecompressionBombWarning) as exc:
            raise ArtworkError(f"could not read image: {exc}") from None
    out = []
    for size in (FULL_SIZE, THUMB_SIZE):
        copy = img.copy()
        copy.thumbnail((size, size), Image.LANCZOS)
        buf = io.BytesIO()
        copy.save(buf, "JPEG")
        out.append(buf.getvalue())
    return out[0], out[1]


async def render_async(data: bytes) -> tuple[bytes, bytes]:
    """`render` on the decode threads."""
    return await asyncio.get_running_loop().run_in_executor(_render_pool, render, data)


async def fetch_and_render(url: str) -> tuple[bytes, bytes]:
    """(full, thumb) for an art URL, within the art step's deadline."""

    async def work() -> tuple[bytes, bytes]:
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(_fetch_pool, fetch_image, url)
        return await render_async(data)

    try:
        return await asyncio.wait_for(work(), ART_DEADLINE)
    except asyncio.TimeoutError:
        raise ArtworkError("artwork took too long")


# --- storing --------------------------------------------------------------


def art_dir(song_uuid: str, artwork_dir: str) -> str:
    return os.path.join(artwork_dir, song_uuid)


def write_art(
    song_uuid: str, full: bytes, thumb: bytes, artwork_dir: str, suffix: str = ""
) -> tuple[str, str]:
    """Write the song's art into its own folder; returns (thumb, full). With
    a suffix the files are written beside the live ones, for `swap_in` once
    the save has committed."""
    folder = art_dir(song_uuid, artwork_dir)
    os.makedirs(folder, exist_ok=True)
    thumb_path = os.path.join(folder, "thumb.jpg")
    full_path = os.path.join(folder, "full.jpg")
    for path, data in ((thumb_path, thumb), (full_path, full)):
        with open(path + suffix, "wb") as f:
            f.write(data)
    return thumb_path, full_path


def swap_in(paths: tuple[str, str], suffix: str) -> None:
    for path in paths:
        os.replace(path + suffix, path)


def discard(paths: tuple[str, str], suffix: str) -> None:
    for path in paths:
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


def remove_art_dir(song_uuid: str, artwork_dir: str) -> None:
    shutil.rmtree(art_dir(song_uuid, artwork_dir), ignore_errors=True)


def copy_artwork(
    src_thumb: str | None, src_full: str | None, new_uuid: str, artwork_dir: str
) -> tuple[str | None, str | None]:
    """Copy a song's art files into the new song's own folder, so replacing the
    source's art later changes nothing behind the copy's (immutable) art URLs."""
    song_dir = art_dir(new_uuid, artwork_dir)
    out: list[str | None] = []
    for src, name in ((src_thumb, "thumb.jpg"), (src_full, "full.jpg")):
        if src and os.path.exists(src):
            os.makedirs(song_dir, exist_ok=True)
            dst = os.path.join(song_dir, name)
            shutil.copyfile(src, dst)
            out.append(dst)
        else:
            out.append(src)
    return out[0], out[1]


def read_art(path: str | None) -> bytes | None:
    if path and os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    return None


def next_version(previous: int | None) -> int:
    """An art version later than `previous`, as crud.update_song_artwork sets."""
    return max(int(time.time() * 1000), (previous or 0) + 1)


async def store_artwork_from_bytes(
    song_uuid: str, data: bytes, artwork_dir: str
) -> tuple[str | None, str | None]:
    """Decode an image and store it as the song's art. Raises ArtworkError."""
    full, thumb = await render_async(data)
    return await asyncio.to_thread(write_art, song_uuid, full, thumb, artwork_dir)


# --- embedding ------------------------------------------------------------


def embed(file_path: str, jpeg: bytes) -> None:
    """Put the picture in the audio file as its front cover, replacing any.
    Raises on failure."""
    ext = os.path.splitext(file_path)[1].lower()
    if ext == ".mp3":
        try:
            tags = ID3(file_path)
        except ID3NoHeaderError:
            tags = ID3()
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=jpeg))
        tags.save(file_path)
    elif ext == ".m4a":
        audio = MP4(file_path)
        audio["covr"] = [MP4Cover(jpeg, imageformat=MP4Cover.FORMAT_JPEG)]
        audio.save()
    else:
        raise ArtworkError(f"can't embed art in a {ext} file")
