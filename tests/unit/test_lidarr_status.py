"""Plain-language request status from Lidarr queue/release data and Transmission."""

from datetime import datetime, timedelta, timezone

import pytest
from songbirdapi.lidarr.status import (
    check_outcome,
    download_snapshot,
    parse_timeleft,
    progress_milestone,
    summarize_releases,
)

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def release(approved=False, rejections=()):
    return {"approved": approved, "rejections": list(rejections), "title": "x"}


# --- release check --------------------------------------------------------


def test_no_releases():
    reason, summary = check_outcome([])
    assert reason == "no_releases"
    assert summary["releases_found"] == 0
    assert summary["rejections"] == []


def test_all_rejected_with_top_reasons():
    releases = [
        release(rejections=["Not enough seeders: 0. Minimum seeders: 1"]),
        release(
            rejections=["Not enough seeders: 0. Minimum seeders: 1", "Wrong album"]
        ),
        release(rejections=["217.3 MB is larger than maximum allowed 89.2 MB"]),
        release(rejections=["Not enough seeders: 0. Minimum seeders: 1"]),
        release(rejections=["Quality for release FLAC is not wanted in profile"]),
    ]
    reason, summary = check_outcome(releases)
    assert reason == "all_rejected"
    assert summary["releases_found"] == 5
    assert summary["approved"] == 0
    top = summary["rejections"]
    assert top[0] == {"reason": "too few seeders", "count": 3}
    assert len(top) == 3
    assert {r["reason"] for r in top} <= {
        "too few seeders",
        "wrong album",
        "too big",
        "quality not allowed",
    }


def test_available_release_is_not_a_failure():
    reason, summary = check_outcome(
        [release(approved=True), release(rejections=["Wrong album"])]
    )
    assert reason is None
    assert summary["approved"] == 1


def test_unknown_rejection_kept_short():
    summary = summarize_releases([release(rejections=["x" * 300])])
    assert len(summary["rejections"][0]["reason"]) <= 80


# --- timeleft / milestones ------------------------------------------------


@pytest.mark.parametrize(
    "value,seconds",
    [
        ("00:05:30", 330),
        ("1.02:00:00", 93600),
        ("", None),
        (None, None),
        ("junk", None),
    ],
)
def test_parse_timeleft(value, seconds):
    assert parse_timeleft(value) == seconds


@pytest.mark.parametrize(
    "prev,new,hit",
    [(0, 10, None), (10, 30, 25), (20, 80, 75), (75, 99, None), (50, 50, None)],
)
def test_progress_milestone(prev, new, hit):
    assert progress_milestone(prev, new) == hit


# --- download snapshot ----------------------------------------------------


def queue(**kw):
    rec = {
        "status": "downloading",
        "trackedDownloadStatus": "ok",
        "trackedDownloadState": "downloading",
        "size": 100_000_000,
        "sizeleft": 60_000_000,
        "timeleft": "00:02:00",
        "statusMessages": [],
    }
    rec.update(kw)
    return rec


def torrent(**kw):
    t = {
        "status": 4,
        "percentDone": 0.4,
        "rateDownload": 500_000,
        "eta": 120,
        "peersConnected": 7,
        "peersSendingToUs": 3,
        "isStalled": False,
        "error": 0,
        "errorString": "",
        "trackerStats": [{"seederCount": 12}, {"seederCount": -1}],
    }
    t.update(kw)
    return t


def snap(q=None, t=None, prev=None, now=NOW, stall=30):
    return download_snapshot(q, t, prev or {}, now, stall)


def test_progress_from_lidarr_only():
    s = snap(queue())
    assert s["progress"] == 40
    assert s["eta_s"] == 120
    assert s["stalled"] is False
    assert s["failed"] is None
    assert "peers" not in s or s["peers"] is None


def test_torrent_adds_peers_seeders_speed():
    s = snap(queue(), torrent())
    assert s["peers"] == 7
    assert s["seeders"] == 12
    assert s["speed_bps"] == 500_000


def test_transmission_reports_stalled():
    s = snap(queue(), torrent(isStalled=True, peersSendingToUs=0, rateDownload=0))
    assert s["stalled"] is True
    assert s["stalled_since"]
    assert s["problem"]


def test_no_progress_for_stall_window_is_stalled_without_torrent():
    first = snap(queue(), now=NOW)
    later = snap(queue(), prev=first, now=NOW + timedelta(minutes=31))
    assert later["stalled"] is True
    soon = snap(queue(), prev=first, now=NOW + timedelta(minutes=10))
    assert soon["stalled"] is False


def test_progress_clears_stall():
    first = snap(queue(), now=NOW)
    stalled = snap(queue(), prev=first, now=NOW + timedelta(minutes=31))
    moved = snap(
        queue(sizeleft=10_000_000), prev=stalled, now=NOW + timedelta(minutes=32)
    )
    assert moved["stalled"] is False
    assert moved["stalled_since"] is None


def test_no_peers_problem():
    s = snap(
        queue(),
        torrent(
            peersConnected=0,
            peersSendingToUs=0,
            rateDownload=0,
            isStalled=True,
            trackerStats=[{"seederCount": 0}],
        ),
    )
    assert "peer" in s["problem"].lower() or "seed" in s["problem"].lower()


def test_lidarr_warning_message_is_problem():
    s = snap(
        queue(status="warning", errorMessage="Tracker gave HTTP response code 404")
    )
    assert "404" in s["problem"]
    assert s["failed"] is None


def test_import_blocked_messages_are_problem():
    s = snap(
        queue(
            sizeleft=0,
            trackedDownloadState="importBlocked",
            trackedDownloadStatus="warning",
            statusMessages=[
                {
                    "title": "x",
                    "messages": [
                        "One or more tracks expected in this release were not imported or missing from the release"
                    ],
                }
            ],
        )
    )
    assert "missing" in s["problem"]
    assert s["stalled"] is False


def test_download_failed_state_fails():
    s = snap(
        queue(trackedDownloadState="downloadFailed", trackedDownloadStatus="error")
    )
    assert s["failed"] == "download_failed"


@pytest.mark.parametrize("err,fails", [(1, False), (2, True), (3, True)])
def test_torrent_error_codes(err, fails):
    s = snap(queue(), torrent(error=err, errorString="disk full"))
    assert ("disk full" in s["problem"]) is True
    assert (s["failed"] == "download_failed") is fails


def test_complete_download_is_not_stalled():
    first = snap(queue(sizeleft=0), now=NOW)
    later = snap(queue(sizeleft=0), prev=first, now=NOW + timedelta(hours=2))
    assert later["progress"] == 100
    assert later["stalled"] is False


def test_stall_with_peers_but_no_seeders_says_nobody_has_it_all():
    # seen live: 3 peers connected, none sending, trackers report 0 seeders
    s = snap(
        queue(),
        torrent(
            isStalled=True,
            percentDone=0,
            peersConnected=3,
            peersSendingToUs=0,
            rateDownload=0,
            trackerStats=[{"seederCount": 0}],
        ),
    )
    assert s["stalled"] is True
    assert s["problem"] == (
        "no seeders: 3 peers connected but nobody has the whole album; retry to try another release"
    )
