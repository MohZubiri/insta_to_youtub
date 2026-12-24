import os
import re
import tempfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("PORT", "5000"))
PUBLIC_HOST = os.environ.get("I2Y_PUBLIC_HOST", "").strip().lower()
if PUBLIC_HOST and not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", PUBLIC_HOST):
    raise ValueError("I2Y_PUBLIC_HOST must be a DNS name without scheme, port or path")


def browser_origin() -> str:
    if PUBLIC_HOST:
        return f"https://{PUBLIC_HOST}"
    return "http://localhost" + (f":{PORT}" if PORT != 80 else "")


DATA_DIR = Path(os.environ.get("I2Y_DATA_DIR", PROJECT / "data")).expanduser().resolve()
DATABASE = DATA_DIR / "queue.sqlite3"
COOKIES_FILE = DATA_DIR / "cookies.txt"
CLIENT_SECRET_FILE = DATA_DIR / "client_secret.json"
TOKEN_FILE = DATA_DIR / "token.json"
DOWNLOADS = DATA_DIR / "downloads"


class Stopped(Exception):
    """The user interrupted the current operation."""


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    DATA_DIR.chmod(0o700)


def write_secret(path: Path, text: str) -> None:
    ensure_data_dir()
    fd, name = tempfile.mkstemp(dir=DATA_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
