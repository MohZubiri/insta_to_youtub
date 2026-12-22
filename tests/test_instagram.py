import json
import os
from pathlib import Path

import pytest

from app import config, instagram

COOKIE = ".instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tprivate-cookie"


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/My.Name_1/reels/?hl=ar",
    "instagram.com/my.Name_1?igsh=ab",
    "http://instagram.com/my.name_1/",
    "www.instagram.com/my.name_1",
    "@My.Name_1",
    " my.name_1 ",
])
def test_username(url: str) -> None:
    assert instagram.parse_username(url) == "my.name_1"


@pytest.mark.parametrize("url", [
    "https://other.com/abc", "https://instagram.com@other.com/abc",
    "instagram.com.evil/abc", "https://instagram.com/p/ABC/", "www.instagram.com/",
    "instagram.com/name/tagged", "ftp://instagram.com/name", "x" * 31,
    "user-name", "", "@", "p", "reel", "reels", "stories", "EXPLORE",
    "accounts", "tv", "share", "direct",
])
def test_username_rejects_invalid(url: str) -> None:
    with pytest.raises(instagram.InstagramError):
        instagram.parse_username(url)


def test_netscape_cookies() -> None:
    instagram.validate_cookies("# Netscape HTTP Cookie File\r\n#HttpOnly_" + COOKIE + "\r\n")
    instagram.validate_cookies(COOKIE[1:])
    for value in (
        "", "# sessionid=abc", COOKIE.replace("instagram.com", "evilinstagram.com"),
        COOKIE.replace("instagram.com", "instagram.com.evil"), COOKIE.replace("sessionid", "other"),
        COOKIE.replace("\t", " "), COOKIE.replace("private-cookie", ""), COOKIE + "\nmalformed",
    ):
        with pytest.raises(instagram.InstagramAuthError):
            instagram.validate_cookies(value)


@pytest.mark.parametrize(("detail", "error"), [
    ("AuthRequired", instagram.InstagramAuthError),
    ("HTTP redirect to challenge page", instagram.InstagramAuthError),
    ("missing session", instagram.InstagramAuthError),
    ("HTTP 429", instagram.InstagramRateLimited),
    ("NotFoundError: Requested user could not be found", instagram.InstagramNotFound),
    ("Connection reset by peer", instagram.InstagramConnectionError),
    # Captured from a real listing with an expired session.
    ("[{'error': 'UnboundLocalError', 'message': \"cannot access local variable 'page'\"}]\n"
     "[urllib3.connectionpool][debug] https://www.instagram.com:443 "
     "\"GET /accounts/login/?next=https%3A%2F%2Fwww.instagram.com%2F&is_from_rle HTTP/1.1\" 429 0",
     instagram.InstagramAuthError),
    # A missing account hits the same gallery-dl bug, with the 404 only in the traceback.
    ("[{'error': 'UnboundLocalError', 'message': \"cannot access local variable 'page'\"}]\n"
     "[instagram][debug] \nTraceback (most recent call last):\n"
     "  File \"urllib3/connectionpool.py\", line 1, in urlopen\n"
     "gallery_dl.exception.HttpError: '404 Not Found' for 'https://www.instagram.com/nobody/'",
     instagram.InstagramNotFound),
    # Keywords in the account name are not evidence.
    ("HttpError: '429 Too Many Requests' for 'https://www.instagram.com/login_challenge/'",
     instagram.InstagramRateLimited),
])
def test_error_classification(detail: str, error: type[Exception]) -> None:
    assert isinstance(instagram.classify_error(detail), error)


@pytest.fixture
def gallery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config.write_secret(config.COOKIES_FILE, COOKIE)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    script = tmp_path / "gallery_dl.py"
    script.write_text(
        """
import json
import os
import signal
import sys
import time
from pathlib import Path

root = Path(__file__).parent
args = sys.argv[1:]
with (root / "calls").open("a") as f:
    print(json.dumps(args), file=f)
mode = os.environ.get("FAKE_MODE", "")
if mode == "http":
    print(json.dumps([-1, {"error": "HttpError", "message": "HTTP 500 private-cookie"}]))
elif mode == "auth":
    print("redirect to /accounts/login/?secret=private-cookie", file=sys.stderr)
    print(json.dumps([-1, {"error": "HttpError", "message": "429 Too Many Requests"}]))
elif mode == "exit":
    print("Please wait a few minutes", file=sys.stderr)
    sys.exit(1)
elif mode in ("stall", "partial"):
    if mode == "partial":
        print("[", end="", flush=True)
    (root / "pid").write_text(str(os.getpid()))
    signal.setitimer(signal.ITIMER_REAL, 0.95)
    signal.pause()
elif "-D" in args:
    dest = Path(args[args.index("-D") + 1])
    if mode != "missing":
        (dest / "123.mp4").write_bytes(b"" if mode == "empty" else b"video")
else:
    print("x" * 200000, file=sys.stderr)
    print(json.dumps([2, {"post_shortcode": "abc"}]))
    print(json.dumps([3, "image", {"video_url": None, "media_id": 2}]))
    video = {"video_url": "signed-url", "post_shortcode": "abc", "media_id": 123,
             "description": "مثال", "date": "2025-02-01 12:00:00"}
    print(json.dumps([3, "url", video]), flush=True)
    if mode == "stream":
        for _ in range(80):
            if (root / "progress").exists():
                break
            time.sleep(0.01)
        else:
            sys.exit(1)
    if args[-1].endswith("/reels/"):
        print(json.dumps([3, "url", {**video, "media_id": "123"}]))
        print(json.dumps([3, "url", {**video, "media_id": 456}]), end="")
""",
        encoding="utf-8",
    )
    return tmp_path


def test_streaming_posts_and_reels(gallery: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_MODE", "stream")
    progress = []

    def note(count: int) -> None:
        progress.append(count)
        (gallery / "progress").touch()

    result = instagram.list_videos("test", "all", note, lambda: False)
    assert [item["media_id"] for item in result] == ["123", "456"]
    assert result[0] == {
        "shortcode": "abc", "media_id": "123", "caption": "مثال",
        "taken_at": "2025-02-01 12:00:00",
    }
    assert "signed-url" not in str(result)
    assert progress == [1, 2]
    calls = [json.loads(row) for row in (gallery / "calls").read_text().splitlines()]
    assert calls == [
        [
            "--config-ignore", "-C", str(config.COOKIES_FILE), "-v", "-j", "-o",
                "output.jsonl=true",
            "-o", "videos=merged", "-R", "2", f"https://www.instagram.com/test/{section}/",
        ] for section in ("posts", "reels")
    ]


def test_posts_only(gallery: Path) -> None:
    result = instagram.list_videos("test", "posts", lambda _: None, lambda: False)
    assert len(result) == 1
    assert len((gallery / "calls").read_text().splitlines()) == 1


@pytest.mark.parametrize(("mode", "error"), [
    ("http", instagram.InstagramError),
    ("auth", instagram.InstagramAuthError),
    ("exit", instagram.InstagramRateLimited),
])
def test_scan_error(
    gallery: Path, monkeypatch: pytest.MonkeyPatch, mode: str, error: type[Exception]
) -> None:
    monkeypatch.setenv("FAKE_MODE", mode)
    with pytest.raises(error) as exc:
        instagram.list_videos("test", "all", lambda _: None, lambda: False)
    assert "private-cookie" not in str(exc.value)
    assert len((gallery / "calls").read_text().splitlines()) == 1


@pytest.mark.parametrize("mode", ["stall", "partial"])
def test_pause_before_newline(
    gallery: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("FAKE_MODE", mode)
    pid_file = gallery / "pid"
    with pytest.raises(config.Stopped):
        instagram.list_videos("test", "all", lambda _: None, pid_file.exists)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_download_command_and_validation(gallery: Path) -> None:
    for shortcode, media_id in [("../a", "123"), ("abc", "' or True"), ("?", "123")]:
        with pytest.raises(instagram.InstagramError):
            instagram.download(shortcode, media_id, config.DOWNLOADS, lambda: False)
    assert not (gallery / "calls").exists()
    path = instagram.download("_A-1", "123", config.DOWNLOADS, lambda: False)
    assert path.read_bytes() == b"video"
    args = json.loads((gallery / "calls").read_text())
    assert args[-1] == "https://www.instagram.com/p/_A-1/"
    assert args[args.index("--filter") + 1] == "str(media_id) == '123'"
    assert args[args.index("-f") + 1] == "{media_id}.{extension}"
    assert "cookies-update=false" in args


@pytest.mark.parametrize("mode", ["missing", "empty"])
def test_download_requires_mp4(
    gallery: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("FAKE_MODE", mode)
    with pytest.raises(instagram.InstagramError):
        instagram.download("ABC", "123", config.DOWNLOADS, lambda: False)


def test_download_timeout(gallery: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_MODE", "stall")
    monkeypatch.setattr(instagram, "_DOWNLOAD_TIMEOUT", 0.15)
    with pytest.raises(instagram.InstagramConnectionError):
        instagram.download("ABC", "123", config.DOWNLOADS, lambda: False)
