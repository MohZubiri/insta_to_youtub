import hashlib
import json
import time
from base64 import urlsafe_b64encode
from pathlib import Path
from typing import BinaryIO
from urllib.parse import parse_qs, quote, urlsplit

import httplib2
import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

from app import config, db, youtube

SESSION = "https://youtube.googleapis.com/upload/private-session"
CHANNEL_ID = "UCabcdefghijklmnopqrstuv"


@pytest.mark.parametrize("link,expected", [
    (CHANNEL_ID, {"id": CHANNEL_ID}),
    (f"/channel/{CHANNEL_ID}", {"id": CHANNEL_ID}),
    (f"youtube.com/channel/{CHANNEL_ID}/?ref=x", {"id": CHANNEL_ID}),
    ("/@video", {"forHandle": "@video"}),
    ("@مثال", {"forHandle": "@مثال"}),
    (f"https://www.youtube.com/@{quote('قناتي')}", {"forHandle": "@قناتي"}),
    ("https://m.youtube.com/user/Example/", {"forUsername": "Example"}),
])
def test_channel_parsing(link: str, expected: dict[str, str]) -> None:
    assert youtube.parse_channel(link) == expected


@pytest.mark.parametrize("link", [
    "https://youtube.com.example/@ok", "https://other.com/@ok", "ftp://youtube.com/@foo",
    "bad-name", "@", "/@foo%2Fbar", "youtube.com/channel/wrong", "/watch?v=id",
])
def test_invalid_channel_links(link: str) -> None:
    with pytest.raises(youtube.YouTubeError):
        youtube.parse_channel(link)


def test_custom_channel_needs_handle() -> None:
    with pytest.raises(youtube.YouTubeError, match="@handle"):
        youtube.parse_channel("/c/old")


def test_metadata() -> None:
    date = "2026-01-01 01:02:03"
    caption = "\n\n < > \n  العنوان  الأول   <هنا>\n " + "م" * 3000
    body = youtube.build_metadata(caption, "me", date, "private")
    snippet = body["snippet"]
    assert snippet["title"] == "العنوان الأول هنا"
    assert snippet["categoryId"] == "22"
    description = snippet["description"]
    assert len(description.encode()) == 4999
    assert caption.replace("<", "").replace(">", "").startswith(description)
    assert body["status"] == {"privacyStatus": "private", "selfDeclaredMadeForKids": False}

    db.set_setting("made_for_kids", "true")
    body = youtube.build_metadata(" <>\n", "me", date, "unlisted")
    assert body["snippet"]["title"] == "فيديو من انستجرام – 2026-01-01"
    assert body["status"] == {"privacyStatus": "unlisted", "selfDeclaredMadeForKids": True}


def test_title_limit() -> None:
    for value, length in [("a" * 97 + " word", 97), ("ب" * 101, 100), ("أ" * 100 + " ب", 100)]:
        title = youtube.build_metadata(value, "me", "", "public")["snippet"]["title"]
        assert len(title) == length


@pytest.mark.parametrize("text", ["[]", "bad", "{}", '{"web":{"client_id":"abc"}}',
                                  '{"installed":{"client_id":"","client_secret":"abc"}}'])
def test_invalid_client_secret(text: str) -> None:
    with pytest.raises(youtube.YouTubeAuthError):
        youtube.validate_client_secret(text)


def prepare_client(kind: str = "installed") -> None:
    client = {
        "client_id": "local",
        "client_secret": "super-secret",
        "auth_uri": "https://example.invalid/oauth",
        "token_uri": "https://example.invalid/token",
    }
    config.write_secret(config.CLIENT_SECRET_FILE, json.dumps({kind: client}))


@pytest.mark.parametrize("kind", ["installed", "web"])
def test_oauth_pkce_and_single_use(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    prepare_client(kind)
    db.set_setting("channel_id", "old")
    url = urlsplit(youtube.authorization_url())
    query = parse_qs(url.query)
    assert url.hostname == "accounts.google.com"
    assert "super-secret" not in url.query
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert set(query["scope"][0].split()) == set(youtube.SCOPES)
    assert query["redirect_uri"] == [f"http://localhost:{config.PORT}/"]
    assert query["code_challenge_method"] == ["S256"]
    pending = json.loads(db.get_setting("oauth_pending"))
    assert pending["state"] == query["state"][0]
    digest = hashlib.sha256(pending["code_verifier"].encode()).digest()
    assert query["code_challenge"] == [urlsafe_b64encode(digest).decode().rstrip("=")]

    def fetch_token(flow: Flow, **kwargs: object) -> None:
        assert kwargs["code"] == "new-code"
        assert flow.code_verifier == pending["code_verifier"]
        assert flow.client_config["token_uri"] == "https://oauth2.googleapis.com/token"
        flow.oauth2session.token = {
            "access_token": "access", "refresh_token": "refresh", "expires_at": time.time() + 3600
        }

    monkeypatch.setattr(Flow, "fetch_token", fetch_token)
    youtube.complete_oauth("new-code", pending["state"])
    assert not db.get_setting("channel_id")
    assert not db.get_setting("oauth_pending")
    assert config.TOKEN_FILE.stat().st_mode & 0o777 == 0o600
    assert youtube._credentials().token == "access"
    with pytest.raises(youtube.YouTubeAuthError):
        youtube.complete_oauth("new-code", pending["state"])
    youtube.disconnect()
    assert not config.TOKEN_FILE.exists()


def test_oauth_state_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    prepare_client()
    youtube.authorization_url()
    monkeypatch.setattr(Flow, "fetch_token", lambda *a, **kw: pytest.fail("state was not checked"))
    with pytest.raises(youtube.YouTubeAuthError):
        youtube.complete_oauth("any", "خاطئ")
    assert not db.get_setting("oauth_pending")
    assert not config.TOKEN_FILE.exists()


def test_refresh_and_invalid_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    old = Credentials("old", refresh_token="refresh", client_id="id", client_secret="secret")
    config.write_secret(config.TOKEN_FILE, old.to_json())

    def refresh(credentials: Credentials, request: object) -> None:
        credentials.token = "updated"

    monkeypatch.setattr(Credentials, "refresh", refresh)
    assert youtube._credentials().token == "updated"
    assert json.loads(config.TOKEN_FILE.read_text())["token"] == "updated"

    def expired(credentials: Credentials, request: object) -> None:
        raise RefreshError("invalid_grant: secret-details")

    monkeypatch.setattr(Credentials, "refresh", expired)
    with pytest.raises(youtube.YouTubeAuthError) as exc:
        youtube._credentials()
    assert "secret-details" not in str(exc.value)


class FakeHTTP:
    def __init__(self, replies: list[tuple[dict[str, str], bytes] | Exception]) -> None:
        self.replies = replies
        self.calls: list[tuple[str, str, str, int]] = []
        self.events: list[str] = []

    def request(
        self, uri: str, method: str, body: str | BinaryIO | None, headers: dict[str, str]
    ) -> tuple[httplib2.Response, bytes]:
        self.events.append(method)
        length = len(body.read()) if hasattr(body, "read") else 0
        self.calls.append((uri, method, headers.get("Content-Range"), length))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        info, content = reply
        return httplib2.Response(info), content

    def close(self) -> None:
        pass


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> FakeHTTP:
    fake = FakeHTTP([])
    service = build("youtube", "v3", http=fake, cache_discovery=False, static_discovery=True)
    monkeypatch.setattr(youtube, "_service", lambda: service)
    return fake


@pytest.fixture
def video(tmp_path: Path) -> Path:
    path = tmp_path / "video.mp4"
    path.write_bytes(b"example")
    return path


def test_channel_mismatch_names_both_channels(http: FakeHTTP) -> None:
    for name in ("Target", "Actual"):
        item = {"id": "UC" + name, "snippet": {"title": name}}
        http.replies.append(({"status": "200"}, json.dumps({"items": [item]}).encode()))
    with pytest.raises(youtube.YouTubeError, match="Target.*Actual"):
        youtube.ensure_channel_matches("https://youtube.com/@الهدف")
    assert parse_qs(urlsplit(http.calls[0][0]).query)["forHandle"] == ["@الهدف"]
    assert parse_qs(urlsplit(http.calls[1][0]).query)["mine"] == ["true"]


START = ({"status": "200", "location": SESSION}, b"")
COMPLETE = ({"status": "201"}, b'{"id": "published"}')


@pytest.mark.parametrize("failure", [({"status": "503"}, b""), ConnectionResetError()])
def test_mid_upload_retry(
    http: FakeHTTP, video: Path, monkeypatch: pytest.MonkeyPatch,
    failure: tuple[dict[str, str], bytes] | Exception,
) -> None:
    waits: list[int] = []
    monkeypatch.setattr(youtube, "_backoff", lambda count, stop: waits.append(count))
    chunk = 8 * 1024 * 1024
    video.write_bytes(b"x" * (chunk + 7))
    partial = ({"status": "308", "range": f"bytes=0-{chunk - 1}"}, b"")
    http.replies.extend([START, partial, failure, partial, COMPLETE])
    progress: list[int] = []
    assert youtube.upload(video, {}, None, http.events.append, progress.append, lambda: False) == "published"
    assert http.events == ["POST", SESSION, "PUT", "PUT", "PUT", "PUT"]
    assert waits == [1]
    assert progress == [99, 100]
    assert http.calls[1:] == [
        (SESSION, "PUT", f"bytes 0-{chunk - 1}/{chunk + 7}", chunk),
        (SESSION, "PUT", f"bytes {chunk}-{chunk + 6}/{chunk + 7}", 7),
        (SESSION, "PUT", f"bytes */{chunk + 7}", 0),
        (SESSION, "PUT", f"bytes {chunk}-{chunk + 6}/{chunk + 7}", 7),
    ]


def test_pause_before_first_byte_saves_session(http: FakeHTTP, video: Path) -> None:
    http.replies.append(START)
    saved: list[str] = []
    with pytest.raises(config.Stopped):
        youtube.upload(video, {}, None, saved.append, lambda _: None, lambda: bool(saved))
    assert saved == [SESSION]
    assert http.events == ["POST"]


def test_pause_while_sending_a_chunk(http: FakeHTTP, video: Path) -> None:
    http.replies.append(START)
    saved: list[str] = []
    with pytest.raises(config.Stopped):
        youtube.upload(video, {}, None, saved.append, lambda _: None, lambda: "PUT" in http.events)
    assert saved == [SESSION]
    assert http.events == ["POST", "PUT"]


def test_resumes_existing_upload(http: FakeHTTP, video: Path) -> None:
    http.replies.extend([({"status": "308", "range": "bytes=0-2"}, b""), COMPLETE])
    assert youtube.upload(video, {}, SESSION, http.events.append, lambda _: None, lambda: False) == "published"
    assert http.calls == [
        (SESSION, "PUT", "bytes */7", 0),
        (SESSION, "PUT", "bytes 3-6/7", 4),
    ]


def test_server_already_has_complete_video(http: FakeHTTP, video: Path) -> None:
    http.replies.append(COMPLETE)
    assert youtube.upload(video, {}, SESSION, http.events.append, lambda _: None, lambda: False) == "published"
    assert http.calls == [(SESSION, "PUT", "bytes */7", 0)]


@pytest.mark.parametrize("status,reason,expected", [
    (404, "", youtube.UploadSessionLost),
    (410, "", youtube.UploadSessionLost),
    (400, "invalid_grant", youtube.YouTubeAuthError),
    (401, "", youtube.YouTubeAuthError),
    (400, "uploadLimitExceeded", youtube.YouTubeUploadLimit),
    (403, "quotaExceeded", youtube.YouTubeQuotaExceeded),
    (403, "dailyLimitExceeded", youtube.YouTubeQuotaExceeded),
    (403, "forbidden", youtube.YouTubeError),
])
def test_upload_error_types(
    http: FakeHTTP, video: Path, status: int, reason: str, expected: type[Exception],
    caplog: pytest.LogCaptureFixture,
) -> None:
    content = json.dumps({"error": {"message": SESSION, "errors": [{"reason": reason}]}}).encode()
    http.replies.append(({"status": str(status)}, content))
    with pytest.raises(expected) as exc:
        youtube.upload(video, {}, SESSION, http.events.append, lambda _: None, lambda: False)
    assert type(exc.value) is expected
    assert SESSION not in str(exc.value) + caplog.text
    assert http.events == ["PUT"]


def test_retry_limit(http: FakeHTTP, video: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[int] = []
    monkeypatch.setattr(youtube, "_backoff", lambda count, stop: waits.append(count))
    http.replies.extend([({"status": "502"}, b"")] * 8)
    with pytest.raises(youtube.YouTubeConnectionError):
        youtube.upload(video, {}, SESSION, http.events.append, lambda _: None, lambda: False)
    assert waits == list(range(1, 8))
    assert http.events == ["PUT"] * 8


def test_only_safe_reason_is_shown(http: FakeHTTP, video: Path) -> None:
    error = {"error": {"message": SESSION, "errors": [{"reason": "invalidTitle"}]}}
    http.replies.append(({"status": "400"}, json.dumps(error).encode()))
    with pytest.raises(youtube.YouTubeError, match="عنوان الفيديو") as exc:
        youtube.upload(video, {}, None, http.events.append, lambda _: None, lambda: False)
    assert SESSION not in str(exc.value)


def test_initial_quota_failure_does_not_start_session(
    http: FakeHTTP, video: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    error = {"error": {"message": SESSION, "errors": [{"reason": "quotaExceeded"}]}}
    http.replies.append(({"status": "403"}, json.dumps(error).encode()))
    with pytest.raises(youtube.YouTubeQuotaExceeded) as exc:
        youtube.upload(video, {}, None, http.events.append, lambda _: None, lambda: False)
    assert SESSION not in str(exc.value) + caplog.text
    assert http.events == ["POST"]
