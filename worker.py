"""Background worker: the only code in potato that deletes, copies, moves or replaces files and folders.

It removes items the file manager marked for deletion once their delay has passed
(the Delete after option, default 8 hours), after checking each one is still the
item that was marked. It also carries out the copy and move jobs the file manager
queues (see "Copy and move" below), and shrinks videos for potato (see "Potato" below).
"""
import errno
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

import db
import hardware
import media
import presets
import settings
import tautulli
import volumes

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
    print(f"[worker {datetime.now():%Y-%m-%d %H:%M:%S}] {db.one_line(message)}", flush=True)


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
    elif volumes.has_volume(path):
        return "it has a mounted volume inside"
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
        conn.execute("DELETE FROM shrinks WHERE status IN ('done', 'failed', 'skipped', 'cancelled') AND finished_at < ?", (keep,))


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
            if src_is_dir and volumes.has_volume(src):
                raise ValueError("it has a mounted volume inside")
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


# ---- Potato: shrinking videos ---------------------------------------------------
# One video at a time, on its own thread so copies and moves don't wait behind hours-long
# encodes. The video is copied into the work folder (on the cache drive) and encoded there at
# the lowest CPU priority, so the array disk can rest and other apps come first. The original
# stays in place and playable throughout. When the new file checks out, it's copied next to the
# original under a hidden temporary name; then the original is renamed "name.old" and goes to
# the trash (the usual delay applies), and the new file takes the original's name.

class ShrinkProgress:
    """Saves a shrink's stage and progress every few seconds, and notices a request to cancel."""

    def __init__(self, shrink_id: int):
        self.id, self.last = shrink_id, 0.0

    def update(self, stage: str, fraction: float, speed: str | None = None, force: bool = False) -> None:
        if not force and time.monotonic() - self.last < 2:
            return
        self.last = time.monotonic()
        with db.connect() as conn:
            conn.execute("UPDATE shrinks SET stage = ?, progress = ?, speed = ? WHERE id = ?",
                         (stage, round(min(max(fraction, 0.0), 1.0), 4), speed, self.id))
            status = conn.execute("SELECT status FROM shrinks WHERE id = ?", (self.id,)).fetchone()[0]
        if status == "cancelling":
            raise Cancelled()


def copy_file(src: Path, dest: Path, report) -> None:
    """Copy one file to a new name (never over an existing one), reporting the fraction done."""
    total, done = src.stat().st_size, 0
    with open(src, "rb") as fin, open(dest, "xb") as fout:
        while chunk := fin.read(CHUNK):
            fout.write(chunk)
            done += len(chunk)
            report(done / total if total else 1.0)
        fout.flush()
        os.fsync(fout.fileno())


def _ffmpeg_limit():
    cpus, nice = settings.shrink_cpus(), settings.shrink_nice()

    def limit():
        if cpus and hasattr(os, "sched_setaffinity"):
            os.sched_setaffinity(0, cpus)
        if nice:
            os.nice(nice)

    return limit


def _run_ffmpeg(cmd: list[str], seconds: float, progress: ShrinkProgress, stage: str,
                timeout: float | None = None) -> str:
    """Run an ffmpeg command reporting progress on stdout, returning stderr text. Cancelling stops it."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            preexec_fn=_ffmpeg_limit())
    errors: list[str] = []
    reader = threading.Thread(target=lambda: errors.extend(proc.stderr), daemon=True)
    reader.start()
    timed_out = threading.Event()
    timer = None
    if timeout is not None:
        def on_timeout():
            timed_out.set()
            _stop_procs([proc])

        timer = threading.Timer(max(timeout, 0.0), on_timeout)
        timer.daemon = True
        timer.start()
    position, speed = 0.0, None
    try:
        for line in proc.stdout:
            key, _, value = line.strip().partition("=")
            if key == "out_time_us" and value.isdigit():
                position = int(value) / 1e6
            elif key == "speed" and value not in ("N/A", ""):
                speed = value
            elif key == "progress":
                progress.update(stage, position / seconds if seconds else 0, speed)
        proc.wait()
    except BaseException:
        _stop_procs([proc])
        raise
    finally:
        if timer is not None:
            timer.cancel()
    reader.join(timeout=5)
    if timed_out.is_set():
        raise ValueError("picture quality check timed out")
    stderr_text = "".join(errors)
    if proc.returncode != 0:
        last = [e.strip() for e in errors if e.strip()]
        raise ValueError("ffmpeg stopped: " + (last[-1] if last else f"exit code {proc.returncode}"))
    return stderr_text


def encode(cmd: list[str], seconds: float, progress: ShrinkProgress) -> None:
    """Run ffmpeg on the CPUs and at the priority set in Options, following its progress.
    Cancelling stops it."""
    _run_ffmpeg(cmd, seconds, progress, "encoding")


def _stop_procs(procs: list[subprocess.Popen]) -> None:
    """Terminate and reap any child processes that are still running."""
    for p in procs:
        if p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass
    for p in procs:
        if p.poll() is None:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                    p.wait(timeout=5)
                except (OSError, subprocess.SubprocessError):
                    pass


def _run_vmaf_cli(ref: Path, dist: Path, ref_info: dict, dist_info: dict, jobdir: Path,
                  seconds: float, progress: ShrinkProgress, threads: int,
                  timeout: float | None = None) -> float:
    """Run Netflix's standalone vmaf CLI over two Y4M FIFOs, cleaning up FIFOs on every exit path."""
    ref_fifo = jobdir / "ref.y4m"
    dist_fifo = jobdir / "dist.y4m"
    log_path = jobdir / "vmaf.json"
    for p in (ref_fifo, dist_fifo, log_path):
        p.unlink(missing_ok=True)
    os.mkfifo(ref_fifo)
    os.mkfifo(dist_fifo)

    ref_cmd, dist_cmd, vmaf_cmd = media.vmaf_y4m_commands(
        ref, dist, ref_info, dist_info, ref_fifo, dist_fifo, log_path, threads=threads)
    limit = _ffmpeg_limit()
    deadline = time.monotonic() + (timeout if timeout is not None else max(600.0, seconds * 12.0))
    procs: list[subprocess.Popen] = []
    ref_errs: list[str] = []
    dist_errs: list[str] = []
    vmaf_errs: list[str] = []
    state = {"pos": 0.0, "speed": None}

    def read_progress(stream):
        for line in stream:
            key, _, value = line.strip().partition("=")
            if key == "out_time_us" and value.isdigit():
                state["pos"] = int(value) / 1e6
            elif key == "speed" and value not in ("N/A", ""):
                state["speed"] = value

    try:
        ref_proc = subprocess.Popen(ref_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    text=True, preexec_fn=limit)
        procs.append(ref_proc)
        dist_proc = subprocess.Popen(dist_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, preexec_fn=limit)
        procs.append(dist_proc)
        vmaf_proc = subprocess.Popen(vmaf_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                     text=True, preexec_fn=limit)
        procs.append(vmaf_proc)

        threads_io = [
            threading.Thread(target=read_progress, args=(dist_proc.stdout,), daemon=True),
            threading.Thread(target=lambda: ref_errs.extend(ref_proc.stderr), daemon=True),
            threading.Thread(target=lambda: dist_errs.extend(dist_proc.stderr), daemon=True),
            threading.Thread(target=lambda: vmaf_errs.extend(vmaf_proc.stderr), daemon=True),
        ]
        for t in threads_io:
            t.start()

        while True:
            progress.update("verifying", state["pos"] / seconds if seconds else 0, state["speed"])
            if time.monotonic() > deadline:
                raise ValueError("VMAF quality check timed out")
            if vmaf_proc.poll() is not None:
                break
            if (ref_proc.poll() not in (None, 0)) or (dist_proc.poll() not in (None, 0)):
                break
            time.sleep(0.25)

        vmaf_stopped = vmaf_proc.poll() is None
        if vmaf_proc.poll() == 0:
            for p in (ref_proc, dist_proc):
                if p.poll() is None:
                    try:
                        p.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
        _stop_procs(procs)
        for t in threads_io:
            t.join(timeout=2)

        if vmaf_proc.returncode != 0 and not (vmaf_stopped and vmaf_proc.returncode < 0):
            last = [e.strip() for e in vmaf_errs if e.strip()]
            raise ValueError("vmaf stopped: " + (last[-1] if last else f"exit code {vmaf_proc.returncode}"))
        if ref_proc.returncode != 0:
            last = [e.strip() for e in ref_errs if e.strip()]
            raise ValueError("ffmpeg (reference) stopped: " + (last[-1] if last else f"exit code {ref_proc.returncode}"))
        if dist_proc.returncode != 0:
            last = [e.strip() for e in dist_errs if e.strip()]
            raise ValueError("ffmpeg (encoded) stopped: " + (last[-1] if last else f"exit code {dist_proc.returncode}"))
        if vmaf_proc.returncode != 0:
            last = [e.strip() for e in vmaf_errs if e.strip()]
            raise ValueError("vmaf stopped: " + (last[-1] if last else f"exit code {vmaf_proc.returncode}"))
        if not log_path.is_file():
            raise ValueError("vmaf finished without writing a score")
        return media.parse_vmaf_score(log_path.read_text(encoding="utf-8"))
    finally:
        _stop_procs(procs)
        for p in (ref_fifo, dist_fifo, log_path):
            p.unlink(missing_ok=True)


def check_quality(ref: Path, dist: Path, ref_info: dict, dist_info: dict, jobdir: Path,
                  seconds: float, progress: ShrinkProgress) -> tuple[float | None, str, str | None]:
    """Measure VMAF of dist against ref. Returns (score, metric_label, skip_reason).

    Uses ffmpeg's libvmaf filter when available, otherwise Netflix's standalone vmaf CLI.
    If neither is installed, returns a skip reason so the original file is never replaced.
    """
    cpus = settings.shrink_cpus()
    threads = len(cpus) if cpus else len(settings.AVAILABLE_CPUS)
    vmaf_timeout = max(600.0, seconds * 12.0)
    if media.has_libvmaf():
        log_path = jobdir / "vmaf.json"
        progress.update("verifying", 0, force=True)
        try:
            cmd = media.vmaf_command(ref, dist, ref_info, dist_info, log_path, threads=threads)
            stderr_text = _run_ffmpeg(cmd, seconds, progress, "verifying", timeout=vmaf_timeout)
            raw = log_path.read_text(encoding="utf-8") if log_path.is_file() else stderr_text
            return media.parse_vmaf_score(raw), "VMAF", None
        finally:
            log_path.unlink(missing_ok=True)
    if media.has_vmaf_cli():
        progress.update("verifying", 0, force=True)
        score = _run_vmaf_cli(ref, dist, ref_info, dist_info, jobdir, seconds, progress, threads,
                              timeout=vmaf_timeout)
        return score, "VMAF", None
    return (None, "VMAF",
            "Quality check couldn't run: neither ffmpeg libvmaf nor the vmaf tool is installed. "
            "The original was kept.")


def rel_of(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def in_trash(rel: str) -> bool:
    marks = db.active_marks()
    while rel:
        if rel in marks:
            return True
        rel = os.path.dirname(rel)
    return False


def old_name(src: Path) -> Path:
    """name.old, or name.1.old, name.2.old... whichever is free."""
    n = 0
    while True:
        candidate = src.parent / (f"{src.name}.old" if n == 0 else f"{src.name}.{n}.old")
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        n += 1


def finish_shrink(conn, shrink_id: int, status: str, note: str, facts: dict | None = None, **fields) -> None:
    """Record how a shrink ended, add it to the running totals and keep it in the history, all in
    one transaction so the totals and the Statistics page can't disagree."""
    sets = "".join(f", {key} = ?" for key in fields)
    conn.execute(f"UPDATE shrinks SET status = ?, note = ?, finished_at = ?, stage = NULL, speed = NULL{sets} WHERE id = ?",
                 (status, note, int(time.time()), *fields.values(), shrink_id))
    if status == "done":
        db.count_shrink(conn, shrink_id)
    db.record_shrink(conn, shrink_id, facts)


def percent_saved(before: int, after: int) -> str:
    return f"{100 * (before - after) / before:.0f}%" if before else "0%"


def run_shrink(job) -> None:
    shrink_id, src_rel = job["id"], job["src"]
    progress = ShrinkProgress(shrink_id)
    jobdir = temp = old = src = None
    swapped = False
    facts: dict = {}   # for the history: codec, height, preset, encoder, vmaf
    try:
        opts, min_saving = presets.from_job(job["options"])
        facts["preset"] = opts["name"]
        src = target_for(src_rel)
        if src.is_symlink() or not src.is_file():
            raise ValueError("it's no longer there")
        if in_trash(src_rel):
            raise ValueError("it's in the trash")
        if not os.access(src.parent, os.W_OK):
            raise ValueError("its folder is read-only")
        problem = media.work_ready()
        if problem:
            raise ValueError(problem)
        before = src.stat()
        need = before.st_size * 2 + 2**30
        with RUNNING_LOCK:   # room the other videos being shrunk at the same time will still use
            others = sum(size for sid, size in RUNNING.items() if sid != shrink_id)
            free = shutil.disk_usage(media.WORK).free - others
            if free < need:
                raise ValueError(f"not enough room in the work folder ({human(max(free, 0))} free"
                                 + (" after the other videos being shrunk" if others else "")
                                 + f", it needs about {human(before.st_size * 2)})")
            RUNNING[shrink_id] = need
        with db.connect() as conn:
            conn.execute("UPDATE shrinks SET src_size = ?, started_at = ? WHERE id = ?",
                         (before.st_size, int(time.time()), shrink_id))
        cpus = settings.shrink_cpus()
        hw, hw_label = presets.resolve_encoder(opts, settings.get("shrink_hardware"), hardware.load())
        facts["encoder"] = "gpu" if hw else "cpu"
        log(f"shrinking {src_rel} ({human(before.st_size)}) with {opts['name']}: {presets.describe(opts)}; "
            f"at least {min_saving:g}% smaller; on {hw_label}; "
            f"CPUs {settings.cpu_text(cpus) if cpus else 'all'}, "
            f"priority {settings.PRIORITIES[settings.get('shrink_priority')][0].lower()}")

        jobdir = Path(tempfile.mkdtemp(prefix=f"potato-{shrink_id}-", dir=media.WORK))  # always a new folder
        (jobdir / ".potato-job").touch()
        work_src = jobdir / ("source" + src.suffix.lower())
        progress.update("copying", 0, force=True)
        copy_file(src, work_src, lambda f: progress.update("copying", f))
        info = media.probe_hdr(work_src, media.probe(work_src))
        video = media.main_video(info) or {}
        facts.update(codec=video.get("codec_name"), height=int(video.get("height") or 0) or None)
        reason = media.skip_reason(info, opts, hw=hw, min_bitrates=settings.shrink_min_bitrates())
        if reason:
            with db.connect() as conn:
                finish_shrink(conn, shrink_id, "skipped", reason, facts)
            log(f"skipped shrinking {src_rel}: {reason}")
            return

        out_name = media.output_name(src.name)
        work_out = jobdir / ("new" + os.path.splitext(out_name)[1])
        progress.update("encoding", 0, force=True)
        try:
            encode(media.command(info, work_src, work_out, opts, hw), media.duration(info), progress)
        except ValueError as exc:
            if not hw or opts.get("encoder") == "gpu":
                raise
            # The graphics chip couldn't do this one (an unusual format, say): do it on the CPU.
            log(f"{hw['name']} couldn't shrink {src_rel} ({exc}); doing it on the CPU instead")
            hw = None
            facts["encoder"] = "cpu"
            work_out.unlink(missing_ok=True)
            progress.update("encoding", 0, force=True)
            encode(media.command(info, work_src, work_out, opts), media.duration(info), progress)
        progress.update("checking", 0, force=True)
        out_info = media.probe(work_out)
        media.check_output(info, out_info)
        new_size = work_out.stat().st_size
        if new_size > before.st_size * (1 - min_saving / 100):
            note = (f"Not worth it: the new file would be {human(new_size)}, "
                    + (f"only {percent_saved(before.st_size, new_size)} smaller." if new_size < before.st_size else "no smaller.")
                    + " The original was kept.")
            with db.connect() as conn:
                finish_shrink(conn, shrink_id, "skipped", note, facts, new_size=new_size)
            log(f"skipped shrinking {src_rel}: {note}")
            return

        quality_note = ""
        if opts.get("check_quality"):
            min_vmaf = float(settings.get("shrink_min_vmaf"))
            score, metric, skip_msg = check_quality(work_src, work_out, info, out_info, jobdir,
                                                    media.duration(info), progress)
            facts["vmaf"] = score
            if skip_msg:
                with db.connect() as conn:
                    finish_shrink(conn, shrink_id, "skipped", skip_msg, facts, new_size=new_size)
                log(f"skipped shrinking {src_rel}: {skip_msg}")
                return
            if score is None or score < min_vmaf:
                note = (f"Quality too low: {metric} {score:.1f} (minimum is {min_vmaf:g}). "
                        "The original was kept.")
                with db.connect() as conn:
                    finish_shrink(conn, shrink_id, "skipped", note, facts, new_size=new_size)
                log(f"skipped shrinking {src_rel}: {note}")
                return
            quality_note = f", {metric} {score:.1f}"

        while settings.get("read_only"):  # don't swap files while read-only mode is on
            progress.update("waiting", 0, force=True)
            time.sleep(5)
        src = target_for(src_rel)
        now_st = src.stat() if src.is_file() and not src.is_symlink() else None
        if now_st is None or (now_st.st_size, now_st.st_mtime) != (before.st_size, before.st_mtime) or in_trash(src_rel):
            raise ValueError("it changed or moved while being shrunk, so it was left as it is")
        folder = src.parent
        final = folder / out_name
        if out_name != src.name and (final.exists() or final.is_symlink()):
            final = free_name(folder, out_name, False)
        old = old_name(src)
        temp = folder / f".potato-{shrink_id}-{out_name}.part"
        with db.connect() as conn:
            conn.execute("UPDATE shrinks SET temp = ?, old = ?, dest = ? WHERE id = ?",
                         (rel_of(temp), rel_of(old), rel_of(final), shrink_id))
        progress.update("replacing", 0, force=True)
        copy_file(work_out, temp, lambda f: progress.update("replacing", f))
        if temp.stat().st_size != new_size:
            raise ValueError("the new file didn't copy over completely")
        keep_times(src, temp)
        output_mtime = temp.stat().st_mtime_ns
        # The swap: two renames in the same folder, not cancellable.
        os.rename(src, old)
        swapped = True
        os.rename(temp, final)
        temp = None
        saved = percent_saved(before.st_size, new_size)
        note = (f"Saved {saved}: {human(before.st_size)} → {human(new_size)}"
                + (f", on {hw['name']}" if hw else "") + quality_note
                + f". The original is in the trash as “{old.name}”.")
        with db.connect() as conn:
            db.mark(rel_of(old), False, before.st_size, int(before.st_mtime), settings.delete_delay(), conn)
            # Keep auto mode from encoding the result again after the job history expires.
            conn.execute("INSERT OR REPLACE INTO tautulli_attempts VALUES (?, ?, ?)",
                         (rel_of(final), new_size, output_mtime))
            finish_shrink(conn, shrink_id, "done", note, facts, new_size=new_size)
        renamed = f" → {final.name}" if final.name != src.name else ""
        log(f"shrank {src_rel}{renamed}: {human(before.st_size)} → {human(new_size)} (saved {saved}{quality_note}); "
            f"the original is in the trash as {old.name}")
    except Cancelled:
        with db.connect() as conn:
            finish_shrink(conn, shrink_id, "cancelled", "Cancelled. The original was left as it is.", facts)
        log(f"cancelled shrinking {src_rel}")
    except (OSError, ValueError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        if swapped and temp is not None and old is not None and src is not None:
            try:  # the new file couldn't take the name: put the original back
                os.rename(old, src)
            except OSError as undo:
                log(f"could not put {old} back as {src}: {undo}")
        reason = getattr(exc, "strerror", None) or str(exc)
        with db.connect() as conn:
            finish_shrink(conn, shrink_id, "failed", f"Couldn’t shrink it: {reason}. The original was left as it is.",
                          facts)
        log(f"could not shrink {src_rel}: {reason}")
    finally:
        if temp is not None and (temp.exists() or temp.is_symlink()):
            remove_partial(temp)
        if jobdir is not None:
            shutil.rmtree(jobdir, ignore_errors=True)
        with RUNNING_LOCK:
            RUNNING.pop(shrink_id, None)


def is_jobdir(path: Path) -> bool:
    """Whether a folder in the work folder is one run_shrink() made: by its name and what's in it."""
    if re.fullmatch(r"potato-\d+(-\w+)?", path.name) is None or not is_real_dir(path):
        return False
    entries = list(path.iterdir())
    if any(is_real_dir(p) for p in entries):
        return False
    names = {p.name for p in entries}
    if ".potato-job" in names:
        allowed_vmaf = {"vmaf.json", "ref.y4m", "dist.y4m", ".potato-job"}
        return all(p.stem in ("source", "new") or p.name in allowed_vmaf for p in entries)
    return all(p.stem in ("source", "new") for p in entries)


def recover_shrinks() -> None:
    """Shrinks cut short by a restart: finish a swap that was under way, or start over."""
    if media.work_ready() is None:
        for leftover in media.WORK.glob("potato-*"):
            if is_jobdir(leftover):  # nothing else in the work folder is potato's
                shutil.rmtree(leftover, ignore_errors=True)
    with db.connect() as conn:
        jobs = conn.execute("SELECT * FROM shrinks WHERE status IN ('running', 'cancelling')").fetchall()
    for job in jobs:
        src = ROOT / job["src"]
        temp = ROOT / job["temp"] if job["temp"] else None
        old = ROOT / job["old"] if job["old"] else None
        final = ROOT / job["dest"] if job["dest"] else None
        # job["old"] is a name that was free when chosen, so if it exists the original was renamed to it.
        if old is not None and old.is_file() and final is not None:
            if temp is not None and temp.is_file() and not final.exists():
                os.rename(temp, final)  # crashed between the two renames
            if final.is_file() and not (temp is not None and temp.exists()):
                st = old.stat()
                output = final.stat()
                with db.connect() as conn:
                    db.mark(job["old"], False, st.st_size, int(st.st_mtime), settings.delete_delay(), conn)
                    conn.execute("INSERT OR REPLACE INTO tautulli_attempts VALUES (?, ?, ?)",
                                 (job["dest"], output.st_size, output.st_mtime_ns))
                    finish_shrink(conn, job["id"], "done", f"Finished after a restart. The original is in the trash as “{old.name}”.",
                                  new_size=output.st_size)
                log(f"finished shrinking {job['src']} after a restart")
                continue
        if temp is not None and temp.exists() and src.exists():
            remove_partial(temp)
        with db.connect() as conn:
            if job["status"] == "cancelling":
                finish_shrink(conn, job["id"], "cancelled", "Cancelled. The original was left as it is.")
            else:
                conn.execute("UPDATE shrinks SET status = 'pending', stage = NULL, progress = 0, speed = NULL, "
                             "temp = NULL, old = NULL, dest = NULL, note = 'Interrupted by a restart; starting over.' WHERE id = ?",
                             (job["id"],))
        log(f"shrinking {job['src']} was interrupted by a restart" + ("" if job["status"] == "cancelling" else "; it will start over"))


def claim_shrink():
    with db.connect() as conn:
        job = conn.execute("SELECT * FROM shrinks WHERE status = 'pending' ORDER BY id LIMIT 1").fetchone()
        if job and conn.execute("UPDATE shrinks SET status = 'running', note = NULL WHERE id = ? AND status = 'pending'",
                                (job["id"],)).rowcount:
            return job
    return None


# Videos being shrunk now: shrink id → bytes they may still need in the work folder.
RUNNING: dict[int, int] = {}
RUNNING_LOCK = threading.Lock()
STARTED: set[int] = set()   # every video with a thread, including ones that haven't reserved room yet


def shrink_one(job) -> None:
    try:
        run_shrink(job)
    except Exception as exc:  # keep going with the next video
        log(f"error in potato: {exc!r}")
    finally:
        with RUNNING_LOCK:
            RUNNING.pop(job["id"], None)
        STARTED.discard(job["id"])



def shrink_loop() -> None:
    """Start videos one after another, up to "Videos at a time" at once."""
    found = hardware.detect_and_save()
    log("graphics chip: " + hardware.describe(found))
    while True:
        try:
            if settings.get("read_only") or len(STARTED) >= int(settings.get("shrink_jobs")):
                time.sleep(2)
                continue
            job = claim_shrink()
            if job is None:
                time.sleep(2)
                continue
            STARTED.add(job["id"])
            threading.Thread(target=shrink_one, args=(job,), daemon=True).start()
            time.sleep(1)
        except Exception as exc:
            log(f"error in potato: {exc!r}")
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
    recover_shrinks()
    threading.Thread(target=transfer_loop, daemon=True).start()
    threading.Thread(target=shrink_loop, daemon=True).start()
    refresh = None
    next_auto = 0
    while True:
        try:
            if refresh is None or not refresh.is_alive():
                scheduled = time.monotonic() >= next_auto
                if scheduled:
                    next_auto = time.monotonic() + 3600
                with db.connect() as conn:
                    requested = conn.execute("SELECT requested FROM tautulli_cache").fetchone()[0]
                if requested or (scheduled and settings.tautulli_config()[0]["tautulli_auto"] == "1"):
                    refresh = threading.Thread(target=tautulli.tick, args=(ROOT, scheduled), daemon=True)
                    refresh.start()
            run_once()
        except Exception as exc:  # keep running; the next poll tries again
            log(f"error: {exc!r}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
