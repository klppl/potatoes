"""Background cleanup worker: the only code in potato that deletes files or folders.

It removes items the file manager marked for deletion once their delay has passed
(POTATO_DELETE_DELAY_HOURS, default 24), after checking each one is still the
item that was marked.
"""
import os
import shutil
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

import db

ROOT = Path(os.environ.get("DATA_ROOT", "/data")).resolve()
POLL_SECONDS = int(os.environ.get("POTATO_WORKER_POLL_SECONDS", "30"))
KEEP_HISTORY_DAYS = 30


def log(message: str) -> None:
    print(f"[worker {datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def target_for(rel: str) -> Path:
    """The marked item itself (a link is not followed), refusing anything outside ROOT."""
    lexical = ROOT / rel
    parent = lexical.parent.resolve()
    if parent != ROOT and ROOT not in parent.parents:
        raise ValueError("outside the data folder")
    if lexical.name in ("", ".", ".."):
        raise ValueError("not a file or folder name")
    return parent / lexical.name


def still_same(path: Path, row) -> str | None:
    """None if the item on disk is the one that was marked, else why not."""
    if path.is_symlink():
        return None
    if path.is_dir() != bool(row["is_dir"]):
        return "it changed between file and folder"
    if not row["is_dir"]:
        st = path.stat()
        if st.st_size != row["size"] or int(st.st_mtime) != row["mtime"]:
            return "the file changed after it was marked"
    return None


def finish(conn, row_id: int, status: str, error: str | None = None) -> None:
    conn.execute("UPDATE marks SET status = ?, last_error = ?, finished_at = ? WHERE id = ?",
                 (status, error, int(time.time()), row_id))


def process(conn, row) -> None:
    rel = row["rel"]
    # Claim the row so a restore from the web app can't race with the delete.
    if conn.execute("UPDATE marks SET status = 'deleting' WHERE id = ? AND status = 'pending'",
                    (row["id"],)).rowcount == 0:
        return
    try:
        path = target_for(rel)
        if not path.exists() and not path.is_symlink():
            finish(conn, row["id"], "done", "already gone")
            log(f"already gone: {rel}")
            return
        reason = still_same(path, row)
        if reason:
            finish(conn, row["id"], "skipped", f"Not deleted: {reason}.")
            log(f"skipped {rel}: {reason}")
            return
        if path.is_symlink() or not path.is_dir():
            path.unlink()
        else:
            shutil.rmtree(path)
        finish(conn, row["id"], "done")
        log(f"deleted {'folder' if row['is_dir'] else 'file'}: {rel}")
    except (OSError, ValueError) as exc:
        attempts = row["attempts"] + 1
        wait = min(3600, 60 * 2 ** min(attempts, 6))
        conn.execute("UPDATE marks SET status = 'pending', attempts = ?, next_try = ?, last_error = ? WHERE id = ?",
                     (attempts, int(time.time()) + wait, getattr(exc, "strerror", None) or str(exc), row["id"]))
        log(f"could not delete {rel} (attempt {attempts}, retrying in {wait // 60} min): {exc}")


def run_once() -> None:
    now = int(time.time())
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM marks WHERE status = 'pending' AND next_try <= ? ORDER BY length(rel) DESC", (now,)
        ).fetchall()
    for row in rows:
        with db.connect() as conn:
            process(conn, row)
    with db.connect() as conn:
        conn.execute("DELETE FROM marks WHERE status IN ('done', 'skipped') AND finished_at < ?",
                     (now - KEEP_HISTORY_DAYS * 86400,))


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with db.connect() as conn:
        # A delete cut short by a restart is picked up again.
        conn.execute("UPDATE marks SET status = 'pending' WHERE status = 'deleting'")
    log(f"started: data {ROOT}, database {db.DB_PATH}, delay {db.DELETE_DELAY / 3600:g} h, poll {POLL_SECONDS} s")
    while True:
        try:
            run_once()
        except Exception as exc:  # keep running; the next poll tries again
            log(f"error: {exc!r}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
