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
-- Lines the web app and the worker printed, for the Log page (run.py saves them).
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    source TEXT NOT NULL,            -- worker | web | system
    level TEXT NOT NULL,             -- info | ok | warn | error
    line TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS log_by_source ON log (source, id);
-- Copy and move jobs. The web app queues them; worker.py carries them out.
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,              -- copy | move
    src TEXT NOT NULL,               -- item to copy or move, relative to DATA_ROOT
    dest_dir TEXT NOT NULL,          -- folder to put it in
    dest TEXT,                       -- where it ended up (set by the worker)
    is_dir INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | running | cancelling | done | failed | cancelled
    total_bytes INTEGER NOT NULL DEFAULT 0,
    done_bytes INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    finished_at INTEGER,
    note TEXT                        -- how it went, or why it failed
);
"""
LOG_KEEP_ROWS = 20000
LOG_KEEP_DAYS = 30

ACTIVE = ("pending", "deleting")


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(SCHEMA)
    return conn


def mark(rel: str, is_dir: bool, size: int, mtime: int, conn: sqlite3.Connection | None = None) -> None:
    """Mark an item for deletion (or re-mark one that was skipped or already handled).

    With conn, the mark joins that connection's transaction.
    """
    now = int(time.time())
    if conn is None:
        with connect() as own:
            return mark(rel, is_dir, size, mtime, own)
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


def add_log(entries: list[tuple[float, str, str, str]]) -> None:
    """Save (time, source, level, line) entries."""
    with connect() as conn:
        conn.executemany("INSERT INTO log (ts, source, level, line) VALUES (?, ?, ?, ?)", entries)


def read_log(source: str | None, before: int | None = None, after: int | None = None,
             limit: int = 200) -> list[sqlite3.Row]:
    """Log lines, newest first: the latest ones, ones older than before, or ones newer than after."""
    where, args = [], []
    if source:
        where.append("source = ?")
        args.append(source)
    if after is not None:
        where.append("id > ?")
        args.append(after)
    if before is not None:
        where.append("id < ?")
        args.append(before)
    sql = "SELECT * FROM log" + (" WHERE " + " AND ".join(where) if where else "")
    # Newer than after: the oldest of those first, so a big gap is filled in order.
    sql += " ORDER BY id " + ("ASC" if after is not None else "DESC") + " LIMIT ?"
    with connect() as conn:
        rows = conn.execute(sql, (*args, limit)).fetchall()
    return rows[::-1] if after is not None else rows


def prune_log() -> None:
    """Keep the log to the last LOG_KEEP_ROWS lines and LOG_KEEP_DAYS days."""
    with connect() as conn:
        conn.execute("DELETE FROM log WHERE ts < ?", (time.time() - LOG_KEEP_DAYS * 86400,))
        conn.execute("DELETE FROM log WHERE id <= (SELECT MAX(id) FROM log) - ?", (LOG_KEEP_ROWS,))


JOB_ACTIVE = ("pending", "running", "cancelling")


def add_jobs(kind: str, items: list[tuple[str, bool]], dest_dir: str) -> int:
    """Queue a copy or move of each (relative path, is folder) into dest_dir."""
    now = int(time.time())
    with connect() as conn:
        conn.executemany(
            "INSERT INTO jobs (kind, src, dest_dir, is_dir, created_at) VALUES (?, ?, ?, ?, ?)",
            [(kind, rel, dest_dir, int(is_dir), now) for rel, is_dir in items],
        )
    return len(items)


def jobs_view(recent_seconds: int = 600) -> list[sqlite3.Row]:
    """Jobs still to do or under way, and ones that finished in the last few minutes."""
    with connect() as conn:
        return conn.execute(
            f"""SELECT * FROM jobs WHERE status IN ({','.join('?' * len(JOB_ACTIVE))}) OR finished_at >= ?
                ORDER BY id""",
            (*JOB_ACTIVE, int(time.time()) - recent_seconds),
        ).fetchall()


def cancel_job(job_id: int) -> bool:
    """Cancel a waiting job, or ask the worker to stop one under way."""
    now = int(time.time())
    with connect() as conn:
        cur = conn.execute(
            "UPDATE jobs SET status = 'cancelled', finished_at = ?, note = 'Cancelled.' WHERE id = ? AND status = 'pending'",
            (now, job_id),
        )
        if cur.rowcount:
            return True
        cur = conn.execute("UPDATE jobs SET status = 'cancelling' WHERE id = ? AND status = 'running'", (job_id,))
        return cur.rowcount > 0


def rename_marks(old: str, new: str, conn: sqlite3.Connection) -> None:
    """After a folder is renamed into place, keep the marks of items inside it pointing at them."""
    conn.execute(
        "UPDATE marks SET rel = ? || substr(rel, ?) WHERE rel LIKE ? ESCAPE '\\' AND status IN ('pending', 'deleting')",
        (new, len(old) + 1, old.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"),
    )
