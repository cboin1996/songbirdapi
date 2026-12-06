"""Turn Lidarr and Transmission data into plain-language request status.

Pure functions: no I/O, so every rule here is unit tested.
"""

import re
from collections import Counter
from datetime import datetime

MILESTONES = (25, 50, 75)
_REASON_MAX = 80

# Lidarr rejection strings carry numbers; group them into a few plain reasons.
_REJECTIONS = [
    (re.compile(r"not enough seeders", re.I), "too few seeders"),
    (re.compile(r"larger than maximum", re.I), "too big"),
    (re.compile(r"smaller than minimum", re.I), "too small"),
    (
        re.compile(
            r"wrong album|unable to parse|artist name mismatch|unknown artist", re.I
        ),
        "wrong album",
    ),
    (re.compile(r"not wanted in profile|quality", re.I), "quality not allowed"),
    (re.compile(r"cutoff", re.I), "already have this quality"),
    (re.compile(r"blocklist", re.I), "blocklisted"),
    (re.compile(r"too old|\bage\b", re.I), "too old"),
]


def _reason(text: str) -> str:
    for pattern, plain in _REJECTIONS:
        if pattern.search(text):
            return plain
    text = " ".join(str(text).split())
    return text if len(text) <= _REASON_MAX else text[: _REASON_MAX - 1] + "…"


def summarize_releases(releases: list[dict]) -> dict:
    approved = sum(1 for r in releases if r.get("approved"))
    counts: Counter[str] = Counter()
    for r in releases:
        if r.get("approved"):
            continue
        # each release counts once per plain reason
        counts.update({_reason(x) for x in r.get("rejections") or []})
    return {
        "releases_found": len(releases),
        "approved": approved,
        "rejections": [{"reason": k, "count": v} for k, v in counts.most_common(3)],
    }


def check_outcome(releases: list[dict]) -> tuple[str | None, dict]:
    """(failure reason or None, summary) for a live release check."""
    summary = summarize_releases(releases)
    if summary["releases_found"] == 0:
        return "no_releases", summary
    if summary["approved"] == 0:
        return "all_rejected", summary
    return None, summary


def parse_timeleft(value) -> int | None:
    """Lidarr's ``timeleft`` ("hh:mm:ss" or "d.hh:mm:ss") in seconds."""
    if not value or not isinstance(value, str):
        return None
    m = re.fullmatch(r"(?:(\d+)\.)?(\d+):(\d{2}):(\d{2})(?:\.\d+)?", value.strip())
    if not m:
        return None
    days, h, mi, s = (int(x) if x else 0 for x in m.groups())
    return ((days * 24 + h) * 60 + mi) * 60 + s


def progress_milestone(prev: int | None, new: int | None) -> int | None:
    """Highest 25/50/75 mark crossed going from prev to new, if any."""
    prev, new = prev or 0, new or 0
    crossed = [m for m in MILESTONES if prev < m <= new]
    return crossed[-1] if crossed else None


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def _seeders(torrent: dict) -> int | None:
    counts = [
        t.get("seederCount")
        for t in torrent.get("trackerStats") or []
        if isinstance(t.get("seederCount"), int) and t.get("seederCount") >= 0
    ]
    return max(counts) if counts else None


def download_snapshot(
    queue: dict | None,
    torrent: dict | None,
    prev: dict,
    now: datetime,
    stall_minutes: int,
) -> dict:
    """Progress, speed, peers, stall and problems for one download.

    ``prev`` is the last snapshot (the request's ``detail``); it carries
    ``progress_at``, when progress last changed, which drives stall detection
    when Transmission isn't configured.
    """
    out: dict = {
        "progress": prev.get("progress"),
        "eta_s": None,
        "speed_bps": None,
        "peers": None,
        "seeders": None,
        "stalled": False,
        "stalled_since": None,
        "problem": None,
        "failed": None,
    }
    problems: list[str] = []

    if queue:
        size, left = queue.get("size") or 0, queue.get("sizeleft")
        if size > 0 and isinstance(left, (int, float)):
            out["progress"] = max(0, min(100, round(100 * (size - left) / size)))
        out["eta_s"] = parse_timeleft(queue.get("timeleft"))
        state = queue.get("trackedDownloadState") or ""
        if state in ("downloadFailed", "downloadFailedPending"):
            out["failed"] = "download_failed"
        if queue.get("errorMessage"):
            problems.append(str(queue["errorMessage"]))
        if state in ("importBlocked", "importFailed") or queue.get(
            "trackedDownloadStatus"
        ) in ("warning", "error"):
            for block in queue.get("statusMessages") or []:
                problems.extend(str(m) for m in (block.get("messages") or [])[:2])

    if torrent:
        # the torrent client is live; Lidarr's queue lags a refresh behind
        pct = torrent.get("percentDone")
        if isinstance(pct, (int, float)):
            out["progress"] = max(0, min(100, round(pct * 100)))
        out["speed_bps"] = torrent.get("rateDownload")
        eta = torrent.get("eta")
        if isinstance(eta, int) and eta >= 0:
            out["eta_s"] = eta
        out["peers"] = torrent.get("peersConnected")
        out["seeders"] = _seeders(torrent)
        err = torrent.get("error") or 0
        if err:
            msg = torrent.get("errorString") or "torrent error"
            problems.append(("tracker warning: " if err == 1 else "") + msg)
            if err in (2, 3):
                out["failed"] = "download_failed"

    progress = out["progress"]
    complete = progress is not None and progress >= 100
    moved = progress != prev.get("progress")
    progress_at = (
        now if moved or not prev.get("progress_at") else _parse(prev["progress_at"])
    )
    out["progress_at"] = _iso(progress_at or now)

    if not complete and out["failed"] is None:
        stalled = False
        if torrent and torrent.get("isStalled"):
            stalled = True
        elif (
            not moved
            and progress_at
            and (now - progress_at).total_seconds() >= stall_minutes * 60
        ):
            sending = (torrent or {}).get("peersSendingToUs") or 0
            stalled = sending == 0
        if stalled:
            out["stalled"] = True
            out["stalled_since"] = prev.get("stalled_since") or _iso(now)
            if torrent and not torrent.get("peersConnected"):
                seeds = out["seeders"]
                problems.append(
                    "no peers to download from"
                    + (f" ({seeds} seeders reported)" if seeds is not None else "")
                )
            elif out["seeders"] == 0:
                peers = torrent.get("peersConnected")
                problems.append(
                    f"no seeders: {peers} {'peer' if peers == 1 else 'peers'} "
                    "connected but nobody has the whole album; "
                    "retry to try another release"
                )
            else:
                problems.append("download is stalled: no progress")

    out["problem"] = "; ".join(dict.fromkeys(problems)) or None
    return out
