from datetime import UTC, datetime, timedelta

import pytest

from app import db, schedule, worker


@pytest.mark.parametrize("start,end,utc,expected", [
    ("09:00", "23:00", "05:59", "06:00"),
    ("09:00", "23:00", "06:00", "06:00"),
    ("09:00", "23:00", "19:59", "19:59"),
    ("09:00", "23:00", "20:00", "06:00+1"),
    ("21:00", "03:00", "23:10", "23:10"),
    ("21:00", "03:00", "00:00", "18:00"),
    ("21:00", "03:00", "18:00", "18:00"),
    ("00:00", "00:00", "00:00", "00:00"),
])
def test_window(start, end, utc, expected):
    now = datetime.fromisoformat("2026-12-24T" + utc + "+00:00")
    result = schedule.next_window(now, dict(start=start, end=end))
    assert result.strftime("%H:%M") == expected[:5]
    assert result.day == 24 + expected.endswith("+1")


def test_limits_compose_and_roll_over():
    now = datetime(2026, 12, 24, 19, 30, tzinfo=UTC)
    recent = [int((now - timedelta(hours=n)).timestamp()) for n in [0, 1, 2, 4, 6, 7]]
    slot = lambda uploads, cooldown="": schedule.next_upload(now, schedule.DEFAULT, uploads, cooldown)[0]
    assert slot([]) == now
    assert slot(recent[:1]) == datetime(2026, 12, 25, 6, tzinfo=UTC)
    assert slot(recent) == now + timedelta(hours=18)
    assert slot(recent, (now + timedelta(hours=25)).isoformat()) == datetime(2026, 12, 26, 6, tzinfo=UTC)


def test_channel_schedule_survives_new_job_and_restart():
    plan = dict(limit=1, minutes=10, start="00:00", end="00:00")
    now = datetime.now(UTC).replace(microsecond=0)
    db.set_setting("channel_id", "UC1")
    db.create_job("first", "UC1", "name", "@name", "all", "public", False, plan=plan)
    db.insert_videos("UC1", "first", [dict(media_id="1", shortcode="x", caption="", taken_at="")])
    db.update_video(1, status="done", youtube_id="yt", uploaded_at=int(now.timestamp()))
    db.create_job("second", "UC1", "name", "@name", "all", "public", False, plan=plan)
    db.insert_videos("UC1", "second", [dict(media_id="2", shortcode="y", caption="", taken_at="")])
    db.update_job(state="running", scan_complete=1)
    assert worker.Worker().step() > 0
    db.init_db()
    assert worker.Worker().step() > 0
    job = db.status()["job"]
    assert job["uploads_24h"] == 1 and job["state"] == "paused"
    assert job["resume_at"] == (now + timedelta(days=1)).isoformat()
    assert db.next_video()["attempts"] == 0
    assert db.next_upload(job, now + timedelta(days=1))[1] == ""
    assert db.next_upload({**job, "channel_id": "UC2"}, now)[0] == now


def test_old_limit_and_upload_history_migrate():
    now = datetime.now(UTC)
    deadline = (now + timedelta(hours=24)).isoformat()
    db.create_job("ig", "UC1", "name", "@name", "all", "public", False)
    db.insert_videos("UC1", "ig", [dict(media_id="1", shortcode="x", caption="", taken_at="")])
    db.update_video(1, status="done", youtube_id="yt")
    db.update_job(state="paused", message="بلغت القناة الحد الأقصى لرفع الفيديوهات.", resume_at=deadline)
    with db.connect(write=True) as conn:
        conn.execute("DROP INDEX by_upload")
        conn.execute("ALTER TABLE videos DROP COLUMN uploaded_at")
        conn.execute("DELETE FROM settings WHERE key = 'schedule'")
    db.init_db()
    assert db.status()["job"]["uploads_24h"] == 1
    assert db.get_job()["schedule"] == schedule.DEFAULT
    db.create_job("other", "UC1", "name", "@name", "all", "public", False)
    assert db.next_upload(db.get_job(), now)[0] >= datetime.fromisoformat(deadline)
