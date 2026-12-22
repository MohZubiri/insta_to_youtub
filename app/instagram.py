import json
import os
import re
import selectors
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import urlsplit

from . import config

_RESERVED = {"p", "reel", "reels", "stories", "explore", "accounts", "tv", "share", "direct"}
_DOWNLOAD_TIMEOUT = 15 * 60
_ROOT = "https://www.instagram.com"
StopCheck = Callable[[], bool]


class InstagramError(ValueError):
    pass


class InstagramAuthError(InstagramError):
    pass


class InstagramRateLimited(InstagramError):
    pass


class InstagramNotFound(InstagramError):
    pass


class InstagramConnectionError(InstagramError):
    pass


def parse_username(url: str) -> str:
    invalid = InstagramError("أدخل اسم مستخدم إنستجرام أو رابط الملف الشخصي الصحيح.")
    value = url.strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if "/" in value:
        try:
            parts = urlsplit(value if "://" in value else "//" + value.removeprefix("//"))
        except ValueError:
            raise invalid from None
        if parts.scheme not in ("", "http", "https") or parts.netloc.lower() not in (
            "instagram.com", "www.instagram.com"
        ):
            raise invalid
        name = parts.path.removeprefix("/").removesuffix("/reels")
    else:
        name = value.removeprefix("@")
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", name):
        raise invalid
    name = name.lower()
    if name in _RESERVED or name in {".", "..", "instagram.com", "www.instagram.com"}:
        raise invalid
    return name


def validate_cookies(text: str) -> None:
    found = False
    for line in text.removeprefix("\ufeff").splitlines():
        line = line.lstrip(" ")
        if line.startswith("#HttpOnly_"):
            line = line.removeprefix("#HttpOnly_")
        elif not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if (
            len(fields) != 7
            or fields[1] not in {"TRUE", "FALSE"}
            or fields[3] not in {"TRUE", "FALSE"}
            or (fields[4] and not re.fullmatch(r"-?[0-9]+", fields[4]))
        ):
            raise InstagramAuthError("صدّر ملف cookies.txt بتنسيق Netscape ثم ارفعه من جديد.")
        domain, _, _, _, _, key, value = fields
        host = domain.lower().removeprefix(".")
        if host == "instagram.com" or host.endswith(".instagram.com"):
            if key == "sessionid" and value.strip():
                found = True
    if not found:
        raise InstagramAuthError("ملف الارتباط يفتقد جلسة إنستجرام صالحة (sessionid).")


def classify_error(detail: str) -> InstagramError:
    # Never expose raw subprocess output. It may contain signed URLs or cookies.
    # An expired session can surface only as a debug line: gallery-dl then reports an
    # unrelated UnboundLocalError, so look for the redirect before dropping debug output.
    redirected = re.search(r"/accounts/login/|/challenge/", detail)
    lines = (line for line in detail.splitlines()
             if "][debug]" not in line and not line.startswith("  "))
    # Account names inside URLs must not match the keywords below.
    text = re.sub(r"instagram\.com/[^\s'\"]*", "instagram.com", "\n".join(lines).lower())
    if redirected or re.search(
        r"login|log in|challenge|authrequired|authenticationerror|authorizationerror|"
        r"credentials required|(?:missing|no|invalid) session|"
        r"session(?:id)? (?:missing|expired|is empty|required)|\b401\b", text
    ):
        return InstagramAuthError(
            "تعذّر تسجيل الدخول إلى إنستجرام. حدّث ملف الارتباط ثم استأنف النقل. (AuthRequired)"
        )
    if re.search(r"\b429\b|please wait a few minutes", text):
        return InstagramRateLimited("طلب إنستجرام الانتظار قبل المحاولة مجدداً. (HTTP 429)")
    if re.search(r"\b404\b|notfound|not found|could not be found", text):
        return InstagramNotFound("لم يعثر إنستجرام على الحساب أو المنشور. (NotFound)")
    if re.search(r"connection|timed out|timeout|network|nameresolution|getaddrinfo", text):
        return InstagramConnectionError("تعذّر الاتصال بإنستجرام. (ConnectionError)")
    code = re.search(r"\b[45][0-9]{2}\b", text)
    known = ("HttpError", "AbortExtraction", "JSONDecodeError", "NoExtractorError", "DownloadError")
    hint = f"HTTP {code[0]}" if code else next((name for name in known if name in detail), "gallery-dl")
    return InstagramError(f"تعذّر جلب البيانات من إنستجرام. ({hint})")


def _stream(
    process: subprocess.Popen[bytes], should_stop: StopCheck, deadline: float | None
) -> Iterator[bytes]:
    # A blocking readline would delay pause indefinitely on a quiet or partial line.
    assert process.stdout is not None
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        partial = b""
        while selector.get_map() or process.poll() is None:
            if should_stop():
                raise config.Stopped
            if deadline is not None and time.monotonic() >= deadline:
                raise InstagramConnectionError("انتهت مهلة تنزيل الفيديو. (Timeout)")
            if not selector.select(timeout=0.1):
                continue
            data = os.read(process.stdout.fileno(), 65536)
            if not data:
                selector.unregister(process.stdout)
                if partial:
                    yield partial
                continue
            *lines, partial = (partial + data).split(b"\n")
            for line in lines:
                if should_stop():
                    raise config.Stopped
                yield line


def _record(line: bytes, on_file: Callable[[dict[str, object]], None]) -> str | None:
    try:
        record = json.loads(line)
    except ValueError:
        raise InstagramError("تعذّرت قراءة نتائج الفحص. (JSONL)") from None
    if not isinstance(record, list) or not record:
        raise InstagramError("صيغة نتيجة الفحص غير صالحة. (JSONL)")
    if record[0] == -1:
        return str(record[1:])[:4096]
    if record[0] == 3:
        if len(record) != 3 or not isinstance(record[2], dict):
            raise InstagramError("صيغة سجل الملف غير صالحة. (JSONL)")
        on_file(record[2])
    return None


def _run(
    args: list[str],
    should_stop: StopCheck,
    on_file: Callable[[dict[str, object]], None] | None = None,
) -> str:
    if should_stop():
        raise config.Stopped
    try:
        validate_cookies(config.COOKIES_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        raise InstagramAuthError("ارفع ملف ارتباط إنستجرام صالحاً. (cookies.txt)") from None
    command = [
        sys.executable, "-m", "gallery_dl", "--config-ignore", "-C", str(config.COOKIES_FILE),
        *args,
    ]
    deadline = None if on_file else time.monotonic() + _DOWNLOAD_TIMEOUT
    env = {**os.environ, "XDG_CACHE_HOME": str(config.DATA_DIR)}
    with tempfile.TemporaryFile(dir=config.DATA_DIR) as errors, subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors, env=env
    ) as process:
        failures = []
        try:
            for line in _stream(process, should_stop, deadline):
                if on_file is None or not line.strip():
                    continue
                if failure := _record(line, on_file):
                    failures.append(failure)
        finally:
            if process.poll() is None:
                process.kill()
        errors.seek(max(0, errors.tell() - 16384))
        detail = errors.read().decode("utf-8", errors="replace")
        if failures or process.returncode != 0:
            raise classify_error("\n".join([*failures, detail]))
        return detail


def _check_media(shortcode: str, media_id: str) -> None:
    if not re.fullmatch(r"[0-9]+", media_id) or not re.fullmatch(r"[A-Za-z0-9_-]+", shortcode):
        raise InstagramError("معرّف فيديو إنستجرام أو رمز المنشور غير صالح.")


def list_videos(
    username: str, source: str, on_progress: Callable[[int], None], should_stop: StopCheck
) -> list[dict[str, str]]:
    username = parse_username(username)
    if source not in {"all", "posts"}:
        raise InstagramError("مصدر الفيديوهات غير صالح.")
    videos: dict[str, dict[str, str]] = {}

    def collect(meta: dict[str, object]) -> None:
        if not meta.get("video_url"):
            return
        media_id = str(meta.get("media_id") or "")
        shortcode = str(meta.get("post_shortcode") or "")
        _check_media(shortcode, media_id)
        if media_id in videos:
            return
        videos[media_id] = {
            "media_id": media_id,
            "shortcode": shortcode,
            "caption": str(meta.get("description") or ""),
            "taken_at": str(meta.get("date") or ""),
        }
        on_progress(len(videos))

    for section in ("posts", "reels") if source == "all" else ("posts",):
        _run(
            [
                "-v", "-j", "-o", "output.jsonl=true", "-o", "videos=merged", "-R", "2",
                f"{_ROOT}/{username}/{section}/",
            ],
            should_stop,
            collect,
        )
    return list(videos.values())


def download(shortcode: str, media_id: str, dest_dir: Path, should_stop: StopCheck) -> Path:
    media_id = str(media_id)
    _check_media(shortcode, media_id)
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = dest_dir / f"{media_id}.mp4"
    # gallery-dl ordinarily rewrites cookies.txt after a download.
    detail = _run(
        [
            "-o", "videos=merged", "-o", "cookies-update=false", "-R", "2",
            "-D", str(dest_dir), "-f", "{media_id}.{extension}",
            "--filter", f"str(media_id) == '{media_id}'", f"{_ROOT}/p/{shortcode}/",
        ],
        should_stop,
    )
    if not path.is_file() or path.stat().st_size == 0:
        if detail:
            raise classify_error(detail)
        raise InstagramError("لم يتم تنزيل ملف فيديو صالح من إنستجرام. (MP4)")
    return path
