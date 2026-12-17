"""Background worker: the only code in potato that deletes, copies or moves files and folders.

It removes items the file manager marked for deletion once their delay has passed
(the Delete after option, default 8 hours), after checking each one is still the
item that was marked. It also carries out the copy and move jobs the file manager
queues (see "Copy and move" below).
"""
import errno
import os
import shutil
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import db
import settings

ROOT = Path(os.environ.get("DATA_ROOT", "/data")).resolve()
POLL_SECONDS = int(os.environ.get("POTATO_WORKER_POLL_SECONDS", "5"))
state = {"delay": None, "read_only": None}


def hours(seconds: int) -> str:
    return f"{seconds / 3600:g} h"


def check_options() -> bool:
    """Follow changes to the options. Returns whether the worker may change files (read-only mode off)."""
    delay = settings.delete_delay()
    moved = db.reschedule(delay)  # every time, so an item marked just as the delay changed follows it too
    if delay != state["delay"]:
        if state["delay"] is not None:
            log(f"delete delay is now {hours(delay)}")
        state["delay"] = delay
    if moved:
        log(f"rescheduled {moved} item{'' if moved == 1 else 's'} in the trash for the {hours(delay)} delay")
    read_only = bool(settings.get("read_only"))
    if read_only != state["read_only"]:
        if read_only:
            log("read-only mode is on: not deleting, copying or moving anything until it's turned off")
        elif state["read_only"] is not None:
            log("read-only mode is off: back to work")
        state["read_only"] = read_only
    return not read_only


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
    if check_options():
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM marks WHERE status = 'pending' AND next_try <= ? ORDER BY length(rel) DESC", (now,)
            ).fetchall()
        for row in rows:
            if settings.get("read_only"):
                break  # turned on part way through
            with db.connect() as conn:
                process(conn, row)
    keep = now - settings.get("history_days") * 86400
    with db.connect() as conn:
        conn.execute("DELETE FROM marks WHERE status IN ('done', 'skipped') AND finished_at < ?", (keep,))
        conn.execute("DELETE FROM jobs WHERE status IN ('done', 'failed', 'cancelled') AND finished_at < ?", (keep,))


# ---- Copy and move --------------------------------------------------------------
# The web app queues jobs in the database; this thread carries them out one at a time,
# beside the deleting above. Nothing is ever overwritten: a taken name gets a number.
# A move within one mount is a rename. Between mounts it is a copy, checked file by
# file, after which the original goes to the trash like any deleted item.

CHUNK = 8 * 1024 * 1024
PROGRESS_EVERY = 1.0


class Cancelled(Exception):
    pass


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def is_real_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def dest_folder(rel: str) -> Path:
    path = (ROOT / rel).resolve()
    if (path != ROOT and ROOT not in path.parents) or not path.is_dir():
        raise ValueError("the destination folder is no longer there")
    return path


def free_name(folder: Path, name: str, is_dir: bool) -> Path:
    """folder/name, or "name (1).ext", "name (2).ext"..., whichever is free."""
    stem, ext = (name, "") if is_dir else os.path.splitext(name)
    n = 0
    while True:
        candidate = folder / (name if n == 0 else f"{stem} ({n}){ext}")
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        n += 1


def plan(src: Path, src_rel: str, skip: set[str]) -> tuple[list[tuple[str, str]], int]:
    """What to copy, folders before their contents, leaving out items marked for deletion.

    Entries are (path inside src, "dir" | "file" | "link"); links are copied as links.
    """
    if src.is_symlink():
        return [("", "link")], 0
    if not src.is_dir():
        return [("", "file")], src.stat().st_size
    entries, total = [("", "dir")], 0
    for dirpath, dirnames, filenames in os.walk(src):  # doesn't follow links
        base = Path(dirpath)
        inner = base.relative_to(src)
        keep = []
        for name in sorted(dirnames):
            rel = (inner / name).as_posix()
            if f"{src_rel}/{rel}" in skip:
                continue
            if (base / name).is_symlink():
                entries.append((rel, "link"))
            else:
                entries.append((rel, "dir"))
                keep.append(name)
        dirnames[:] = keep
        for name in sorted(filenames):
            rel = (inner / name).as_posix()
            if f"{src_rel}/{rel}" in skip:
                continue
            if (base / name).is_symlink():
                entries.append((rel, "link"))
            else:
                entries.append((rel, "file"))
                total += (base / name).stat().st_size
    return entries, total


class Progress:
    """Saves how far a job got about once a second, and notices a request to cancel."""

    def __init__(self, job_id: int):
        self.job_id, self.done, self.last = job_id, 0, 0.0

    def add(self, n: int, force: bool = False) -> None:
        self.done += n
        if not force and time.monotonic() - self.last < PROGRESS_EVERY:
            return
        self.last = time.monotonic()
        with db.connect() as conn:
            conn.execute("UPDATE jobs SET done_bytes = ? WHERE id = ?", (self.done, self.job_id))
            status = conn.execute("SELECT status FROM jobs WHERE id = ?", (self.job_id,)).fetchone()[0]
        if status == "cancelling":
            raise Cancelled()


def copy_entries(src: Path, dest: Path, entries, progress: Progress, state: dict) -> None:
    for rel, kind in entries:
        s, d = src / rel, dest / rel
        if kind == "dir":
            d.mkdir()
        elif kind == "link":
            os.symlink(os.readlink(s), d)
        else:
            with open(s, "rb") as fin, open(d, "xb") as fout:  # "x": never overwrite
                state["created"] = True
                while chunk := fin.read(CHUNK):
                    fout.write(chunk)
                    progress.add(len(chunk))
            keep_times(s, d)
        # Once the top item exists, it's this job's to clean up if the job stops.
        state["created"] = True
    for rel, kind in reversed(entries):  # folder times last: filling a folder changes them
        if kind == "dir":
            keep_times(src / rel, dest / rel)


def keep_times(src: Path, dest: Path) -> None:
    try:
        shutil.copystat(src, dest)
    except OSError:
        pass  # some file systems refuse; the data is what matters


def verify(src: Path, dest: Path, entries) -> None:
    for rel, kind in entries:
        s, d = src / rel, dest / rel
        if kind == "file" and d.stat().st_size != s.stat().st_size:
            raise ValueError(f"the copy of “{rel or src.name}” isn't the same size as the original")
        if kind == "dir" and not is_real_dir(d):
            raise ValueError(f"the folder “{rel}” is missing from the copy")
        if kind == "link" and not d.is_symlink():
            raise ValueError(f"the link “{rel}” is missing from the copy")


def remove_partial(dest: Path) -> None:
    """Remove a copy this worker started but didn't finish."""
    try:
        if is_real_dir(dest):
            shutil.rmtree(dest)
        elif dest.exists() or dest.is_symlink():
            dest.unlink()
    except OSError as exc:
        log(f"could not remove the unfinished copy {dest}: {exc}")


def finish_job(conn, job_id: int, status: str, note: str) -> None:
    conn.execute("UPDATE jobs SET status = ?, note = ?, finished_at = ? WHERE id = ?",
                 (status, note, int(time.time()), job_id))


def run_job(job) -> None:
    job_id, kind, src_rel = job["id"], job["kind"], job["src"]
    verb = "copy" if kind == "copy" else "move"
    dest, state = None, {"created": False}
    try:
        src = target_for(src_rel)
        if not src.exists() and not src.is_symlink():
            raise ValueError("it's no longer there")
        folder = dest_folder(job["dest_dir"])
        src_is_dir = is_real_dir(src)
        if src_is_dir and (folder == src.resolve() or src.resolve() in folder.parents):
            raise ValueError("a folder can't go inside itself")
        if kind == "move":
            if src.parent == folder:
                raise ValueError("it's already in that folder")
            if not os.access(src.parent, os.W_OK):
                raise ValueError("its folder is read-only, so the original can't be removed")
        dest = free_name(folder, src.name, src_is_dir)
        dest_rel = dest.relative_to(ROOT).as_posix()
        with db.connect() as conn:
            conn.execute("UPDATE jobs SET dest = ? WHERE id = ?", (dest_rel, job_id))

        if kind == "move":
            try:
                if dest.exists() or dest.is_symlink():
                    raise FileExistsError(errno.EEXIST, "name taken")
                os.rename(src, dest)  # same mount: instant
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
            else:
                with db.connect() as conn:
                    db.rename_marks(src_rel, dest_rel, conn)
                    finish_job(conn, job_id, "done", "Moved.")
                log(f"moved {src_rel} → {dest_rel}")
                return

        entries, total = plan(src, src_rel, set(db.active_marks()))
        with db.connect() as conn:
            conn.execute("UPDATE jobs SET total_bytes = ? WHERE id = ?", (total, job_id))
        log(f"{'copying' if kind == 'copy' else 'moving'} {src_rel} → {dest_rel} ({human(total)})")
        progress = Progress(job_id)
        copy_entries(src, dest, entries, progress, state)
        progress.add(0, force=True)
        verify(src, dest, entries)
        if kind == "copy":
            with db.connect() as conn:
                finish_job(conn, job_id, "done", "Copied.")
            log(f"copied {src_rel} → {dest_rel} ({human(total)})")
        else:
            st = src.lstat()
            seconds = settings.delete_delay()
            delay = hours(seconds)
            with db.connect() as conn:  # one transaction: the copy is done and the original is in the trash
                db.mark(src_rel, src_is_dir, st.st_size, int(st.st_mtime), seconds, conn)
                finish_job(conn, job_id, "done", f"Moved. The original is in the trash for {delay}.")
            log(f"moved {src_rel} → {dest_rel} ({human(total)}); the original is in the trash for {delay}")
    except Cancelled:
        if dest is not None and state["created"]:
            remove_partial(dest)
        with db.connect() as conn:
            finish_job(conn, job_id, "cancelled", "Cancelled.")
        log(f"cancelled {verb} of {src_rel}")
    except (OSError, ValueError) as exc:
        if dest is not None and state["created"]:
            remove_partial(dest)
        reason = getattr(exc, "strerror", None) or str(exc)
        with db.connect() as conn:
            finish_job(conn, job_id, "failed", f"Couldn’t {verb}: {reason}.")
        log(f"could not {verb} {src_rel}: {reason}")


def recover_jobs() -> None:
    """Jobs cut short by a restart: finish the bookkeeping or clean up, and report them."""
    with db.connect() as conn:
        jobs = conn.execute("SELECT * FROM jobs WHERE status IN ('running', 'cancelling')").fetchall()
    for job in jobs:
        src = ROOT / job["src"]
        dest = ROOT / job["dest"] if job["dest"] else None
        src_there = src.exists() or src.is_symlink()
        if job["kind"] == "move" and dest is not None and not src_there and (dest.exists() or dest.is_symlink()):
            with db.connect() as conn:
                db.rename_marks(job["src"], job["dest"], conn)
                finish_job(conn, job["id"], "done", "Moved.")
            continue
        if dest is not None and src_there:
            remove_partial(dest)
        with db.connect() as conn:
            finish_job(conn, job["id"], "failed", "Interrupted by a restart. Try again.")
        log(f"{job['kind']} of {job['src']} was interrupted by a restart")


def claim_job():
    with db.connect() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE status = 'pending' ORDER BY id LIMIT 1").fetchone()
        if job and conn.execute("UPDATE jobs SET status = 'running' WHERE id = ? AND status = 'pending'",
                                (job["id"],)).rowcount:
            return job
    return None


def transfer_loop() -> None:
    while True:
        try:
            job = None if settings.get("read_only") else claim_job()
            if job is None:
                time.sleep(1)
                continue
            run_job(job)
        except Exception as exc:  # keep going with the next job
            log(f"error in copy or move: {exc!r}")
            time.sleep(5)


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with db.connect() as conn:
        # A delete cut short by a restart is picked up again.
        conn.execute("UPDATE marks SET status = 'pending' WHERE status = 'deleting'")
    log(f"started: data {ROOT}, database {db.DB_PATH}, delay {hours(settings.delete_delay())}, poll {POLL_SECONDS} s")
    for problem in settings.problems():
        log(f"could not use {problem}")
    recover_jobs()
    threading.Thread(target=transfer_loop, daemon=True).start()
    while True:
        try:
            run_once()
        except Exception as exc:  # keep running; the next poll tries again
            log(f"error: {exc!r}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
