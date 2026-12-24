"""Google OAuth, channel verification and resumable YouTube uploads."""

import hmac
import json
import logging
import os
import random
import re
import threading
import time
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path
from typing import BinaryIO
from urllib.parse import unquote, urlsplit

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest, MediaFileUpload

from . import config, db

SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)
CHUNK_SIZE = 8 * 1024 * 1024
RETRYABLE = {500, 502, 503, 504}
CONNECTION_ERRORS = (OSError, HTTPException, httplib2.HttpLib2Error, TransportError)
AUTH_MESSAGE = "تعذّر التحقق من صلاحية الدخول إلى يوتيوب. أعد ربط القناة."
LOST_MESSAGE = "فُقدت جلسة الرفع. تحقّق من القناة قبل إعادة المحاولة فقد يكون الفيديو مرفوعًا بالفعل."
REJECTION_REASONS = {
    b"invalidTitle": "رفض يوتيوب عنوان الفيديو.",
    b"invalidDescription": "رفض يوتيوب وصف الفيديو.",
    b"invalidPrivacySetting": "إعداد الخصوصية المحدّد غير متاح لهذه القناة.",
    b"insufficientPermissions": "لم تُمنح جميع الصلاحيات اللازمة. أعِد ربط القناة.",
    b"accessNotConfigured": "فعّل YouTube Data API v3 في مشروع جوجل.",
    b"youtubeSignupRequired": "أنشئ قناة يوتيوب لهذا الحساب ثم أعِد ربطها.",
}
_auth_lock = threading.Lock()

# The Google client can log a raw 403 response, and OAuth debug logs contain tokens.
for _logger in ("googleapiclient.http", "googleapiclient.model", "requests_oauthlib", "oauthlib"):
    logging.getLogger(_logger).setLevel(logging.ERROR)


class YouTubeError(Exception):
    pass


class YouTubeAuthError(YouTubeError):
    pass


class YouTubeQuotaExceeded(YouTubeError):
    pass


class YouTubeUploadLimit(YouTubeError):
    pass


class YouTubeConnectionError(YouTubeError):
    pass


class UploadSessionLost(YouTubeError):
    pass


def validate_client_secret(text: str) -> dict[str, dict[str, str]]:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise YouTubeAuthError("ملف إعدادات جوجل ليس ملف JSON صالحًا.") from None

    if isinstance(data, dict):
        for kind in ("installed", "web"):
            client = data.get(kind)
            keys = ("client_id", "client_secret")
            if isinstance(client, dict) and all(
                isinstance(client.get(k), str) and client[k].strip() for k in keys
            ):
                if config.PUBLIC_HOST and kind != "web":
                    raise YouTubeAuthError(
                        "اختر ملف Web application من Google Cloud وسجّل عنوان العودة "
                        + config.browser_origin() + "/"
                    )
                # Never send a code or secret to endpoints supplied in the uploaded file.
                return {kind: {
                    "client_id": client["client_id"],
                    "client_secret": client["client_secret"],
                    "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }}
    raise YouTubeAuthError("اختر ملف عميل جوجل لتطبيق سطح المكتب أو الويب الذي يتضمّن المعرّف والسر.")


def _flow(**kwargs: str) -> Flow:
    try:
        client = validate_client_secret(config.CLIENT_SECRET_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        raise YouTubeAuthError("ارفع ملف إعدادات جوجل أولًا.") from None

    # Only the browser's loopback callback uses plain HTTP.
    if not config.PUBLIC_HOST:
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
    return Flow.from_client_config(
        client, scopes=SCOPES, redirect_uri=config.browser_origin() + "/", **kwargs
    )


def authorization_url() -> str:
    flow = _flow()
    url, state = flow.authorization_url(access_type="offline", prompt="consent")
    pending = {"state": state, "code_verifier": flow.code_verifier}
    db.set_setting("oauth_pending", json.dumps(pending))
    return url


def _clear_identity() -> None:
    db.set_setting("channel_id", "")
    db.set_setting("channel_title", "")


def complete_oauth(code: str, state: str) -> None:
    with _auth_lock:
        pending = json.loads(db.pop_setting("oauth_pending") or "{}")
        if not state or not hmac.compare_digest(state.encode(), pending.get("state", "").encode()):
            raise YouTubeAuthError("طلب الربط غير صالح أو انتهت صلاحيته. ابدأ الربط من جديد.")
        if not code:
            raise YouTubeAuthError("أُلغي ربط قناة يوتيوب.")

        flow = _flow(state=state, code_verifier=pending["code_verifier"])
        try:
            flow.fetch_token(code=code, timeout=30)
            credentials = flow.credentials
            if not credentials.refresh_token:
                raise YouTubeAuthError(AUTH_MESSAGE)
            _clear_identity()
            config.write_secret(config.TOKEN_FILE, credentials.to_json())
        except Exception:
            # Google and OAuthlib exceptions can include the authorization code or token.
            raise YouTubeAuthError(AUTH_MESSAGE) from None


def disconnect() -> None:
    with _auth_lock:
        db.pop_setting("oauth_pending")
        _clear_identity()
        config.TOKEN_FILE.unlink(missing_ok=True)


def _credentials() -> Credentials:
    with _auth_lock:
        try:
            credentials = Credentials.from_authorized_user_file(config.TOKEN_FILE, scopes=SCOPES)
            if not credentials.valid:
                credentials.refresh(Request())
                config.write_secret(config.TOKEN_FILE, credentials.to_json())
            return credentials
        except Exception:
            raise YouTubeAuthError(AUTH_MESSAGE) from None


def _service() -> Resource:
    return build("youtube", "v3", credentials=_credentials(), cache_discovery=False)


def _http_error(error: HttpError, session: bool = False) -> YouTubeError:
    status = error.resp.status
    if status == 401 or b"invalid_grant" in error.content:
        return YouTubeAuthError(AUTH_MESSAGE)
    if b"quotaExceeded" in error.content or b"dailyLimitExceeded" in error.content:
        return YouTubeQuotaExceeded("نفدت حصة مشروع يوتيوب اليومية.")
    if b"uploadLimitExceeded" in error.content:
        return YouTubeUploadLimit("بلغت القناة الحد الأقصى لرفع الفيديوهات.")
    if session and status in (404, 410):
        return UploadSessionLost(LOST_MESSAGE)
    if status in RETRYABLE:
        return YouTubeConnectionError(f"تعذّر الاتصال بخدمة يوتيوب ({status}).")
    for reason, message in REJECTION_REASONS.items():
        if reason in error.content:
            return YouTubeError(message)
    return YouTubeError(f"رفض يوتيوب الطلب ({status}).")


def _channel(**filters: str | bool) -> dict[str, str]:
    try:
        with _service() as service:
            result = service.channels().list(part="snippet", **filters).execute()
    except HttpError as error:
        raise _http_error(error) from None
    except RefreshError:
        raise YouTubeAuthError(AUTH_MESSAGE) from None
    except CONNECTION_ERRORS:
        raise YouTubeConnectionError("تعذّر الاتصال بيوتيوب للتحقق من القناة.") from None

    if not result.get("items"):
        raise YouTubeError("لم يتم العثور على قناة يوتيوب. تحقّق من القناة والرابط.")
    channel = result["items"][0]
    return {"id": channel["id"], "title": channel["snippet"]["title"]}


def my_channel() -> dict[str, str]:
    return _channel(mine=True)


def publication(video_id: str, channel_id: str) -> tuple[str, str]:
    """Read owner-visible metadata. No playback or Content ID verdict is implied."""
    try:
        with _service() as service:
            data = service.videos().list(
                part="snippet,status,processingDetails,contentDetails", id=video_id,
                fields="items(id,snippet/channelId,status,processingDetails/processingStatus,"
                       "contentDetails(duration,regionRestriction))",
            ).execute()
    except HttpError as error:
        raise _http_error(error) from None
    except RefreshError:
        raise YouTubeAuthError(AUTH_MESSAGE) from None
    except CONNECTION_ERRORS:
        raise YouTubeConnectionError("تعذّر الاتصال بيوتيوب لفحص النشر.") from None

    if not data.get("items"):
        return "missing", "لم يُرجع يوتيوب بيانات الفيديو."
    item = data["items"][0]
    if item.get("id") != video_id or item.get("snippet", {}).get("channelId") != channel_id:
        return "review", "تعذّر مطابقة الفيديو مع القناة."
    status = item.get("status", {})
    upload = status.get("uploadStatus")
    processing = item.get("processingDetails", {}).get("processingStatus")
    if upload == "rejected":
        reason = status.get("rejectionReason")
        return "rejected", "سبب الرفض: " + reason if reason else "راجع استوديو يوتيوب لمعرفة السبب."
    if upload in ("failed", "deleted") or processing in ("failed", "terminated"):
        return "rejected", "حُذف الفيديو أو تعذّرت معالجته في يوتيوب."
    if upload == "uploaded" or processing == "processing":
        return "processing", ""
    if upload != "processed" or processing not in ("succeeded", None):
        return "review", "تعذّر تأكيد اكتمال المعالجة."
    privacy = status.get("privacyStatus")
    if privacy in ("private", "unlisted"):
        return privacy, ""
    region = item.get("contentDetails", {}).get("regionRestriction", {})
    if region.get("allowed") == []:
        return "blocked", "محظور في جميع البلدان."
    if "allowed" in region or region.get("blocked"):
        return "restricted", "توجد قيود جغرافية على المشاهدة."
    if privacy != "public" or processing != "succeeded" or not item.get("contentDetails", {}).get("duration"):
        return "review", "لم يؤكّد يوتيوب النشر العام واكتمال المعالجة."
    return "public", ""


def parse_channel(url: str) -> dict[str, str]:
    invalid = "أدخل رابط قناة يوتيوب صحيحًا أو معرّفها الذي يبدأ بعلامة @."
    value = url.strip()
    if value.startswith(("@", "/")) or re.fullmatch(r"UC[A-Za-z0-9_-]+", value):
        value = "https://youtube.com/" + value.removeprefix("/")
    elif "://" not in value:
        value = "https://" + value

    try:
        parsed = urlsplit(value)
        path = unquote(parsed.path, errors="strict").strip("/")
    except ValueError:
        raise YouTubeError(invalid) from None
    if parsed.scheme not in ("http", "https") or parsed.netloc.lower() not in (
        "youtube.com", "www.youtube.com", "m.youtube.com"
    ):
        raise YouTubeError(invalid)

    if re.fullmatch(r"(?:channel/)?UC[A-Za-z0-9_-]+", path):
        return {"id": path.removeprefix("channel/")}
    if path.startswith("c/"):
        raise YouTubeError("استخدم رابط القناة الذي يحتوي على المعرّف @handle بدلًا من رابط /c/.")
    if path.isprintable() and re.fullmatch(r"@[^\s/@?#\\]+", path):
        return {"forHandle": path}
    if path.isprintable() and re.fullmatch(r"user/[^\s/@?#\\]+", path):
        return {"forUsername": path.removeprefix("user/")}
    raise YouTubeError(invalid)


def resolve_channel(url: str) -> dict[str, str]:
    return _channel(**parse_channel(url))


def ensure_channel_matches(url: str) -> dict[str, str]:
    target = resolve_channel(url)
    current = my_channel()
    if target["id"] != current["id"]:
        raise YouTubeError(
            f"الرابط يخص قناة «{target['title']}» والقناة المتصلة هي «{current['title']}». "
            "صحّح الرابط أو اربط القناة المطلوبة."
        )
    return current


def build_metadata(
    caption: str, username: str, taken_at: str, privacy: str
) -> dict[str, dict[str, str | bool]]:
    if privacy not in {"public", "unlisted", "private"}:
        raise YouTubeError("اختر مستوى خصوصية صحيحًا.")
    caption = (caption or "").replace("<", "").replace(">", "")
    title = next((line for line in caption.splitlines() if line.strip()), "")
    title = " ".join(title.split())
    if len(title) > 100:
        end = title.rfind(" ", 0, 101)
        title = title[:end if end > 0 else 100]
    return {
        "snippet": {
            "title": title or f"فيديو من انستجرام – {taken_at[:10]}",
            "description": caption.encode("utf-8")[:5000].decode("utf-8", errors="ignore"),
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": db.get_setting("made_for_kids", "false") == "true",
        },
    }


class _Chunk:
    def __init__(self, stream: BinaryIO, should_stop: Callable[[], bool]) -> None:
        self.stream = stream
        self.should_stop = should_stop

    def read(self, size: int = -1) -> bytes:
        if self.should_stop():
            raise config.Stopped()
        return self.stream.read(size)


class _UploadTransport:
    """next_chunk creates the session and sends the first chunk in the same call."""

    def __init__(
        self,
        http: httplib2.Http,
        on_uri: Callable[[str], None],
        should_stop: Callable[[], bool],
    ) -> None:
        self.http = http
        self.credentials = getattr(http, "credentials", None)
        self.on_uri = on_uri
        self.should_stop = should_stop

    def request(
        self, uri: str, method: str, body: BinaryIO | str | None = None, **kwargs: object
    ) -> tuple[httplib2.Response, bytes]:
        if self.should_stop():
            raise config.Stopped()
        if method == "PUT" and body is not None and not isinstance(body, str):
            body = _Chunk(body, self.should_stop)
        response, content = self.http.request(uri, method, body=body, **kwargs)
        if response.get("location") and (
            (method == "POST" and response.status == 200) or response.status == 308
        ):
            self.on_uri(response["location"])
        return response, content


def _backoff(failures: int, should_stop: Callable[[], bool]) -> None:
    remaining = 2 ** (failures - 1) + random.random()
    while remaining > 0:
        if should_stop():
            raise config.Stopped()
        interval = min(remaining, 0.2)
        time.sleep(interval)
        remaining -= interval


def _send(
    request: HttpRequest,
    transport: _UploadTransport,
    on_progress: Callable[[int], None],
) -> str:
    failures = 0
    while True:
        try:
            progress, result = request.next_chunk(http=transport)
        except HttpError as error:
            failure = _http_error(error, session=bool(request.resumable_uri))
            if not isinstance(failure, YouTubeConnectionError):
                raise failure from None
        except RefreshError:
            raise YouTubeAuthError(AUTH_MESSAGE) from None
        except CONNECTION_ERRORS:
            failure = YouTubeConnectionError("انقطع الاتصال بيوتيوب أثناء الرفع.")
        else:
            failures = 0
            if result is not None:
                if not isinstance(result, dict) or not result.get("id"):
                    raise UploadSessionLost(LOST_MESSAGE)
                on_progress(100)
                return result["id"]
            on_progress(int(progress.progress() * 100))
            continue

        failures += 1
        if failures >= 8:
            raise failure from None
        request._in_error_state = True
        _backoff(failures, transport.should_stop)


def upload(
    path: Path,
    body: dict,
    resumable_uri: str | None,
    on_uri: Callable[[str], None],
    on_progress: Callable[[int], None],
    should_stop: Callable[[], bool],
) -> str:
    if should_stop():
        raise config.Stopped()
    with _service() as service:
        media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=CHUNK_SIZE, resumable=True)
        with media.stream():
            request = service.videos().insert(part="snippet,status", body=body, media_body=media)
            if resumable_uri:
                request.resumable_uri = resumable_uri
                request._in_error_state = True
            transport = _UploadTransport(request.http, on_uri, should_stop)
            return _send(request, transport, on_progress)
