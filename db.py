"""Shared SQLite store for items marked for deletion.

The web app only adds and removes marks here. worker.py is the only code that
deletes files or folders on disk.
"""
import os
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(os.environ.get("POTATO_DB", "/config/potato.db"))
# How long a marked item waits before the worker removes it. Until then it can be restored.
DELETE_DELAY = int(float(os.environ.get("POTATO_DELETE_DELAY_HOURS", "24")) * 3600)

SCHEMA = """
CREATE TABLE IF NOT EXISTS marks (
    id INTEGER PRIMARY KEY,
    rel TEXT NOT NULL UNIQUE,        -- path relative to DATA_ROOT
    is_dir INTEGER NOT NULL,
    size INTEGER NOT NULL,           -- at marking time; the worker checks it again
    mtime INTEGER NOT NULL,          -- at marking time; the worker checks it again
    marked_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | deleting | done | skipped
    attempts INTEGER NOT NULL DEFAULT 0,
    next_try INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    finished_at INTEGER
);
"""

ACTIVE = ("pending", "deleting")


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(SCHEMA)
    return conn


def mark(rel: str, is_dir: bool, size: int, mtime: int) -> None:
    """Mark an item for deletion (or re-mark one that was skipped or already handled)."""
    now = int(time.time())
    with connect() as conn:
        conn.execute(
            """INSERT INTO marks (rel, is_dir, size, mtime, marked_at, status, next_try)
               VALUES (?, ?, ?, ?, ?, 'pending', ?)
               ON CONFLICT(rel) DO UPDATE SET is_dir=excluded.is_dir, size=excluded.size,
                 mtime=excluded.mtime, marked_at=excluded.marked_at, status='pending', attempts=0,
                 next_try=excluded.next_try, last_error=NULL, finished_at=NULL""",
            (rel, int(is_dir), size, mtime, now, now + DELETE_DELAY),
        )


def unmark(rel: str) -> bool:
    """Restore an item. Refused while the worker is in the middle of deleting it."""
    with connect() as conn:
        cur = conn.execute("DELETE FROM marks WHERE rel = ? AND status = 'pending'", (rel,))
        return cur.rowcount > 0


def active_marks() -> dict[str, sqlite3.Row]:
    """Marks the file manager should treat as deleted, keyed by relative path."""
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM marks WHERE status IN ({','.join('?' * len(ACTIVE))})", ACTIVE
        ).fetchall()
    return {row["rel"]: row for row in rows}


def queue() -> list[sqlite3.Row]:
    """Everything waiting for the worker, soonest first."""
    with connect() as conn:
        return conn.execute(
            f"SELECT * FROM marks WHERE status IN ({','.join('?' * len(ACTIVE))}) ORDER BY next_try, rel", ACTIVE
        ).fetchall()


def expedite(rel: str | None = None) -> int:
    """Make marked items due now (one, or all when rel is None). The worker still does the deleting."""
    now = int(time.time())
    with connect() as conn:
        if rel is None:
            cur = conn.execute("UPDATE marks SET next_try = ? WHERE status = 'pending'", (now,))
        else:
            cur = conn.execute("UPDATE marks SET next_try = ? WHERE status = 'pending' AND rel = ?", (now, rel))
        return cur.rowcount
