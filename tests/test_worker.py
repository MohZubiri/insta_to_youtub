from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import config, db, instagram, schedule, worker, youtube

SESSION = "https://upload.invalid/session-id"
Stop = Callable[[], bool]


def item(media_id: str, date: str = "2026-01-01") -> db.Row:
    return {"shortcode": "post" + media_id, "media_id": media_id, "caption": "فيديو " + media_id,
            "taken_at": date + " 09:30:00"}


class Transfers:
    def __init__(self) -> None:
        self.videos = [item("99", "2026-01-02"), item("10"), item("2")]
        self.events: list[str] = []
        self.sessions: list[str | None] = []
        self.errors: dict[str, Exception] = {}
        self.on_chunk: Callable[[], None] = lambda: None

    def scan(self, username: str, source: str, progress: Callable[[int], None],
             stop: Stop) -> list[db.Row]:
        assert username == "user" and source == "all"
        self.events.append("scan")
        progress(1)
        assert db.status()["counters"]["scanned"] == 1
        if "scan" in self.errors:
            raise self.errors["scan"]
        return self.videos

    def download(self, code: str, media_id: str, dest: Path, stop: Stop) -> Path:
        assert db.status()["current"]["stage"] == "downloading"
        assert code == "post" + media_id
        self.events.append("get" + media_id)
        if self.events[-1] in self.errors:
            raise self.errors[self.events[-1]]
        path = dest / f"{media_id}.mp4"
        path.write_bytes(b"video")
        return path

    def upload(self, path: Path, body: dict, uri: str | None, on_uri: Callable[[str], None],
               progress: Callable[[int], None], stop: Stop) -> str:
        assert path.read_bytes() == b"video"
        assert body["status"] == {"privacyStatus": "private", "selfDeclaredMadeForKids": True}
        self.sessions.append(uri)
        self.events.append("put" + path.stem)
        if not uri:
            on_uri(SESSION)
        progress(57)
        assert db.status()["current"] == {
            "stage": "uploading", "progress": 57, "caption": "فيديو " + path.stem,
        }
        self.on_chunk()
        if stop():
            raise config.Stopped()
        if self.events[-1] in self.errors:
            raise self.errors[self.events[-1]]
        return "youtube-" + path.stem


@pytest.fixture
def transfers(monkeypatch: pytest.MonkeyPatch) -> Transfers:
    fake = Transfers()
    # Exercise transfers without waiting for a real upload window.
    monkeypatch.setattr(schedule, "DEFAULT", dict(limit=100, minutes=0, start="00:00", end="00:00"))
    monkeypatch.setattr(instagram, "list_videos", fake.scan)
    monkeypatch.setattr(instagram, "download", fake.download)
    monkeypatch.setattr(youtube, "upload", fake.upload)
    monkeypatch.setattr(youtube, "publication", lambda *args: ("private", ""))
    db.set_setting("channel_id", "UCtest")
    db.create_job("user", "UCtest", "قناة", "@test", "all", "private", True)
    return fake


def run_to_end(queue: worker.Worker) -> None:
    for _ in range(12):
        if queue.step() is None:
            break
    assert db.get_job()["state"] == "finished"


def test_scheduled_batch_resumes_without_clicks(transfers, monkeypatch):
    now = datetime(2026, 12, 24, 6, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(worker, "datetime", Clock)
    monkeypatch.setattr(worker, "timestamp", lambda: now.timestamp())
    plan = dict(limit=2, minutes=120, start="09:00", end="23:00")
    db.create_job("user", "UCtest", "channel", "@test", "all", "private", True, plan=plan)
    queue = worker.Worker()
    queue.step()  # Scan.
    queue.step()  # First upload.
    assert queue.step() > 0
    assert db.get_job()["resume_at"] == (now + timedelta(hours=2)).isoformat()
    now += timedelta(minutes=119)
    assert queue.step() > 0
    assert transfers.events == ["scan", "get2", "put2"]
    now += timedelta(minutes=1)
    worker.recover()
    queue = worker.Worker()
    queue.step()
    assert queue.step() > 0
    assert db.get_job()["resume_at"] == (now + timedelta(hours=22)).isoformat()
    now += timedelta(hours=22)
    queue.step()
    queue.step()
    assert db.get_job()["state"] == "finished"
    assert transfers.events == ["scan", "get2", "put2", "get10", "put10", "get99", "put99"]


def test_migrate_existing_queue(transfers: Transfers) -> None:
    db.insert_videos("UCtest", "user", [item("2")])
    original = db.next_video()
    db.pop_setting("select_all")
    with db.connect(write=True) as conn:
        conn.execute("ALTER TABLE videos DROP COLUMN selected")
    db.init_db()
    db.init_db()
    assert db.next_video() == original
    assert db.status()["job"]["select_all"] is True
    run_to_end(worker.Worker())
    assert transfers.events == ["scan", "get2", "put2", "get10", "put10", "get99", "put99"]


def test_manual_selection_and_more_without_rescan(transfers: Transfers) -> None:
    db.create_job("user", "UCtest", "قناة", "@test", "all", "private", True, select_all=False)
    queue = worker.Worker()
    queue.step()
    assert queue.step() is None
    assert transfers.events == ["scan"]
    job = db.status()["job"]
    assert job["state"] == "paused" and job["resume_at"] is None
    assert job["scan_complete"] is True and job["select_all"] is False
    assert job["message"] == "اكتمل الفحص. حدّد الفيديوهات التي تريد نقلها."
    assert db.status()["counters"] == dict(
        total=0, remaining=0, done=0, failed=0, scanned=3, available=3,
    )
    assert db.next_video() is None
    assert db.list_videos("waiting", 1)["total"] == db.list_videos("pending", 1)["total"] == 0
    first, second, third = db.list_videos("available", 1)["videos"]
    assert db.select_videos([third["id"], second["id"]]) == 2
    worker.resume(db.get_job())
    run_to_end(queue)
    assert transfers.events == ["scan", "get10", "put10", "get99", "put99"]
    assert "اختيار المزيد" in db.get_job()["message"]
    assert db.status()["counters"] == dict(
        total=2, remaining=0, done=2, failed=0, scanned=3, available=1,
    )
    assert db.select_videos([first["id"]]) == 1
    worker.resume(db.get_job())
    run_to_end(queue)
    assert transfers.events == ["scan", "get10", "put10", "get99", "put99", "get2", "put2"]
    assert db.get_job()["message"] == "اكتملت معالجة جميع الفيديوهات."
    db.update_job(state="scanning", scan_complete=0)
    run_to_end(queue)
    assert transfers.events[7:] == ["scan"]


def test_manual_job_resets_pending_but_rescan_keeps_queue(transfers: Transfers) -> None:
    db.insert_videos("UCtest", "user", transfers.videos)
    db.update_video(db.next_video()["id"], resumable_uri=SESSION)
    db.create_job("user", "UCtest", "قناة", "@test", "all", "private", True, select_all=False)
    assert db.next_video()["resumable_uri"] == SESSION
    assert db.list_videos("pending", 1)["total"] == 1
    queue = worker.Worker()
    queue.step()
    assert db.get_job()["state"] == "paused"
    video = db.list_videos("available", 1)["videos"][0]
    assert db.select_videos([video["id"]]) == 1
    db.update_job(state="scanning", scan_complete=0)
    transfers.videos.append(item("200"))
    queue.step()
    assert db.get_job()["state"] == "paused"
    assert transfers.events == ["scan", "scan"]
    waiting = db.list_videos("waiting", 1)["videos"]
    available = db.list_videos("available", 1)["videos"]
    assert [v["shortcode"] for v in waiting] == ["post2", "post10"]
    assert {v["shortcode"] for v in available} == {"post99", "post200"}


def test_automatic_scan_includes_previously_unselected(transfers: Transfers) -> None:
    db.insert_videos("UCtest", "user", [item("2"), item("10")], selected=False)
    transfers.videos = [item("10"), item("99")]
    run_to_end(worker.Worker())
    assert transfers.events == ["scan", "get2", "put2", "get10", "put10", "get99", "put99"]


def test_unselect_racing_with_transfer_keeps_started_video_queued(
    transfers: Transfers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = worker.Worker()
    queue.step()
    transfer = queue._transfer

    def unselect_then_transfer(job: db.Row, video: db.Row) -> None:
        assert db.unselect_video(video["id"])
        transfer(job, video)

    monkeypatch.setattr(queue, "_transfer", unselect_then_transfer)
    transfers.errors["get2"] = instagram.InstagramAuthError("انتهت الجلسة")
    queue.step()
    assert db.get_job()["state"] == "paused"
    assert db.next_video()["media_id"] == "2"


def test_retry_selects_failed_video(transfers: Transfers) -> None:
    db.insert_videos("UCtest", "user", [item("2")], selected=False)
    video = db.list_videos("available", 1)["videos"][0]
    db.update_video(video["id"], status="failed")
    assert db.retry_failed(video["id"]) == 1
    assert db.next_video()["id"] == video["id"]


def test_one_at_a_time_oldest_first_and_rescan(transfers: Transfers) -> None:
    queue = worker.Worker()
    queue.step()
    assert db.status()["counters"] == dict(
        total=3, remaining=3, done=0, failed=0, scanned=3, available=0,
    )
    assert queue.step() == 10
    db.set_setting("delay_seconds", "1.5")
    assert queue.step() == 1.5
    run_to_end(queue)
    assert transfers.events == ["scan", "get2", "put2", "get10", "put10", "get99", "put99"]
    assert db.status()["counters"] == dict(
        total=3, remaining=0, done=3, failed=0, scanned=3, available=0,
    )
    assert len(list(config.DOWNLOADS.rglob("*.mp4"))) == 3
    assert db.list_videos("done", 1)["videos"][0]["youtube_id"] == "youtube-2"
    db.update_job(state="scanning", scan_complete=0)
    transfers.videos.append(item("200"))
    run_to_end(queue)
    assert transfers.events[7:] == ["scan", "get200", "put200"]
    assert db.status()["counters"]["done"] == 4


def test_failed_video_keeps_the_delay(transfers: Transfers) -> None:
    transfers.errors["get2"] = instagram.InstagramNotFound("غير موجود")
    queue = worker.Worker()
    assert queue.step() == 0
    assert queue.step() == 10
    assert db.status()["counters"]["failed"] == 1


def test_failure_continues_then_manual_retry(transfers: Transfers) -> None:
    transfers.errors["put2"] = youtube.YouTubeError("تعذّر الرفع")
    queue = worker.Worker()
    run_to_end(queue)
    assert db.status()["counters"] == dict(
        total=3, remaining=0, done=2, failed=1, scanned=3, available=0,
    )
    failed = db.list_videos("failed", 1)["videos"][0]
    assert failed["error"] == "تعذّر الرفع"
    assert db.retry_failed(failed["id"]) == 1
    assert db.next_video()["resumable_uri"] is None
    assert db.get_job()["state"] == "running"
    transfers.errors.clear()
    run_to_end(queue)
    assert transfers.events[-1] == "put2"
    assert transfers.events.count("get2") == 1
    assert db.retry_failed() == 0
    assert db.status()["counters"]["done"] == 3


@pytest.mark.parametrize(("stage", "error", "hours"), [
    ("put2", youtube.YouTubeQuotaExceeded, -1),
    ("put2", youtube.YouTubeUploadLimit, 24),
    ("put2", youtube.YouTubeAuthError, None),
    ("get2", instagram.InstagramRateLimited, 1),
    ("get2", instagram.InstagramAuthError, None),
])
def test_account_pauses(
    transfers: Transfers, stage: str, error: type[Exception], hours: int | None,
) -> None:
    transfers.errors[stage] = error("توقف مؤقت")
    queue = worker.Worker()
    queue.step()
    before = datetime.now(UTC)
    queue.step()
    after = datetime.now(UTC)
    job = db.get_job()
    assert job["state"] == "paused" and job["message"] == "توقف مؤقت"
    assert db.next_video()["media_id"] == "2"
    assert db.status()["counters"] == dict(
        total=3, done=0, remaining=3, failed=0, scanned=3, available=0,
    )
    if stage.startswith("put"):
        assert db.next_video()["resumable_uri"] == SESSION
        assert Path(db.next_video()["file_path"]).exists()
    transfers.errors.clear()
    if hours is None:
        assert job["resume_at"] is None
        assert queue.step() is None
        worker.resume(job)
    else:
        until = datetime.fromisoformat(job["resume_at"])
        if hours == -1:
            assert until == worker.next_quota_reset(before)
        else:
            assert before <= until - timedelta(hours=hours) <= after
        assert queue.step() > 0
        if error is youtube.YouTubeUploadLimit:
            assert db.pop_setting("limit_until:UCtest") == job["resume_at"]
        db.update_job(resume_at=before.isoformat())
    run_to_end(queue)
    if stage.startswith("put"):
        assert transfers.sessions[:2] == [None, SESSION]


@pytest.mark.parametrize(("now", "expected"), [
    ("2026-01-01T07:59:59+00:00", "2026-01-01T08:05:00+00:00"),
    ("2026-07-10T01:00:00+00:00", "2026-07-10T07:05:00+00:00"),
    ("2026-03-08T08:01:00+00:00", "2026-03-09T07:05:00+00:00"),
    ("2026-11-01T07:01:00+00:00", "2026-11-02T08:05:00+00:00"),
])
def test_next_reset_in_los_angeles(now: str, expected: str) -> None:
    assert worker.next_quota_reset(datetime.fromisoformat(now)).isoformat() == expected


def test_interrupted_scan_restarts(transfers: Transfers) -> None:
    transfers.errors["scan"] = instagram.InstagramRateLimited("محاولات كثيرة")
    queue = worker.Worker()
    queue.step()
    assert db.get_job()["state"] == "paused"
    assert db.status()["counters"]["total"] == 0
    assert db.get_job()["scanned"] == 1
    transfers.errors.clear()
    db.update_job(resume_at=datetime.now(UTC).isoformat())
    run_to_end(queue)
    assert transfers.events[:3] == ["scan", "scan", "get2"]


def test_pause_mid_upload_preserves_session(transfers: Transfers) -> None:
    queue = worker.Worker()
    transfers.on_chunk = queue.pause
    queue.step()
    queue.step()
    assert db.get_job()["state"] == "paused"
    assert db.next_video()["resumable_uri"] == SESSION
    assert Path(db.next_video()["file_path"]).is_file()
    transfers.on_chunk = lambda: None
    worker.resume(db.get_job())
    run_to_end(queue)
    assert transfers.events[:4] == ["scan", "get2", "put2", "put2"]
    assert transfers.sessions[:2] == [None, SESSION]


def interrupted_upload(file: Path, session: str | None) -> None:
    worker.Worker().step()
    db.update_video(db.next_video()["id"], status="uploading",
                    file_path=str(file), resumable_uri=session)


def test_restart_sends_same_session(transfers: Transfers, tmp_path: Path) -> None:
    path = tmp_path / "2.mp4"
    path.write_bytes(b"video")
    interrupted_upload(path, SESSION)
    db.init_db()
    worker.recover()
    run_to_end(worker.Worker())
    assert transfers.events[:2] == ["scan", "put2"]
    assert transfers.sessions == [SESSION, None, None]
    assert path.exists()


@pytest.mark.parametrize("status", ["uploading", "downloading"])
def test_recover_without_session(transfers: Transfers, status: str) -> None:
    worker.Worker().step()
    db.update_video(db.next_video()["id"], status=status)
    worker.recover()
    assert db.next_video()["media_id"] == "2"
    run_to_end(worker.Worker())
    assert transfers.sessions == [None] * 3


@pytest.mark.parametrize("missing", [True, False])
def test_lost_upload_is_not_repeated(transfers: Transfers, tmp_path: Path, missing: bool) -> None:
    path = tmp_path / "2.mp4"
    if not missing:
        path.write_bytes(b"video")
    interrupted_upload(path, SESSION)
    transfers.errors["put2"] = youtube.UploadSessionLost("انتهت الجلسة")
    worker.recover()
    queue = worker.Worker()
    run_to_end(queue)
    db.update_job(state="scanning", scan_complete=0)
    run_to_end(queue)
    assert "get2" not in transfers.events
    assert transfers.events.count("put2") == (0 if missing else 1)
    if not missing:
        assert transfers.sessions[0] == SESSION
    failed = db.list_videos("failed", 1)["videos"]
    assert len(failed) == 1 and "تحقّق من القناة" in failed[0]["error"]


def test_connection_failure_streak_pauses(transfers: Transfers) -> None:
    queue = worker.Worker()
    queue.step()
    for media_id in ("2", "10", "99"):
        transfers.errors["get" + media_id] = instagram.InstagramConnectionError("انقطع الاتصال")
        queue.step()
    job = db.get_job()
    assert job["state"] == "paused"
    assert 598 < (datetime.fromisoformat(job["resume_at"]) - datetime.now(UTC)).total_seconds() <= 600
    assert db.status()["counters"]["remaining"] == 1


def test_unexpected_error_is_recorded_and_recoverable(
    transfers: Transfers, caplog: pytest.LogCaptureFixture,
) -> None:
    queue = worker.Worker()
    transfers.errors["put2"] = RuntimeError("private_token")
    queue.step()
    queue.step()
    job = db.get_job()
    assert job["state"] == "error"
    assert "private_token" not in caplog.text + str(job)
    transfers.errors.clear()
    worker.resume(job)
    run_to_end(queue)
    assert transfers.sessions[1] == SESSION


def test_done_is_final_even_when_cleanup_is_interrupted(
    transfers: Transfers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = worker.Worker()
    queue.step()
    real_update = db.update_job

    def fail_after_commit(**fields: object) -> None:
        if fields == {"connection_failures": 0}:
            raise RuntimeError("post-commit failure")
        real_update(**fields)

    with monkeypatch.context() as patch:
        patch.setattr(db, "update_job", fail_after_commit)
        queue.step()
    assert db.get_job()["state"] == "error"
    assert db.status()["counters"]["done"] == 1
    worker.resume(db.get_job())
    run_to_end(queue)
    assert transfers.events.count("put2") == 1


def test_real_worker_stops_during_upload_and_restarts(
    transfers: Transfers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from threading import Event

    entered = Event()
    queue = worker.Worker()

    def hold_chunk() -> None:
        entered.set()
        if not queue.cancel.wait(1):
            raise RuntimeError("timeout")

    transfers.on_chunk = hold_chunk
    queue.start()
    try:
        assert entered.wait(1)
    finally:
        queue.close()
    assert not queue._thread.is_alive()
    assert db.get_job()["state"] == "running"
    assert db.next_video()["resumable_uri"] == SESSION

    finished = Event()
    original_update = db.update_job

    def observe(**fields: object) -> None:
        original_update(**fields)
        if fields.get("state") == "finished":
            finished.set()

    monkeypatch.setattr(db, "update_job", observe)
    db.set_setting("delay_seconds", "0")
    transfers.on_chunk = lambda: None
    restarted = worker.Worker()
    restarted.start()
    try:
        assert finished.wait(1)
    finally:
        restarted.close()
    assert transfers.sessions == [None, SESSION, None, None]
    assert db.status()["counters"]["done"] == 3


def test_wrong_channel_blocks_automatic_resume(transfers: Transfers) -> None:
    db.set_setting("channel_id", "other")
    db.update_job(state="paused", resume_at=datetime.now(UTC).isoformat())
    worker.Worker().step()
    assert db.get_job()["state"] == "paused"
    assert db.get_job()["resume_at"] is None
    assert transfers.events == []
