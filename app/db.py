import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from . import config

Row = dict[str, Any]
PAGE_SIZE = 50
# Instagram IDs are decimal strings and can exceed SQLite's integer range.
ORDER = "taken_at, length(ltrim(media_id, '0')), ltrim(media_id, '0'), media_id"
SCOPE = """channel_id = (SELECT channel_id FROM job)
           AND username = (SELECT instagram_username FROM job)"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS job (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    instagram_username TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    channel_title TEXT NOT NULL,
    channel_url TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('all','posts')),
    privacy TEXT NOT NULL CHECK (privacy IN ('public','unlisted','private')),
    state TEXT NOT NULL CHECK (state IN ('scanning','running','paused','finished','error')),
    message TEXT NOT NULL DEFAULT '',
    resume_at TEXT,
    scanned INTEGER NOT NULL DEFAULT 0,
    scan_complete INTEGER NOT NULL DEFAULT 0,
    connection_failures INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY,
    channel_id TEXT NOT NULL,
    username TEXT NOT NULL,
    media_id TEXT NOT NULL,
    shortcode TEXT NOT NULL,
    caption TEXT NOT NULL,
    taken_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','downloading','uploading','done','failed')),
    selected INTEGER NOT NULL DEFAULT 1,
    progress INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    youtube_id TEXT,
    resumable_uri TEXT,
    file_path TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(channel_id, media_id)
);
CREATE INDEX IF NOT EXISTS by_queue ON videos(channel_id, username, status, taken_at);
"""


@contextmanager
def connect(*, write: bool = False, initialize: bool = False) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(config.DATABASE)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        if initialize:
            conn.execute("PRAGMA journal_mode = WAL")
        else:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    config.ensure_data_dir()
    with connect(initialize=True) as conn:
        conn.executescript(SCHEMA)
    with connect(write=True) as conn:
        if not any(row["name"] == "selected" for row in conn.execute("PRAGMA table_info(videos)")):
            conn.execute("ALTER TABLE videos ADD COLUMN selected INTEGER NOT NULL DEFAULT 1")


def get_setting(key: str, default: str = "") -> str:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default


def set_setting(key: str, value: str) -> None:
    with connect(write=True) as conn:
        conn.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))


def pop_setting(key: str) -> str | None:
    with connect(write=True) as conn:
        row = conn.execute("DELETE FROM settings WHERE key = ? RETURNING value", (key,)).fetchone()
        return row[0] if row else None


def create_job(instagram_username: str, channel_id: str, channel_title: str,
               channel_url: str, source: str, privacy: str, made_for_kids: bool,
               select_all: bool = True) -> None:
    with connect(write=True) as conn:
        conn.execute("DELETE FROM job")
        conn.execute(
            """INSERT INTO job(id, instagram_username, channel_id, channel_title,
                               channel_url, source, privacy, state)
               VALUES (1, ?, ?, ?, ?, ?, ?, 'scanning')""",
            (instagram_username, channel_id, channel_title, channel_url, source, privacy),
        )
        conn.executemany(
            "INSERT OR REPLACE INTO settings VALUES (?, ?)",
            [("made_for_kids", "true" if made_for_kids else "false"),
             ("select_all", "true" if select_all else "false")],
        )
        if not select_all:
            conn.execute(
                f"""UPDATE videos SET selected = 0, updated_at = CURRENT_TIMESTAMP
                    WHERE {SCOPE} AND status = 'pending' AND resumable_uri IS NULL"""
            )


def get_job() -> Row | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM job").fetchone()
        return dict(row) if row else None


def _update(table: str, row_id: int, fields: Row) -> None:
    columns = ", ".join(f"{key} = ?" for key in fields)
    # A later interruption must never turn a confirmed upload back into a pending one.
    guard = " AND status != 'done'" if table == "videos" else ""
    with connect(write=True) as conn:
        conn.execute(
            f"UPDATE {table} SET {columns}, updated_at = CURRENT_TIMESTAMP WHERE id = ?{guard}",
            (*fields.values(), row_id),
        )


def update_job(**fields: object) -> None:
    _update("job", 1, fields)


def update_video(video_id: int, **fields: object) -> None:
    _update("videos", video_id, fields)


def insert_videos(channel_id: str, username: str, videos: Iterable[Row],
                  selected: bool = True) -> None:
    with connect(write=True) as conn:
        conn.executemany(
            """INSERT INTO videos(channel_id, username, media_id, shortcode, caption, taken_at, selected)
               VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(channel_id, media_id) DO NOTHING""",
            ((channel_id, username, video["media_id"], video["shortcode"],
              video["caption"], video["taken_at"], selected) for video in videos),
        )


def next_video() -> Row | None:
    with connect() as conn:
        row = conn.execute(
            f"""SELECT * FROM videos WHERE {SCOPE} AND status = 'pending' AND selected = 1
                ORDER BY {ORDER} LIMIT 1"""
        ).fetchone()
        return dict(row) if row else None


def select_videos(ids: list[int] | None) -> int:
    with connect(write=True) as conn:
        return conn.execute(
            f"""UPDATE videos SET selected = 1, updated_at = CURRENT_TIMESTAMP
                WHERE {SCOPE} AND status = 'pending' AND selected = 0
                AND (:ids IS NULL OR id IN (SELECT value FROM json_each(:ids)))""",
            {"ids": json.dumps(ids) if ids is not None else None},
        ).rowcount


def unselect_video(video_id: int) -> bool:
    with connect(write=True) as conn:
        return conn.execute(
            f"""UPDATE videos SET selected = 0, updated_at = CURRENT_TIMESTAMP
                WHERE {SCOPE} AND id = ? AND status = 'pending' AND selected = 1
                AND resumable_uri IS NULL""",
            (video_id,),
        ).rowcount > 0


def interrupted_videos() -> list[Row]:
    with connect() as conn:
        return [dict(row) for row in conn.execute(
            """SELECT * FROM videos WHERE status IN ('downloading','uploading')
               OR (status = 'pending' AND resumable_uri IS NOT NULL)"""
        )]


def retry_failed(video_id: int | None = None) -> int:
    with connect(write=True) as conn:
        changed = conn.execute(
            f"""UPDATE videos SET status = 'pending', selected = 1, error = '', progress = 0,
                    resumable_uri = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE {SCOPE} AND status = 'failed' AND (? IS NULL OR id = ?)""",
            (video_id, video_id),
        ).rowcount
        if changed:
            conn.execute(
                """UPDATE job SET state = 'running', message = '', updated_at = CURRENT_TIMESTAMP
                   WHERE state = 'finished'"""
            )
        return changed


def status() -> Row:
    with connect() as conn:
        job = conn.execute(
            """SELECT instagram_username, channel_id, channel_title, channel_url, source,
                      privacy, state, message, resume_at, scanned, scan_complete FROM job"""
        ).fetchone()
        counters = dict(conn.execute(
            f"""SELECT count(*) AS total, count(*) FILTER (WHERE status = 'done') AS done,
                count(*) FILTER (WHERE status = 'failed') AS failed,
                count(*) FILTER (WHERE status = 'pending' AND selected = 0) AS available
                FROM videos WHERE {SCOPE}"""
        ).fetchone())
        counters["total"] -= counters["available"]
        counters["remaining"] = counters["total"] - counters["done"] - counters["failed"]
        counters["scanned"] = job["scanned"] if job else 0
        current = conn.execute(
            f"""SELECT caption, status AS stage, progress FROM videos
                WHERE {SCOPE} AND status IN ('downloading','uploading') LIMIT 1"""
        ).fetchone()
        public_job = dict(job) if job else None
        if public_job:
            settings = dict(conn.execute(
                "SELECT key, value FROM settings WHERE key IN ('made_for_kids', 'select_all')"
            ))
            public_job["made_for_kids"] = settings.get("made_for_kids") == "true"
            public_job["select_all"] = settings.get("select_all", "true") == "true"
            public_job["scan_complete"] = bool(job["scan_complete"])
        return {
            "job": public_job,
            "counters": counters,
            "current": dict(current) if current else None,
            "resume_at": job["resume_at"] if job else None,
        }


def list_videos(status: str, page: int) -> Row:
    condition = {
        "": "1",
        "available": "status = 'pending' AND selected = 0",
        "waiting": "status IN ('pending','downloading','uploading') AND selected = 1",
        "pending": "status = 'pending' AND selected = 1",
        "downloading": "status = 'downloading'",
        "uploading": "status = 'uploading'",
        "failed": "status = 'failed'",
        "done": "status = 'done'",
    }[status]
    where = f"{SCOPE} AND {condition}"
    with connect() as conn:
        total = conn.execute(f"SELECT count(*) FROM videos WHERE {where}").fetchone()[0]
        videos = conn.execute(
            f"""SELECT id, caption, shortcode, status, progress, taken_at, error, youtube_id
                FROM videos WHERE {where} ORDER BY {ORDER} LIMIT ? OFFSET ?""",
            (PAGE_SIZE, (page - 1) * PAGE_SIZE),
        )
        return {"videos": [dict(row) for row in videos], "total": total,
                "page": page, "pages": (total + PAGE_SIZE - 1) // PAGE_SIZE}
