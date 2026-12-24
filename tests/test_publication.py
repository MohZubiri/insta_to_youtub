from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app import config, db, worker, youtube


@pytest.mark.parametrize("change,expected", [
    ({}, "public"),
    ({"status": {"uploadStatus": "uploaded"}}, "processing"),
    ({"processingDetails": {"processingStatus": "processing"}}, "processing"),
    ({"processingDetails": {}}, "review"),
    ({"processingDetails": {"processingStatus": "failed"}}, "rejected"),
    ({"status": {"uploadStatus": "rejected", "rejectionReason": "copyright"}}, "rejected"),
    ({"status": {"uploadStatus": "processed", "privacyStatus": "private"}}, "private"),
    ({"status": {"uploadStatus": "processed", "privacyStatus": "unlisted"}}, "unlisted"),
    ({"contentDetails": {"regionRestriction": {"allowed": []}}}, "blocked"),
    ({"contentDetails": {"regionRestriction": {"blocked": ["SA"]}}}, "restricted"),
    ({"snippet": {"channelId": "other"}}, "review"),
    ({"id": "other"}, "review"),
])
def test_publication_metadata(monkeypatch, change, expected):
    service = MagicMock()
    monkeypatch.setattr(youtube, "_service", lambda: service)
    request = service.__enter__().videos().list
    request.return_value.execute.return_value = {"items": [{
        "id": "abc", "snippet": {"channelId": "UC1"},
        "status": {"uploadStatus": "processed", "privacyStatus": "public"},
        "contentDetails": {"duration": "PT90S"},
        "processingDetails": {"processingStatus": "succeeded"}, **change,
    }]}
    assert youtube.publication("abc", "UC1")[0] == expected
    assert request.call_args.kwargs["id"] == "abc"
    request.return_value.execute.return_value = {"items": []}
    assert youtube.publication("abc", "UC1")[0] == "missing"


@pytest.fixture
def uploaded() -> Path:
    db.set_setting("channel_id", "UC1")
    db.create_job("ig", "UC1", "name", "@name", "all", "public", False)
    db.insert_videos("UC1", "ig", [dict(media_id="2", shortcode="s", caption="", taken_at="")])
    path = config.DOWNLOADS / "1" / "2.mp4"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"saved")
    db.update_video(1, status="done", file_path=str(path), youtube_id="abc", check_at=0)
    db.update_job(state="finished")
    return path


@pytest.mark.parametrize("state", ["processing", "private", "unlisted", "blocked",
                                   "restricted", "review", "missing", "rejected"])
def test_hold_and_recheck(uploaded, monkeypatch, state):
    monkeypatch.setattr(youtube, "publication", lambda *args: (state, ""))
    worker.verify(db.next_check())
    assert uploaded.is_file()
    assert db.list_videos("review", 1)["videos"][0]["publication"] == state
    assert db.request_check(1)
    assert db.retry_failed() == 0 and db.next_video() is None
    assert db.next_check()["youtube_id"] == "abc"


def test_public_confirmation_after_restart(uploaded, monkeypatch):
    monkeypatch.setattr(youtube, "publication", lambda *args: ("public", ""))
    worker.verify(db.next_check())
    assert uploaded.is_file() and not db.request_check(1)
    db.init_db()
    worker.recover()
    row = db.next_check()
    assert row["check_at"] - row["checked_at"] == 120
    assert db.next_video() is None
    monkeypatch.setattr(worker, "timestamp", lambda: row["check_at"])
    worker.verify(row)
    assert not uploaded.exists() and db.next_check() is None
    assert db.status()["job"]["published"] == 1
    assert db.list_videos("review", 1)["total"] == 0


def test_no_cleanup_when_confirmation_fails(uploaded, monkeypatch):
    mock = MagicMock(side_effect=[("public", ""), youtube.YouTubeConnectionError("offline"),
                                  ("public", ""), ("blocked", "")])
    monkeypatch.setattr(youtube, "publication", mock)
    for _ in range(4):
        worker.verify(db.next_check())
        assert uploaded.is_file()
    assert db.next_check() is None and db.next_video() is None
    db.set_setting("channel_id", "other")
    assert not db.request_check(1)


def test_worker_checks_finished_job(uploaded, monkeypatch):
    from time import monotonic, sleep

    monkeypatch.setattr(youtube, "publication", lambda *args: ("restricted", "region"))
    queue = worker.Worker()
    queue.start()
    try:
        deadline = monotonic() + 3
        while db.next_check() and monotonic() < deadline:
            sleep(0.02)
        assert db.next_check() is None
        assert db.list_videos("review", 1)["videos"][0]["publication"] == "restricted"
        assert uploaded.exists()
    finally:
        queue.close()
