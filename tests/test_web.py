import fcntl
import json
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from flask.testing import FlaskClient
from werkzeug.test import TestResponse

from app import config, db, youtube
from app.web import MAX_FILE_SIZE, create_app

HOST = f"localhost:{config.PORT}"
ORIGIN = "http://" + HOST
HEADERS = {"X-Requested-With": "i2y", "Origin": ORIGIN}
COOKIE = b"#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tprivate-cookie"
CLIENT = b'{"installed":{"client_id":"client","client_secret":"private-secret"}}'
CHANNEL = {"id": "UCabc123", "title": "قناتي"}
START = {"confirmed": True, "instagram_url": "https://instagram.com/name/reels/?test",
         "channel_url": "https://youtube.com/@name?token=private-link"}


@pytest.fixture()
def client() -> FlaskClient:
    app = create_app(start_worker=False)
    app.config.update(SERVER_NAME=HOST, TESTING=True)
    return app.test_client()


def upload(client: FlaskClient, endpoint: str, content: bytes) -> TestResponse:
    return client.post("/api/" + endpoint, data={"file": (BytesIO(content), "upload")},
                       headers=HEADERS)


@pytest.fixture()
def ready(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> FlaskClient:
    assert upload(client, "client-secret", CLIENT).status_code == 200
    assert upload(client, "cookies", COOKIE).status_code == 200
    config.write_secret(config.TOKEN_FILE, "private-token")
    db.set_setting("channel_title", CHANNEL["title"])
    db.set_setting("channel_id", CHANNEL["id"])
    monkeypatch.setattr(youtube, "my_channel", lambda: CHANNEL)
    monkeypatch.setattr(youtube, "resolve_channel", lambda url: CHANNEL)
    return client


def start(client: FlaskClient, **options: object) -> TestResponse:
    return client.post("/api/start", json={**START, **options}, headers=HEADERS)


def test_new_install(client: FlaskClient, data_dir: Path) -> None:
    assert data_dir.stat().st_mode & 0o777 == 0o700
    with db.connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] > 0
    page = client.get("/")
    assert page.status_code == 200
    assert 'lang="ar" dir="rtl"' in page.text
    policy = page.headers["Content-Security-Policy"]
    assert "default-src 'self'" in policy and "unsafe-inline" not in policy
    assert page.headers["X-Frame-Options"] == "DENY"
    assert page.headers["X-Content-Type-Options"] == "nosniff"
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200
    response = client.get("/api/status")
    assert response.status_code == 200
    assert response.json == {
        "job": None, "current": None, "resume_at": None, "message": "",
        "counters": dict(total=0, failed=0, remaining=0, done=0, scanned=0, available=0),
        "setup": dict(client_secret=False, cookies=False, channel_title=None, channel_id=None),
    }
    assert start(client).status_code == 400


def test_worker_exclusive(data_dir: Path) -> None:
    with (data_dir / "worker.lock").open("ab") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(SystemExit, match="التطبيق يعمل"):
            create_app()


@pytest.mark.parametrize("host", ["evil.invalid", "localhost", "localhost:3333", "127.0.0.1:80",
                                   f"localhost.evil.invalid:{config.PORT}"])
def test_rejects_host(client: FlaskClient, host: str) -> None:
    for url in ("/", "/api/status", "/static/app.js", "/oauth/start"):
        assert client.get(url, headers={"Host": host}).status_code == 403
    assert client.post("/api/start", headers={**HEADERS, "Host": host}).status_code == 403


@pytest.mark.parametrize("headers", [
    {}, {"Origin": ORIGIN}, {"X-Requested-With": "wrong"},
    {**HEADERS, "Origin": "null"}, {**HEADERS, "Origin": f"http://127.0.0.1:{config.PORT}"},
    {**HEADERS, "Origin": "https://evil.invalid"},
])
def test_rejects_cross_origin(client: FlaskClient, headers: dict[str, str]) -> None:
    for url in ("start", "pause", "resume", "rescan", "disconnect", "videos/1/retry",
                "retry-failed", "cookies", "client-secret"):
        assert client.post("/api/" + url, headers=headers).status_code == 403


def test_https_proxy(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    host = "youtube.rosakosha.com"
    monkeypatch.setattr(config, "PUBLIC_HOST", host)
    headers = {"Host": host, "X-Remote-User": "admin"}
    assert client.get("/", headers={"Host": host}).status_code == 403
    page = client.get("/", headers=headers)
    assert page.status_code == 200
    assert b"Web application" in page.data and b"Desktop app" not in page.data
    assert f"https://{host}/" in page.get_data(as_text=True)
    assert client.get("/", headers={**headers, "Host": HOST}).status_code == 403
    headers.update({"Origin": "https://" + host, "X-Requested-With": "i2y"})
    for origin in ("http://" + host, "https://evil.invalid"):
        assert client.post("/api/disconnect", headers={**headers, "Origin": origin}).status_code == 403
    assert client.post("/api/disconnect", headers=headers).status_code == 200
    config.CLIENT_SECRET_FILE.write_bytes(CLIENT.replace(b"installed", b"web"))
    rejected = client.post("/api/client-secret", headers=headers,
                           data={"file": (BytesIO(CLIENT), "desktop.json")})
    assert rejected.status_code == 400 and "Web application" in rejected.json["error"]
    response = client.get("/oauth/start", headers=headers)
    assert response.status_code == 302
    assert parse_qs(urlsplit(response.location).query)["redirect_uri"] == ["https://" + host + "/"]


def test_check_legacy_upload(client: FlaskClient) -> None:
    db.set_setting("channel_id", "UC1")
    db.create_job("ig", "UC1", "name", "@name", "all", "public", False)
    db.insert_videos("UC1", "ig", [dict(media_id="1", shortcode="x", caption="", taken_at="")])
    db.update_video(1, status="done", youtube_id="abc")
    db.update_job(state="finished")
    url = "/api/videos/1/check"
    assert client.post(url).status_code == 403
    assert client.post(url, headers=HEADERS).status_code == 200
    assert client.post(url, headers=HEADERS).status_code == 409
    assert db.next_video() is None
    row = client.get("/api/videos?status=review").json["videos"][0]
    assert row["publication"] == "queued" and row["youtube_id"] == "abc"
    assert "file_path" not in row and "resumable_uri" not in row
    db.create_job("other", "UC1", "name", "@name", "all", "public", False)
    db.save_check(1, "private", "", None)
    assert client.post(url, headers=HEADERS).status_code == 409


def test_loopback_and_no_origin(client: FlaskClient) -> None:
    host = f"127.0.0.1:{config.PORT}"
    assert client.get("/", headers={"Host": host}).status_code == 200
    headers = {"Host": host, "X-Requested-With": "i2y"}
    assert client.post("/api/disconnect", headers=headers).status_code == 200


@pytest.mark.parametrize(("endpoint", "valid"), [("client-secret", CLIENT), ("cookies", COOKIE)])
def test_upload_files(client: FlaskClient, endpoint: str, valid: bytes) -> None:
    path = config.CLIENT_SECRET_FILE if endpoint == "client-secret" else config.COOKIES_FILE
    assert upload(client, endpoint, b"\xef\xbb\xbf" + valid).status_code == 200
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_bytes() == valid
    for invalid in (b"private-invalid", b"\xff", b""):
        result = upload(client, endpoint, invalid)
        assert result.status_code == 400 and "private-invalid" not in result.text
        assert path.read_bytes() == valid
    assert upload(client, endpoint, b"x" * (MAX_FILE_SIZE + 1)).status_code == 413
    assert path.read_bytes() == valid
    exact = valid + b"\n" * (MAX_FILE_SIZE - len(valid))
    assert upload(client, endpoint, exact).status_code == 200
    assert path.stat().st_size == MAX_FILE_SIZE


def test_oauth_mismatch_and_cancel(client: FlaskClient) -> None:
    upload(client, "client-secret", CLIENT)
    auth = client.get("/oauth/start")
    assert auth.status_code == 302
    assert "Set-Cookie" not in auth.headers
    state = parse_qs(urlsplit(auth.location).query)["state"][0]
    assert json.loads(db.get_setting("oauth_pending"))["state"] == state
    response = client.get("/?code=private-code&state=incorrect")
    assert response.status_code == 302 and response.location == "/"
    assert not db.get_setting("oauth_pending")
    status = client.get("/api/status")
    assert "غير صالح" in status.json["message"]
    assert "private-code" not in status.text and state not in status.text
    assert not config.TOKEN_FILE.exists()
    result = client.get("/?error=private-error")
    assert result.location == "/" and "private-error" not in client.get("/api/status").text


def test_complete_oauth_and_disconnect(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def complete(code: str, state: str) -> None:
        assert (code, state) == ("code", "state")
        config.write_secret(config.TOKEN_FILE, "private-token")

    monkeypatch.setattr(youtube, "complete_oauth", complete)
    monkeypatch.setattr(youtube, "my_channel", lambda: CHANNEL)
    assert client.get("/?code=code&state=state").location == "/"
    assert client.get("/api/status").json["setup"]["channel_title"] == CHANNEL["title"]
    assert client.post("/api/disconnect", headers=HEADERS).status_code == 200
    assert not config.TOKEN_FILE.exists()
    assert not client.get("/api/status").json["setup"]["channel_id"]


@pytest.mark.parametrize("options", [
    {"confirmed": False}, {"confirmed": "true"}, {"source": "reels"}, {"privacy": "unknown"},
    {"made_for_kids": "false"}, {"instagram_url": "https://instagram.com/p/shortcode/"},
])
def test_invalid_start(ready: FlaskClient, options: dict) -> None:
    assert start(ready, **options).status_code == 400
    assert db.get_job() is None


def test_plan_validation_and_persistence(ready: FlaskClient) -> None:
    plan = dict(limit=3, minutes=90, start="18:00", end="02:00")
    for invalid in (None, {}, {**plan, "limit": True}, {**plan, "minutes": 0},
                    {**plan, "start": "24:00"}, {**plan, "end": "11:60"}):
        assert start(ready, schedule=invalid).status_code == 400
    assert start(ready, schedule=plan).status_code == 200
    db.init_db()
    job = ready.get("/api/status").json["job"]
    assert job["schedule"] == plan and job["uploads_today"] == job["uploads_24h"] == 0
    db.update_job(state="paused", resume_at="2099-01-01T00:00:00+00:00")
    assert ready.post("/api/pause", headers=HEADERS).status_code == 200
    assert db.get_job()["resume_at"] is None


def test_channel_mismatch_blocks_start(ready: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    wrong = {"id": "UCwrong", "title": "قناة أخرى"}
    monkeypatch.setattr(youtube, "resolve_channel", lambda url: wrong)
    result = start(ready)
    assert result.status_code == 400
    assert CHANNEL["title"] in result.text and wrong["title"] in result.text
    assert db.get_job() is None


def test_start_pause_resume_rescan_and_channel_change(ready: FlaskClient) -> None:
    assert start(ready, made_for_kids=True).status_code == 200
    job = ready.get("/api/status").json["job"]
    assert job["state"] == "scanning" and job["privacy"] == "public" and job["made_for_kids"]
    assert job["instagram_username"] == "name" and job["source"] == "all"
    assert start(ready).status_code == 409
    assert ready.post("/api/disconnect", headers=HEADERS).status_code == 409
    assert ready.post("/api/pause", headers=HEADERS).status_code == 200
    assert ready.post("/api/resume", headers=HEADERS).status_code == 200
    assert db.get_job()["state"] == "scanning"
    db.update_job(state="running", scan_complete=1)
    assert start(ready).status_code == 409
    assert ready.post("/api/pause", headers=HEADERS).status_code == 200
    db.set_setting("channel_id", "UCwrong")
    assert ready.post("/api/resume", headers=HEADERS).status_code == 409
    assert ready.post("/api/rescan", headers=HEADERS).status_code == 409
    db.set_setting("channel_id", CHANNEL["id"])
    assert ready.post("/api/resume", headers=HEADERS).status_code == 200
    assert db.get_job()["state"] == "running"
    db.update_job(state="finished")
    assert ready.post("/api/rescan", headers=HEADERS).status_code == 200
    assert db.get_job()["state"] == "scanning"


def populate(count: int) -> None:
    db.insert_videos(CHANNEL["id"], "name", [
        {"shortcode": f"video{i}", "caption": "وصف", "media_id": str(i), "taken_at": "2025"}
        for i in range(count)
    ])


@pytest.fixture()
def scanned(ready: FlaskClient) -> FlaskClient:
    populate(51)
    assert start(ready, select_all=False).status_code == 200
    db.update_job(state="paused", scan_complete=1, scanned=51)
    ready.application.extensions["worker"].wake.clear()
    return ready


@pytest.mark.parametrize("value", [None, 0, 1, "false"])
def test_invalid_select_all(ready: FlaskClient, value: object) -> None:
    assert start(ready, select_all=value).status_code == 400
    assert db.get_job() is None


def test_transfer_across_pages_and_after_finish(scanned: FlaskClient) -> None:
    job = scanned.get("/api/status").json["job"]
    assert job["select_all"] is False and job["scan_complete"] is True
    ids = [scanned.get(f"/api/videos?status=available&page={page}").json["videos"][0]["id"]
           for page in (1, 2)]
    result = scanned.post("/api/transfer", json={"ids": ids}, headers=HEADERS)
    assert result.status_code == 200 and result.json["message"] == "بدأ نقل الفيديوهات المحدّدة."
    queue = scanned.application.extensions["worker"]
    assert queue.wake.is_set() and db.get_job()["state"] == "running"
    assert [v["id"] for v in db.list_videos("waiting", 1)["videos"]] == ids
    assert db.list_videos("pending", 1)["total"] == 2
    assert db.list_videos("available", 1)["total"] == 49
    for video_id in ids:
        db.update_video(video_id, status="done")
    db.update_job(state="finished")
    queue.wake.clear()
    assert scanned.post("/api/transfer", json={"all": True}, headers=HEADERS).status_code == 200
    assert queue.wake.is_set() and db.get_job()["state"] == "running"
    assert db.list_videos("waiting", 1)["total"] == 49
    assert db.list_videos("available", 1)["total"] == 0


@pytest.mark.parametrize(("state", "resume_at"), [
    ("running", None), ("paused", "2030-01-01T00:00:00+00:00"),
])
def test_transfer_only_queues(scanned: FlaskClient, state: str, resume_at: str | None) -> None:
    queue = scanned.application.extensions["worker"]
    queue.busy = state == "running"
    db.update_job(state=state, resume_at=resume_at, message="الحالة الحالية")
    job = db.get_job()
    result = scanned.post("/api/transfer", json={"ids": [1]}, headers=HEADERS)
    assert result.status_code == 200 and db.next_video()["id"] == 1
    assert db.get_job() == job and not queue.wake.is_set()


@pytest.mark.parametrize("body", [
    [], {}, {"all": False}, {"all": 1}, {"all": True, "ids": [1]}, {"all": True, "x": 1},
    {"ids": [1], "x": 1}, {"ids": None}, {"ids": []}, {"ids": 1}, {"ids": [True]},
    {"ids": ["1"]}, {"ids": [1.0]}, {"ids": [1, 0]}, {"ids": [-1]}, {"ids": [2**63]},
])
def test_invalid_transfer(scanned: FlaskClient, body: object) -> None:
    job = db.get_job()
    result = scanned.post("/api/transfer", json=body, headers=HEADERS)
    assert result.status_code == 400 and result.json["error"]
    assert db.next_video() is None and db.get_job() == job


def test_transfer_requires_job_and_completed_scan(ready: FlaskClient) -> None:
    assert ready.post("/api/transfer", json={"all": True}, headers=HEADERS).status_code == 409
    assert ready.post("/api/videos/1/unselect", headers=HEADERS).status_code == 409
    populate(1)
    assert start(ready, select_all=False).status_code == 200
    for state, complete in [("scanning", 1), ("paused", 0), ("running", 0)]:
        db.update_job(state=state, scan_complete=complete)
        result = ready.post("/api/transfer", json={"all": True}, headers=HEADERS)
        assert result.status_code == 409 and result.json["error"] == "أكمل فحص الحساب أولًا."
        assert db.next_video() is None and db.get_job()["state"] == state


def test_transfer_checks_before_selecting(scanned: FlaskClient) -> None:
    queue = scanned.application.extensions["worker"]
    job = db.get_job()
    queue.busy = True
    assert scanned.post("/api/transfer", json={"all": True}, headers=HEADERS).status_code == 409
    queue.busy = False
    db.set_setting("channel_id", "UCwrong")
    assert scanned.post("/api/transfer", json={"all": True}, headers=HEADERS).status_code == 409
    db.set_setting("channel_id", CHANNEL["id"])
    config.COOKIES_FILE.unlink()
    assert scanned.post("/api/transfer", json={"all": True}, headers=HEADERS).status_code == 400
    assert db.next_video() is None and db.get_job() == job and not queue.wake.is_set()


def test_transfer_scoped_to_account_and_channel(scanned: FlaskClient) -> None:
    db.update_video(2, username="other")
    db.update_video(3, channel_id="UCother")
    job = db.get_job()
    result = scanned.post("/api/transfer", json={"ids": [2, 3, 2**63 - 1]}, headers=HEADERS)
    assert result.status_code == 404 and db.get_job() == job and db.next_video() is None
    result = scanned.post("/api/transfer", json={"ids": [1, 2, 3]}, headers=HEADERS)
    assert result.status_code == 200
    with db.connect() as conn:
        assert [row["id"] for row in conn.execute("SELECT id FROM videos WHERE selected = 1")] == [1]
    db.update_video(2, selected=1)
    db.update_video(3, selected=1)
    for video_id in (2, 3):
        assert scanned.post(f"/api/videos/{video_id}/unselect", headers=HEADERS).status_code == 404


def test_unselect_only_pending_without_session(scanned: FlaskClient) -> None:
    assert scanned.post("/api/transfer", json={"all": True}, headers=HEADERS).status_code == 200
    db.update_video(2, status="done")
    db.update_video(3, status="uploading")
    db.update_video(4, resumable_uri="private-session")
    result = scanned.post("/api/videos/1/unselect", headers=HEADERS)
    assert result.status_code == 200 and result.json["message"] == "أُزيل الفيديو من قائمة الانتظار."
    for video_id in (1, 2, 3, 4):
        assert scanned.post(f"/api/videos/{video_id}/unselect", headers=HEADERS).status_code == 404
    assert [v["id"] for v in db.list_videos("available", 1)["videos"]] == [1]
    assert db.next_video()["id"] == 4


def test_history_pagination_and_scoped_retries(
    ready: FlaskClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert start(ready).status_code == 200
    populate(51)
    db.update_job(state="finished")
    first = ready.get("/api/videos?status=waiting&page=1").json
    assert len(first["videos"]) == 50 and first["pages"] == 2
    assert len(ready.get("/api/videos?page=2").json["videos"]) == 1
    assert ready.get("/api/videos?page=0").status_code == 400
    assert ready.get("/api/videos?status=madeup").status_code == 400
    ids = [v["id"] for v in first["videos"][:2]]
    for video_id in ids:
        db.update_video(video_id, status="failed", resumable_uri="private-session", error="مشكلة")
    assert start(ready, instagram_url="another").status_code == 200
    assert ready.get("/api/status").json["counters"]["total"] == 0
    assert ready.post(f"/api/videos/{ids[0]}/retry", headers=HEADERS).status_code == 404
    assert ready.post("/api/retry-failed", headers=HEADERS).status_code == 404
    db.update_job(state="paused")
    new = {"id": "UCdifferent", "title": "أخرى"}
    monkeypatch.setattr(youtube, "my_channel", lambda: new)
    monkeypatch.setattr(youtube, "resolve_channel", lambda url: new)
    assert start(ready).status_code == 200
    assert ready.get("/api/videos").json["total"] == 0
    db.update_job(state="finished")
    monkeypatch.setattr(youtube, "my_channel", lambda: CHANNEL)
    monkeypatch.setattr(youtube, "resolve_channel", lambda url: CHANNEL)
    assert start(ready).status_code == 200
    db.update_job(state="finished")
    assert ready.get("/api/videos?status=failed").json["total"] == 2
    assert ready.post(f"/api/videos/{ids[0]}/retry", headers=HEADERS).status_code == 200
    assert db.next_video()["resumable_uri"] is None
    assert db.get_job()["state"] == "running"
    assert ready.post("/api/retry-failed", headers=HEADERS).status_code == 200
    assert ready.get("/api/videos?status=waiting").json["total"] == 51


def test_secrets_never_exposed(ready: FlaskClient, caplog: pytest.LogCaptureFixture) -> None:
    responses = [start(ready)]
    populate(1)
    db.update_video(db.next_video()["id"], status="uploading", progress=24,
                    resumable_uri="private-session", file_path="private-path")
    db.set_setting("oauth_pending", "private-verifier")
    responses += [ready.get(path) for path in ("/", "/api/status", "/api/videos")]
    assert responses[2].json["current"] == {"caption": "وصف", "progress": 24, "stage": "uploading"}
    assert all(response.status_code == 200 for response in responses)
    public = caplog.text + "".join(response.text + str(response.headers) for response in responses)
    assert "private-" not in public
    assert "resumable_uri" not in public


def test_entrypoint_with_empty_data_dir(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import runpy

    from flask import Flask

    config.DATABASE.unlink()
    assert not any(data_dir.iterdir())
    responses: list[int] = []

    def serve(app: Flask, **kwargs: object) -> None:
        assert kwargs["host"] == "127.0.0.1" and kwargs["port"] == config.PORT
        assert kwargs["threaded"] and not kwargs["debug"] and not kwargs["use_reloader"]
        thread = app.extensions["worker"]._thread
        assert thread.daemon and thread.is_alive()
        local = app.test_client()
        for path in ("/", "/api/status"):
            responses.append(local.get(path, base_url=ORIGIN).status_code)

    monkeypatch.setattr(Flask, "run", serve)
    runpy.run_path(str(config.PROJECT / "run.py"), run_name="__main__")
    assert responses == [200, 200]
