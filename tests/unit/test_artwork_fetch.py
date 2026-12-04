"""The safe art fetch below the routes: which address it connects to, which it
refuses, and that its time limit holds against a host that trickles bytes."""

import socket
import threading
import time

import pytest
import urllib3
from songbirdapi import artwork


class _Refused(Exception):
    pass


def test_it_connects_to_the_checked_address_and_checks_tls_against_the_host(
    monkeypatch,
):
    seen = {}

    class Connection:
        def __init__(self, ip, **kwargs):
            seen.update(ip=ip, **kwargs)

        def connect(self):
            raise OSError("stop here")

        def close(self):
            pass

    monkeypatch.setattr(artwork, "_resolve", lambda host, port: ["93.184.216.34"])
    monkeypatch.setattr(urllib3.connection, "HTTPSConnection", Connection)

    with pytest.raises(artwork.ArtworkError):
        artwork.fetch_image("https://art.example.com/a.jpg")

    assert seen["ip"] == "93.184.216.34"
    assert seen["server_hostname"] == "art.example.com"
    assert seen["assert_hostname"] == "art.example.com"


@pytest.mark.parametrize(
    "address",
    ["::127.0.0.1", "64:ff9b::7f00:1", "64:ff9b::a00:1", "2002:0a00:0001::1"],
)
def test_ipv6_forms_of_private_addresses_are_refused(monkeypatch, address):
    monkeypatch.setattr(artwork, "_resolve", lambda host, port: [address])

    with pytest.raises(artwork.UnsafeUrl):
        artwork.fetch_image("https://art.example.com/a.jpg")


def test_a_host_that_trickles_bytes_is_cut_off_at_the_deadline(monkeypatch):
    ours, theirs = socket.socketpair()
    stop = threading.Event()

    def trickle():
        try:
            theirs.recv(4096)
            theirs.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
            while not stop.wait(0.05):
                theirs.sendall(b"x")
        except OSError:
            pass

    class Connection(urllib3.connection.HTTPConnection):
        def __init__(self, ip, **kwargs):
            super().__init__("art.example.com")

        def connect(self):
            self.sock = ours

    threading.Thread(target=trickle, daemon=True).start()
    monkeypatch.setattr(artwork, "_resolve", lambda host, port: ["93.184.216.34"])
    monkeypatch.setattr(urllib3.connection, "HTTPSConnection", Connection)
    monkeypatch.setattr(artwork, "ART_DEADLINE", 0.5)
    started = time.monotonic()
    try:
        with pytest.raises(artwork.ArtworkError, match="too long"):
            artwork.fetch_image("https://art.example.com/a.jpg")
    finally:
        stop.set()
        theirs.close()

    assert time.monotonic() - started < 3


@pytest.mark.parametrize(
    "url, expected",
    [
        ("/v1/songs/abc/artwork/full/0", True),
        ("https://songbird.example.com/v1/songs/abc/artwork/thumb", True),
        ("https://cdn.example.com/v1/images/cover.jpg", False),
        ("https://is1-ssl.mzstatic.com/a/100x100bb.jpg", False),
    ],
)
def test_only_the_api_art_routes_count_as_its_own_art(url, expected):
    assert artwork.is_api_art_url(url) is expected
