"""Transmission RPC client: live torrent detail for requests, and taking out
a dropped torrent that never downloaded a byte (never its files).

Only ``torrent-get`` is ever sent. Uses the legacy request format, which
Transmission 2.x-4.x all accept (and which Lidarr itself uses).
"""

import asyncio

import requests

TIMEOUT = (3, 10)
FIELDS = [
    "hashString",
    "status",
    "percentDone",
    "rateDownload",
    "eta",
    "peersConnected",
    "peersSendingToUs",
    "webseedsSendingToUs",
    "isStalled",
    "error",
    "errorString",
    "leftUntilDone",
    "sizeWhenDone",
    "activityDate",
    "trackerStats",
    "downloadedEver",
    "haveValid",
    "haveUnchecked",
]
_SESSION_HEADER = "X-Transmission-Session-Id"


class TransmissionUnavailable(Exception):
    pass


class TransmissionClient:
    def __init__(self, url: str, session=None):
        self.url = url
        self.session = session or requests.Session()
        self._sid = ""

    def _post(self, body: dict) -> dict:
        for _ in range(2):  # second try after a 409 hands us a session id
            try:
                resp = self.session.request(
                    "POST",
                    self.url,
                    json=body,
                    headers={_SESSION_HEADER: self._sid},
                    timeout=TIMEOUT,
                )
            except requests.RequestException as exc:
                raise TransmissionUnavailable(str(exc)) from exc
            if resp.status_code == 409:
                self._sid = resp.headers.get(_SESSION_HEADER, "")
                continue
            if resp.status_code != 200:
                raise TransmissionUnavailable(f"transmission http {resp.status_code}")
            try:
                data = resp.json()
            except ValueError as exc:
                raise TransmissionUnavailable("transmission sent no json") from exc
            if not isinstance(data, dict) or data.get("result") != "success":
                raise TransmissionUnavailable(
                    f"transmission: {data.get('result') if isinstance(data, dict) else data}"
                )
            return data.get("arguments") or {}
        raise TransmissionUnavailable("transmission session handshake failed")

    async def torrents(self, hashes: list[str]) -> dict[str, dict]:
        """Torrents by lower-case info hash. Unknown hashes are simply absent."""
        ids = sorted({h.lower() for h in hashes if h})
        if not ids:
            return {}
        args = await asyncio.to_thread(
            self._post,
            {"method": "torrent-get", "arguments": {"ids": ids, "fields": FIELDS}},
        )
        return {
            t["hashString"].lower(): t
            for t in args.get("torrents") or []
            if isinstance(t, dict) and t.get("hashString")
        }

    async def remove_empty(self, info_hash: str) -> bool:
        """Remove a torrent that has no data at all; True when removed.

        Checked just before removing: any byte downloaded, verified or not,
        keeps it. ``delete-local-data`` is always false, so even then no
        file could be deleted.
        """
        h = info_hash.lower()
        t = (await self.torrents([h])).get(h)
        if t is None or any(
            t.get(k)
            for k in ("downloadedEver", "haveValid", "haveUnchecked", "percentDone")
        ):
            return False
        await asyncio.to_thread(
            self._post,
            {
                "method": "torrent-remove",
                "arguments": {"ids": [h], "delete-local-data": False},
            },
        )
        return True
