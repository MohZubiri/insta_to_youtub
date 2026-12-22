import socket
import tempfile
from pathlib import Path

import pytest

from app import config, db


def pytest_configure(config: pytest.Config) -> None:
    if not config.option.basetemp:
        cache = config.rootpath / ".pytest_cache"
        cache.mkdir(exist_ok=True)
        private = tempfile.TemporaryDirectory(dir=cache)
        config.option.basetemp = str(Path(private.name) / "tests")
        config.add_cleanup(private.cleanup)


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    def offline(*args: object, **kwargs: object) -> None:
        pytest.fail("Unexpected network access")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    data = tmp_path / "data"
    monkeypatch.setenv("I2Y_DATA_DIR", str(data))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(config, "DATA_DIR", data)
    for field in ("DATABASE", "COOKIES_FILE", "CLIENT_SECRET_FILE", "TOKEN_FILE", "DOWNLOADS"):
        monkeypatch.setattr(config, field, data / getattr(config, field).name)
    db.init_db()
    return data
