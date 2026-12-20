"""Shared SQLite store for items marked for deletion.

The web app only adds and removes marks here. worker.py is the only code that
deletes files or folders on disk.
"""
import json
import os
import posixpath
import re
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(os.environ.get("POTATO_DB", "/config/potato.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS tautulli_cache (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    source TEXT, refreshed INTEGER, items TEXT, requested INTEGER DEFAULT 0, error TEXT
);
CREATE TABLE IF NOT EXISTS tautulli_attempts (
    src TEXT PRIMARY KEY, size INTEGER, mtime INTEGER
);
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
-- Options saved from the Options dialog (see settings.py).
-- Potato: videos to shrink. The web app queues them; worker.py does them one at a time.
CREATE TABLE IF NOT EXISTS shrinks (
    id INTEGER PRIMARY KEY,
    src TEXT NOT NULL,               -- video, relative to DATA_ROOT
    options TEXT NOT NULL,           -- JSON: codec, quality, height, audio, skip_same
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | running | cancelling | done | skipped | failed | cancelled
    stage TEXT,                      -- while running: copying | encoding | checking | replacing
    progress REAL NOT NULL DEFAULT 0,          -- 0 to 1 within the stage
    speed TEXT,                      -- while encoding, e.g. "1.4x"
    src_size INTEGER NOT NULL DEFAULT 0,
    new_size INTEGER,
    dest TEXT,                       -- the new file, relative to DATA_ROOT
    old TEXT,                        -- what the original is renamed to while swapping (name.old)
    temp TEXT,                       -- the new file's temporary name next to the original
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER,
    note TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- Devices that are signed in: a hash of the random value in each one's cookie.
CREATE TABLE IF NOT EXISTS sign_ins (
    id TEXT PRIMARY KEY,
    seen INTEGER NOT NULL            -- last used, to within an hour
);
-- Running totals that outlive the lists above: created_at, saved_bytes, shrunk_count.
CREATE TABLE IF NOT EXISTS stats (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
-- One short line per video potato finished with, for the Statistics page. Written in the same
-- transaction as the totals above, and never trimmed by "Keep history for".
CREATE TABLE IF NOT EXISTS shrink_history (
    id INTEGER PRIMARY KEY,
    finished_at INTEGER NOT NULL,
    status TEXT NOT NULL,            -- done | skipped | failed | cancelled
    library TEXT NOT NULL,           -- the library folder under DATA_ROOT, such as "Movies" or "media/TV"
    name TEXT NOT NULL,              -- the video's file name
    src_size INTEGER NOT NULL DEFAULT 0,
    new_size INTEGER,
    codec TEXT,                      -- the original's video codec, as ffprobe names it (h264, hevc...)
    height INTEGER,
    preset TEXT,                     -- the preset's name
    target TEXT,                     -- the preset's codec: x265 | av1
    encoder TEXT,                    -- gpu | cpu
    seconds INTEGER,                 -- from start to finish
    vmaf REAL,                       -- the picture-quality score, when it was checked
    reason TEXT                      -- skipped or failed: why, in a few words
);
CREATE INDEX IF NOT EXISTS shrink_history_by_time ON shrink_history (finished_at);
"""
# Filled in once per database. For one made before the stats table existed, the start is the
# oldest time found in it, and the totals count the shrinks it still lists.
STATS_START = """
INSERT OR IGNORE INTO stats (key, value)
    SELECT 'created_at', CAST(MIN(t) AS INTEGER) FROM (
        SELECT CAST(strftime('%s', 'now') AS INTEGER) AS t
        UNION ALL SELECT MIN(ts) FROM log UNION ALL SELECT MIN(marked_at) FROM marks
        UNION ALL SELECT MIN(created_at) FROM jobs UNION ALL SELECT MIN(created_at) FROM shrinks);
INSERT OR IGNORE INTO stats (key, value)
    SELECT 'saved_bytes', COALESCE(SUM(MAX(src_size - new_size, 0)), 0) FROM shrinks
    WHERE status = 'done' AND new_size IS NOT NULL;
INSERT OR IGNORE INTO stats (key, value)
    SELECT 'shrunk_count', COUNT(*) FROM shrinks WHERE status = 'done';
"""
_started = False
LOG_KEEP_ROWS = 20000

ACTIVE = ("pending", "deleting")


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    global _started
    conn.executescript(SCHEMA)
    if not _started:
        conn.execute("INSERT OR IGNORE INTO tautulli_cache (id) VALUES (1)")
        conn.executescript(STATS_START)
        backfill_history(conn)
        _started = True
    return conn


def one_line(text: str) -> str:
    """Text for the log with line breaks and other control characters written out, so that an address
    or a file name can't pass for a line of its own."""
    return "".join(c if c.isprintable() or c == " " else repr(c)[1:-1] for c in text.replace("\u00a0", " "))


def add_sign_in(key: str) -> None:
    with connect() as conn:
        conn.execute("INSERT OR IGNORE INTO sign_ins (id, seen) VALUES (?, ?)", (key, int(time.time())))


def sign_in_valid(key: str, max_age: float) -> bool:
    """Whether a device is still signed in: it hasn't signed out, and was used in the last max_age seconds."""
    now = int(time.time())
    with connect() as conn:
        row = conn.execute("SELECT seen FROM sign_ins WHERE id = ?", (key,)).fetchone()
        if row is None or now - row["seen"] > max_age:
            return False
        if now - row["seen"] > 3600:
            conn.execute("UPDATE sign_ins SET seen = ? WHERE id = ?", (now, key))
            conn.execute("DELETE FROM sign_ins WHERE seen < ?", (now - int(max_age),))
    return True


def end_sign_in(key: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM sign_ins WHERE id = ?", (key,))


def count_shrink(conn: sqlite3.Connection, shrink_id: int) -> None:
    """Add a finished shrink's saving to the running totals, in the caller's transaction."""
    conn.execute("""UPDATE stats SET value = value + (SELECT MAX(src_size - COALESCE(new_size, src_size), 0)
                    FROM shrinks WHERE id = ?) WHERE key = 'saved_bytes'""", (shrink_id,))
    conn.execute("UPDATE stats SET value = value + 1 WHERE key = 'shrunk_count'")


FINISHED = ("done", "skipped", "failed", "cancelled")


def library_of(rel: str) -> str:
    """The library a video belongs to: the first folder under DATA_ROOT ("Movies"), or the first two
    when the first holds several libraries ("media/Movies"). The second folder counts as a title, not
    a library, when it has a year in its name, holds a Season folder, or is named like the video."""
    parts = rel.split("/")
    if len(parts) < 3:
        return parts[0] if len(parts) == 2 else ""
    second, stem = parts[1], posixpath.splitext(parts[-1])[0]
    title = (re.search(r"\b(19|20)\d{2}\b", second)
             or (len(parts) > 3 and re.match(r"(season|series|specials)\b", parts[2], re.IGNORECASE))
             or stem == second or stem.startswith(second + " "))
    return parts[0] if title else "/".join(parts[:2])


def short_reason(status: str, note: str | None) -> str | None:
    """Why a video was skipped or failed, in a few words that repeat from video to video: without
    sizes, numbers in brackets or paths."""
    if status not in ("skipped", "failed") or not note:
        return None
    text = note.removeprefix("Couldn’t shrink it: ")
    text = re.sub(r"\s*\([^)]*\)", "", text)            # "(1.2 Mb/s)", "(12 GB free...)"
    text = re.sub(r"(?<!\S)/\S+", "…", text)             # a path, as in "Map a work folder to /work"
    head, colon, _ = text.partition(": ")
    text = head if colon else text
    text = re.sub(r"\s*The original was (kept|left as it is)\.?$", "", text).strip()
    return (text.rstrip(".") or "Unknown")[:120]


def _preset(options: str | None) -> dict:
    try:
        preset = json.loads(options or "")["preset"]
        return preset if isinstance(preset, dict) else {}
    except (ValueError, KeyError, TypeError):
        return {}


def record_shrink(conn: sqlite3.Connection, shrink_id: int, facts: dict | None = None) -> None:
    """Keep a finished shrink in the history, in the caller's transaction. facts: what the worker
    learned on the way (codec, height, preset, encoder, vmaf)."""
    row = conn.execute("SELECT * FROM shrinks WHERE id = ?", (shrink_id,)).fetchone()
    if row is None or row["status"] not in FINISHED:
        return
    facts, preset = facts or {}, _preset(row["options"])
    finished = row["finished_at"] or int(time.time())
    conn.execute(
        """INSERT INTO shrink_history (finished_at, status, library, name, src_size, new_size, codec, height,
                                       preset, target, encoder, seconds, vmaf, reason)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (finished, row["status"], library_of(row["src"]), posixpath.basename(row["src"]), row["src_size"] or 0,
         row["new_size"], facts.get("codec"), facts.get("height"), facts.get("preset") or preset.get("name"),
         preset.get("codec"), facts.get("encoder"), finished - row["started_at"] if row["started_at"] else None,
         facts.get("vmaf"), short_reason(row["status"], row["note"])))


def backfill_history(conn: sqlite3.Connection) -> None:
    """Once per database: copy the results the potato list still has into the history, so a database
    made before the history existed shows them too. A waiting video that was cancelled doesn't count."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM stats WHERE key = 'history_backfilled'").fetchone() is None:
            rows = conn.execute(
                f"SELECT id, note FROM shrinks WHERE status IN ({','.join('?' * len(FINISHED))}) "
                "AND NOT (status = 'cancelled' AND started_at IS NULL) ORDER BY finished_at, id", FINISHED).fetchall()
            for row in rows:
                note = row["note"] or ""
                vmaf = re.search(r"\bVMAF (\d+(?:\.\d+)?)", note)
                facts = {"vmaf": float(vmaf[1]) if vmaf else None}
                if note.startswith(("Saved ", "Finished")):
                    facts["encoder"] = "gpu" if re.search(r", on [^,.]+", note) else "cpu" if note.startswith("Saved ") else None
                record_shrink(conn, row["id"], facts)
            conn.execute("INSERT INTO stats (key, value) VALUES ('history_backfilled', ?)", (int(time.time()),))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def history() -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute("SELECT * FROM shrink_history ORDER BY finished_at, id").fetchall()


def stats() -> dict[str, int]:
    with connect() as conn:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM stats")}


def mark(rel: str, is_dir: bool, size: int, mtime: int, delay: int,
         conn: sqlite3.Connection | None = None) -> None:
    """Mark an item for deletion in delay seconds (or re-mark one that was skipped or already handled).

    With conn, the mark joins that connection's transaction.
    """
    now = int(time.time())
    if conn is None:
        with connect() as own:
            return mark(rel, is_dir, size, mtime, delay, own)
    conn.execute(
        """INSERT INTO marks (rel, is_dir, size, mtime, marked_at, status, next_try)
           VALUES (?, ?, ?, ?, ?, 'pending', ?)
           ON CONFLICT(rel) DO UPDATE SET is_dir=excluded.is_dir, size=excluded.size,
             mtime=excluded.mtime, marked_at=excluded.marked_at, status='pending', attempts=0,
             next_try=excluded.next_try, last_error=NULL, finished_at=NULL""",
        (rel, int(is_dir), size, mtime, now, now + delay),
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


def reschedule(delay: int) -> int:
    """Give items waiting in the trash the delay now in force, counted from when they were marked.

    Leaves alone items already due (Delete now) and ones waiting to retry after an error.
    """
    now = int(time.time())
    with connect() as conn:
        cur = conn.execute(
            "UPDATE marks SET next_try = marked_at + ? WHERE status = 'pending' AND attempts = 0 "
            "AND next_try > ? AND next_try != marked_at + ?", (delay, now, delay))
        return cur.rowcount


def data_version() -> tuple:
    """Changes whenever potato deletes, restores, copies or moves something (for cached folder sizes)."""
    with connect() as conn:
        marks = conn.execute("SELECT COUNT(*), MAX(marked_at), MAX(finished_at) FROM marks").fetchone()
        jobs = conn.execute("SELECT MAX(finished_at) FROM jobs").fetchone()
        shrinks = conn.execute("SELECT MAX(finished_at) FROM shrinks WHERE status = 'done'").fetchone()
    return (*marks, *jobs, *shrinks)


def read_settings() -> dict[str, str]:
    with connect() as conn:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM settings")}


def write_settings(values: dict[str, str]) -> None:
    with connect() as conn:
        conn.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            list(values.items()))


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


def prune_log(days: float) -> None:
    """Keep the log to the last LOG_KEEP_ROWS lines and the given number of days."""
    with connect() as conn:
        conn.execute("DELETE FROM log WHERE ts < ?", (time.time() - days * 86400,))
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


SHRINK_ACTIVE = ("pending", "running", "cancelling")


def add_shrinks(paths: list[tuple[str, int]], options: str, *, capacity=None, attempts=None) -> int:
    """Queue each (relative path, size) for shrinking, unless it's already waiting or under way."""
    now = int(time.time())
    added = 0
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if capacity is not None:
            active = conn.execute("SELECT COUNT(*) FROM shrinks WHERE status IN (?, ?, ?)", SHRINK_ACTIVE).fetchone()[0]
            paths = paths[:max(0, capacity - active)]
        for rel, size in paths:
            busy = conn.execute(
                f"SELECT 1 FROM shrinks WHERE src = ? AND status IN ({','.join('?' * len(SHRINK_ACTIVE))})",
                (rel, *SHRINK_ACTIVE)).fetchone()
            if not busy:
                conn.execute("INSERT INTO shrinks (src, options, src_size, created_at) VALUES (?, ?, ?, ?)",
                             (rel, options, size, now))
                if attempts:
                    conn.execute("INSERT OR REPLACE INTO tautulli_attempts VALUES (?, ?, ?)",
                                 (rel, size, attempts[rel]))
                added += 1
    return added


def shrinks_view(finished: int = 100) -> list[sqlite3.Row]:
    """Shrinks waiting or under way, and the last finished ones (kept until they're cleared or older
    than "Keep history for"): the running one first, then the waiting ones in order, then the
    finished ones, newest first."""
    active = ','.join('?' * len(SHRINK_ACTIVE))
    with connect() as conn:
        return conn.execute(
            f"""SELECT * FROM shrinks WHERE status IN ({active}) OR id IN
                  (SELECT id FROM shrinks WHERE status NOT IN ({active}) ORDER BY finished_at DESC, id DESC LIMIT ?)
                ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'cancelling' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,
                         CASE WHEN status = 'pending' THEN id ELSE -COALESCE(finished_at, 0) END, id DESC""",
            (*SHRINK_ACTIVE, *SHRINK_ACTIVE, finished),
        ).fetchall()


def cancel_shrinks(shrink_id: int | None = None) -> int:
    """Cancel one shrink, or every one (None): waiting ones at once, the running one via the worker."""
    now = int(time.time())
    one, args = ("AND id = ?", (shrink_id,)) if shrink_id is not None else ("", ())
    with connect() as conn:
        n = conn.execute(f"UPDATE shrinks SET status = 'cancelled', finished_at = ?, note = 'Cancelled.' "
                         f"WHERE status = 'pending' {one}", (now, *args)).rowcount
        n += conn.execute(f"UPDATE shrinks SET status = 'cancelling' WHERE status = 'running' {one}", args).rowcount
    return n


def clear_shrinks() -> int:
    """Forget finished shrinks (the list in the potato dialog)."""
    with connect() as conn:
        return conn.execute(f"DELETE FROM shrinks WHERE status NOT IN ({','.join('?' * len(SHRINK_ACTIVE))})",
                            SHRINK_ACTIVE).rowcount


def rename_marks(old: str, new: str, conn: sqlite3.Connection) -> None:
    """After a folder is renamed into place, keep the marks of items inside it pointing at them."""
    conn.execute(
        "UPDATE marks SET rel = ? || substr(rel, ?) WHERE rel LIKE ? ESCAPE '\\' AND status IN ('pending', 'deleting')",
        (new, len(old) + 1, old.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"),
    )
