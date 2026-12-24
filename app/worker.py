import fcntl
import logging
import threading
from contextlib import suppress
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from time import monotonic, time as timestamp
from typing import BinaryIO
from zoneinfo import ZoneInfo

from . import config, db, instagram, youtube

PACIFIC = ZoneInfo("America/Los_Angeles")
ACTIVE = ("scanning", "running")
LOST_SESSION = (
    "فُقدت جلسة الرفع أو ملف الفيديو. قد يكون الفيديو قد رُفع بالفعل، "
    "تحقّق من القناة قبل إعادة المحاولة."
)
CHANNEL_CHANGED = "أعِد ربط قناة يوتيوب المحددة لهذه المهمة قبل المتابعة."
ACCOUNT_ERRORS = (
    youtube.YouTubeQuotaExceeded, youtube.YouTubeUploadLimit, youtube.YouTubeAuthError,
    instagram.InstagramRateLimited, instagram.InstagramAuthError,
)
CONNECTION_ERRORS = (
    instagram.InstagramConnectionError, youtube.YouTubeConnectionError,
    ConnectionError, TimeoutError,
)


def next_quota_reset(now: datetime) -> datetime:
    tomorrow = now.astimezone(PACIFIC).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(0, 5), PACIFIC).astimezone(UTC)


def resume_time(error: Exception, now: datetime) -> datetime | None:
    if isinstance(error, youtube.YouTubeQuotaExceeded):
        return next_quota_reset(now)
    if isinstance(error, youtube.YouTubeUploadLimit):
        return now + timedelta(days=1)
    if isinstance(error, instagram.InstagramRateLimited):
        return now + timedelta(hours=1)
    return None


def _existing_file(video: db.Row) -> Path | None:
    if video["file_path"]:
        path = Path(video["file_path"])
        with suppress(FileNotFoundError):
            if path.is_file() and path.stat().st_size > 0:
                return path
    return None


def recover() -> None:
    for video in db.interrupted_videos():
        if video["resumable_uri"] and not _existing_file(video):
            db.update_video(video["id"], status="failed", error=LOST_SESSION)
        elif video["status"] != "pending":
            db.update_video(video["id"], status="pending")


def _pause(message: str, until: datetime | None = None) -> None:
    db.update_job(state="paused", message=message, connection_failures=0,
                  resume_at=until.isoformat() if until else None)


def _wait_for_slot(job: db.Row, downloaded: int | None = None) -> float:
    now = datetime.now(UTC)
    slot, message = db.next_upload(job, now)
    if slot <= now:
        return 0
    if downloaded is not None:
        db.update_video(downloaded, status="pending")
    _pause(message, slot)
    return min(60, (slot - now).total_seconds())


def resume(job: db.Row) -> None:
    if job["scan_complete"]:
        db.update_job(state="running", message="", resume_at=None)
    else:
        db.update_job(state="scanning", scanned=0, message="", resume_at=None)


def _report_unexpected(error: Exception) -> None:
    # Never include provider exceptions, HTTP requests or local paths in diagnostics.
    kind = type(error).__name__
    logging.error("خطأ غير متوقع في عامل النقل (%s)", kind)
    db.update_job(state="error", message=f"تعذّر إكمال المهمة بسبب خطأ غير متوقع ({kind}).",
                  resume_at=None)


def _delay() -> float:
    try:
        return max(0.0, min(float(db.get_setting("delay_seconds", "10")), 86400))
    except ValueError:
        return 10


def verify(video: db.Row) -> None:
    """Only verify an existing upload. Never put it back into the upload queue."""
    try:
        state, note = youtube.publication(video["youtube_id"], video["channel_id"])
    except youtube.YouTubeConnectionError as error:
        state, note = "retrying", str(error)
    except youtube.YouTubeError as error:
        state, note = "review", str(error)
    except Exception as error:
        logging.error("تعذّر فحص النشر (%s)", type(error).__name__)
        state, note = "review", "تعذّر فحص النشر. أعد الفحص لاحقًا."

    delay = None
    if state in ("processing", "missing", "retrying"):
        if video["checks"] >= 9:
            state, note = "review", note or "لم تكتمل المعالجة. أعد الفحص لاحقًا."
        else:
            delay = min(30 * 2 ** video["checks"], 600)
    if state == "public" and video["file_path"]:
        if video["publication"] != "confirming" or timestamp() < (video["checked_at"] or 0) + 120:
            state, delay = "confirming", 120
        else:
            path = Path(video["file_path"])
            expected = config.DOWNLOADS.resolve() / str(video["id"]) / f"{video['media_id']}.mp4"
            if path.resolve() != expected or path.is_symlink():
                state, note = "review", "مسار النسخة خارج مجلد الفيديو. لم يُحذف الملف."
            else:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    state, note = "review", "الفيديو عام لكن تعذّر حذف النسخة المحلية."
                else:
                    db.clear_file(video["id"])
                    with suppress(OSError):
                        path.parent.rmdir()
    db.save_check(video["id"], state, note, delay)


class Worker:
    def __init__(self) -> None:
        self.control = threading.RLock()
        self.wake = threading.Event()
        self.cancel = threading.Event()
        self.busy = False
        self._closing = False
        self._lock_file: BinaryIO | None = None
        self._thread = threading.Thread(target=self._run, name="i2y", daemon=True)

    def start(self) -> None:
        lock = (config.DATA_DIR / "worker.lock").open("ab")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            raise SystemExit("التطبيق يعمل بالفعل على مجلد البيانات نفسه. أوقف النسخة الأخرى أولاً.") from None
        self._lock_file = lock
        try:
            recover()
            self._thread.start()
        except Exception:
            lock.close()
            raise

    def close(self) -> None:
        # Interrupt I/O but leave an active job eligible for recovery at next startup.
        with self.control:
            self._closing = True
            self.cancel.set()
            self.wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1)
        if self._lock_file and not self._thread.is_alive():
            self._lock_file.close()

    def pause(self) -> None:
        with self.control:
            _pause("أوقفت النقل مؤقتًا. يمكنك استئنافه متى شئت.")
            self.cancel.set()
            self.wake.set()

    def _run(self) -> None:
        while True:
            self.wake.clear()
            if self._closing:
                return
            try:
                delay = self.step()
            except Exception as error:
                # Even if SQLite was unavailable while recording a failure, stay alive.
                try:
                    _report_unexpected(error)
                except Exception:
                    logging.error("تعذّر حفظ حالة المهمة في قاعدة البيانات.")
                delay = 5
            # Keep checking after the transfer queue finishes, and preserve its spacing.
            deadline = monotonic() + delay if delay is not None else None
            while not self.wake.is_set() and not self._closing:
                try:
                    video = db.next_check()
                    until_check = video["check_at"] - timestamp() if video else None
                    if video and until_check <= 0:
                        verify(video)
                        if deadline is not None and monotonic() >= deadline:
                            break
                        continue
                    waits = [until_check] if video else []
                    if deadline is not None:
                        waits.append(deadline - monotonic())
                    if waits and min(waits) <= 0:
                        break
                    self.wake.wait(min(waits) if waits else None)
                    if deadline is not None and monotonic() >= deadline:
                        break
                except Exception as error:
                    logging.error("تعذّرت متابعة فحص النشر (%s)", type(error).__name__)
                    self.wake.wait(5)
                    break

    def step(self) -> float | None:
        """Perform at most one scan or video, then give the event loop a wait time."""
        with self.control:
            if self._closing:
                return None
            job = db.get_job()
            if not job:
                return None
            if job["state"] == "paused" and job["resume_at"]:
                wait = (datetime.fromisoformat(job["resume_at"]) - datetime.now(UTC)).total_seconds()
                if wait > 0:
                    return min(wait, 60)
                resume(job)
                job["state"] = "running" if job["scan_complete"] else "scanning"
            if job["state"] not in ACTIVE:
                return None
            if db.get_setting("channel_id") != job["channel_id"]:
                _pause(CHANNEL_CHANGED)
                return None
            video = None
            if job["state"] == "running":
                video = db.next_video()
                if not video:
                    message = "اكتملت معالجة جميع الفيديوهات."
                    if db.status()["counters"]["available"]:
                        message = "لا توجد فيديوهات محدّدة أخرى. يمكنك اختيار المزيد من القائمة."
                    db.update_job(state="finished", message=message)
                    return None
                wait = _wait_for_slot(job)
                if wait:
                    return wait
            self.cancel.clear()
            self.busy = True

        try:
            if video:
                self._transfer(job, video)
            else:
                self._scan(job)
        except config.Stopped:
            if video:
                db.update_video(video["id"], status="pending")
        except youtube.UploadSessionLost:
            if video:
                db.update_video(video["id"], status="failed", error=LOST_SESSION)
            db.update_job(connection_failures=0)
        except ACCOUNT_ERRORS as error:
            with self.control:
                if video:
                    db.update_video(video["id"], status="pending")
                now = datetime.now(UTC)
                until = resume_time(error, now)
                if isinstance(error, youtube.YouTubeUploadLimit) and until:
                    db.set_setting("limit_until:" + job["channel_id"], until.isoformat())
                    until, _ = db.next_upload(job, now)
                if not self.cancel.is_set():
                    _pause(str(error), until)
        except (instagram.InstagramError, youtube.YouTubeError, OSError) as error:
            with self.control:
                self._failure(job, video, error)
        except Exception as error:
            with self.control:
                if video:
                    db.update_video(video["id"], status="pending")
                _report_unexpected(error)
        finally:
            with self.control:
                self.busy = False
        # Failed videos also used Instagram requests, so keep the same spacing.
        return _delay() if video and db.next_video() else 0

    def _scan(self, job: db.Row) -> None:
        db.update_job(scanned=0)
        videos = instagram.list_videos(
            job["instagram_username"], job["source"],
            lambda count: db.update_job(scanned=count), self.cancel.is_set,
        )
        with self.control:
            if self.cancel.is_set():
                return
            select_all = db.get_setting("select_all", "true") == "true"
            db.insert_videos(job["channel_id"], job["instagram_username"], videos, selected=select_all)
            if select_all:
                db.select_videos(None)
            waiting = not select_all and db.status()["counters"]["available"] > 0
            db.update_job(state="paused" if waiting else "running", scanned=len(videos),
                          scan_complete=1, connection_failures=0, resume_at=None,
                          message="اكتمل الفحص. حدّد الفيديوهات التي تريد نقلها." if waiting else "")

    def _transfer(self, job: db.Row, video: db.Row) -> None:
        video_id = video["id"]
        path = _existing_file(video)
        if video["resumable_uri"] and not path:
            raise youtube.UploadSessionLost(LOST_SESSION)
        if self.cancel.is_set():
            raise config.Stopped
        db.update_video(video_id, selected=1, attempts=video["attempts"] + 1, error="",
                        status="uploading" if path else "downloading")
        if not path:
            dest = config.DOWNLOADS / str(video_id)
            dest.mkdir(parents=True, exist_ok=True)
            path = instagram.download(video["shortcode"], video["media_id"], dest, self.cancel.is_set)
            db.update_video(video_id, file_path=str(path), status="uploading", progress=0)
            # A long download may have crossed the end of the upload window.
            with self.control:
                if self.cancel.is_set():
                    raise config.Stopped
                if _wait_for_slot(job, video_id):
                    return
        if self.cancel.is_set():
            raise config.Stopped
        body = youtube.build_metadata(video["caption"], video["username"],
                                      video["taken_at"], job["privacy"])
        youtube_id = youtube.upload(
            path, body, video["resumable_uri"],
            lambda uri: db.update_video(video_id, resumable_uri=uri),
            lambda percent: db.update_video(video_id, progress=percent),
            self.cancel.is_set,
        )
        # A confirmed upload wins a race with pause. Commit before removing the file.
        db.update_video(video_id, status="done", progress=100, youtube_id=youtube_id,
                        resumable_uri=None, publication="queued", check_at=0, uploaded_at=int(timestamp()))
        db.update_job(connection_failures=0)

    def _failure(self, job: db.Row, video: db.Row | None, error: Exception) -> None:
        if self.cancel.is_set():
            if video:
                db.update_video(video["id"], status="pending")
            return
        network = isinstance(error, CONNECTION_ERRORS)
        message = (str(error) if isinstance(error, (instagram.InstagramError, youtube.YouTubeError))
                   else "انقطع الاتصال بالخدمة." if network else "تعذّر الوصول إلى ملف الفيديو.")
        if not video:
            db.update_job(state="error", message=message)
            return
        failures = job["connection_failures"] + 1 if network else 0
        if failures >= 3:
            db.update_video(video["id"], status="pending")
            _pause("تعذّر الاتصال ثلاث مرات متتالية. سنحاول مجددًا بعد عشر دقائق.",
                   datetime.now(UTC) + timedelta(minutes=10))
            return
        db.update_video(video["id"], status="failed", error=message)
        db.update_job(connection_failures=failures)
