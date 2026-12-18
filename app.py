import hmac
import os
import posixpath
import secrets
import shutil
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, flash, jsonify, redirect, render_template, request, send_file, session, url_for

import db
import settings

app = Flask(__name__)


def load_secret_key() -> str:
    """The key that signs sign-in cookies, kept in /config so sign-ins survive a recreate.

    SECRET_KEY overrides it. Without a writable /config the key is random per start.
    """
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    path = db.DB_PATH.parent / "secret_key"
    for _ in range(2):
        try:
            key = path.read_text().strip()
            if key:
                return key
        except FileNotFoundError:
            pass
        except OSError:
            break
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)  # never replaces a key
            with os.fdopen(fd, "x") as f:
                f.write(secrets.token_hex(32))
        except FileExistsError:
            continue  # made at the same moment elsewhere: read that one
        except OSError:
            break
    print("[app] /config is not writable: sign-ins end when the container restarts", flush=True)
    return secrets.token_hex(32)


app.secret_key = load_secret_key()
# POTATO_DEV=1: the test copy (see dev/). No password, and its own cookie, because cookies are
# shared by every port on a host and the dev copy must not sign you out of the real one.
DEV = os.environ.get("POTATO_DEV") == "1"
app.config.update(
    SESSION_COOKIE_NAME="potato_dev_session" if DEV else "potato_session",  # other apps on the same host must not share the cookie
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)
PASSWORD = os.environ.get("POTATO_PASSWORD", "")
MAX_FAILURES, LOCKOUT_SECONDS = 10, 15 * 60
failures: dict[str, list[float]] = {}
failures_lock = threading.Lock()  # gunicorn serves requests on several threads
ROOT = Path(os.environ.get("DATA_ROOT", "/data")).resolve()
ROOT.mkdir(parents=True, exist_ok=True)

KINDS = {
    "video": {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".webm", ".mpg", ".mpeg", ".ts", ".m2ts", ".flv", ".ogv"},
    "audio": {".mp3", ".flac", ".aac", ".m4a", ".wav", ".ogg", ".opus", ".wma", ".alac"},
    "image": {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".bmp", ".svg", ".tif", ".tiff"},
    "text": {".srt", ".sub", ".ass", ".ssa", ".vtt", ".idx", ".txt", ".nfo", ".md", ".log", ".json", ".xml", ".csv", ".pdf"},
    "archive": {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz", ".iso"},
}


def kind_of(path: Path) -> str:
    suffix = path.suffix.lower()
    for kind, suffixes in KINDS.items():
        if suffix in suffixes:
            return kind
    return "file"


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def safe_path(rel: str = "") -> Path:
    rel = (rel or "").replace("\\", "/")
    candidate = (ROOT / rel).resolve()
    if candidate != ROOT and ROOT not in candidate.parents:
        raise ValueError("Invalid path")
    return candidate


def relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def folder_arg(path: Path) -> str:
    """The ?path= value for a folder: empty for the root."""
    rel = relative(path)
    return "" if rel == "." else rel


def item_at(rel_in: str) -> tuple[Path, Path]:
    """The folder an item is in (resolved, inside ROOT) and the item itself, not following a link."""
    parent = safe_path(posixpath.dirname(rel_in))
    name = posixpath.basename(rel_in)
    path = parent / name
    if not name or name in (".", "..") or not (path.exists() or path.is_symlink()):
        raise ValueError("it's no longer there")
    return parent, path


def mark_for(rel: str, marks):
    """The mark that makes rel deleted: its own, or one on a folder above it."""
    while rel:
        if rel in marks:
            return marks[rel]
        rel = posixpath.dirname(rel)
    return None


def delay_text() -> str:
    seconds = settings.delete_delay()
    if seconds < 60:
        return "a few seconds"
    if seconds < 3600:
        minutes = round(seconds / 60)
        return f"{minutes} minute{'' if minutes == 1 else 's'}"
    hours = seconds / 3600
    return f"{hours:g} hour{'' if hours == 1 else 's'}"


def read_only() -> bool:
    return bool(settings.get("read_only"))


READ_ONLY_MESSAGE = "Read-only mode is on. Turn it off in Options to change files."


def save_new(upload, directory: Path, name: str) -> Path:
    """Save an upload without ever replacing an existing file: "a.txt" becomes "a (1).txt"."""
    stem, suffix = posixpath.splitext(name)
    for n in range(1000):
        candidate = directory / (name if n == 0 else f"{stem} ({n}){suffix}")
        try:
            with open(candidate, "xb") as out:  # "x": fails if the name is taken
                shutil.copyfileobj(upload.stream, out, 1024 * 1024)
            return candidate
        except FileExistsError:
            continue
    raise OSError("No free file name")


def can_write(directory: Path) -> bool:
    """Whether uploads and new folders belong here: writable, and on a mounted volume.

    Folders outside any mount live inside the container and vanish on recreate, such as
    /data itself when only subfolders of it are mounted.
    """
    if read_only() or not os.access(directory, os.W_OK):
        return False
    path = directory
    while True:
        if os.path.ismount(path):
            return True
        if path == ROOT:
            return False
        path = path.parent


def note(message: str) -> None:
    """A line for the container log and the Log page (run.py keeps a copy)."""
    print(message, flush=True)


def wants_json() -> bool:
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


@app.context_processor
def asset_version():
    try:
        return {"asset_v": int((Path(app.static_folder) / "app.css").stat().st_mtime)}
    except OSError:
        return {"asset_v": 0}


# Not logged: assets, and what the Log page and trash list fetch while they're open.
QUIET_GETS = ("/log/data", "/trash", "/jobs", "/folders", "/sizes")


@app.after_request
def log_request(response):
    if not (request.method == "GET" and (request.path.startswith("/static/") or request.path in QUIET_GETS)):
        target = request.full_path.rstrip("?")
        note(f"{request.method} {target} → {response.status_code} ({request.remote_addr})")
    return response


@app.context_processor
def inject_dev():
    return {"dev": DEV}


@app.before_request
def session_length():
    app.permanent_session_lifetime = timedelta(days=settings.get("session_days"))


@app.before_request
def require_login():
    if DEV or request.endpoint in ("login", "static") or session.get("auth"):
        return None
    if wants_json() or request.method != "GET":
        return jsonify(ok=False, error="Sign in required"), 401
    return redirect(url_for("login", next=request.full_path))


def recent_failures(ip: str) -> list[float]:
    now = time.monotonic()
    times = [t for t in failures.get(ip, []) if now - t < LOCKOUT_SECONDS]
    failures[ip] = times
    return times


def safe_next(target: str) -> str:
    # Only same-site paths, never "//host" or a full URL.
    if target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return url_for("index")


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = safe_next(request.values.get("next", ""))
    if DEV or session.get("auth"):
        return redirect(next_url)
    error = None
    status = 200
    if request.method == "POST" and PASSWORD:
        ip = request.remote_addr or "?"
        with failures_lock:
            locked = len(recent_failures(ip)) >= MAX_FAILURES
            correct = not locked and hmac.compare_digest(
                request.form.get("password", "").encode(), PASSWORD.encode()
            )
            if correct:
                failures.pop(ip, None)
            elif not locked:
                failures.setdefault(ip, []).append(time.monotonic())
        if locked:
            note(f"sign-in refused, locked out: {ip}")
            error, status = "Too many wrong passwords. Try again in 15 minutes.", 429
        elif correct:
            note(f"signed in: {ip}")
            session.clear()
            session.permanent = True
            session["auth"] = True
            return redirect(next_url)
        else:
            note(f"wrong password: {ip}")
            time.sleep(1)
            error, status = "Wrong password.", 401
    return render_template("login.html", configured=bool(PASSWORD), error=error, next=next_url), status


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def index():
    try:
        directory = safe_path(request.args.get("path", ""))
        if not directory.is_dir():
            raise ValueError("Not a directory")

        rel_path = folder_arg(directory)
        parts = Path(rel_path).parts if rel_path else ()
        breadcrumbs = [{"name": name, "path": "/".join(parts[:i + 1])} for i, name in enumerate(parts)]

        marks = db.active_marks()
        folder_mark = mark_for(rel_path, marks)
        sizes = folder_sizes(directory)  # None: being counted in the background
        items = []
        for path in directory.iterdir():
            try:
                st = path.stat()
                is_dir = path.is_dir()
            except OSError:
                continue
            modified = datetime.fromtimestamp(st.st_mtime)
            rel = relative(path)
            mark = mark_for(rel, marks)
            items.append({
                "name": path.name,
                "rel": rel,
                "hidden": path.name.startswith("."),
                "deleted": mark is not None,
                "own_mark": rel in marks,
                "purge_at": mark["next_try"] if mark else 0,
                "mark_error": (mark["last_error"] or "") if mark else "",
                "is_dir": is_dir,
                "kind": "folder" if is_dir else kind_of(path),
                "size": (sizes or {}).get(rel, 0) if is_dir else st.st_size,
                "size_h": (human_size(sizes[rel]) if sizes and rel in sizes else "") if is_dir else human_size(st.st_size),
                "mtime": int(st.st_mtime),
                "mtime_iso": modified.isoformat(timespec="minutes"),
                "mtime_text": modified.strftime("%b %d, %Y %H:%M"),
            })
        items.sort(key=lambda i: (not i["is_dir"], i["name"].lower()))
        return render_template("index.html", root=str(ROOT), rel_path=rel_path, breadcrumbs=breadcrumbs,
                               items=items, folder_mark=folder_mark, delay_text=delay_text(),
                               writable=can_write(directory), trash_count=len(marks),
                               read_only=read_only(), options=settings.current(), sizes_ready=sizes is not None,
                               jobs_active=any(j["status"] in db.JOB_ACTIVE for j in db.jobs_view(0)))
    except (ValueError, OSError):
        flash("That folder doesn't exist.", "error")
        return redirect(url_for("index"))


@app.route("/download")
def download():
    try:
        path = safe_path(request.args.get("path", ""))
        if not path.is_file():
            raise ValueError("Not a file")
        return send_file(path, as_attachment=request.args.get("inline") != "1")
    except (ValueError, OSError):
        flash("File not found.", "error")
        return redirect(url_for("index"))


@app.route("/upload", methods=["POST"])
def upload():
    folder = request.form.get("path", "")
    saved = 0
    try:
        directory = safe_path(folder)
        if not directory.is_dir() or not can_write(directory):
            raise ValueError("Not a writable folder")
        for upload in request.files.getlist("files"):
            name = Path(upload.filename or "").name
            if name and name not in (".", ".."):
                save_new(upload, directory, name)
                saved += 1
        if not saved:
            raise ValueError("No files")
        note(f"uploaded {saved} file{'' if saved == 1 else 's'} to {folder_arg(directory) or 'Home'}")
        flash(f"Uploaded {saved} file{'' if saved == 1 else 's'}.", "success")
        ok = True
    except (ValueError, OSError):
        flash("Upload failed.", "error")
        ok = False
    if wants_json():
        return jsonify(ok=ok, saved=saved), (200 if ok else 400)
    return redirect(url_for("index", path=folder))


@app.route("/mkdir", methods=["POST"])
def mkdir():
    folder = request.form.get("path", "")
    try:
        parent = safe_path(folder)
        if not can_write(parent):
            raise ValueError("Not a writable folder")
        name = Path(request.form.get("name", "").strip()).name
        if not name or name in (".", ".."):
            raise ValueError("Invalid name")
        (parent / name).mkdir()
        note(f"created folder: {relative(parent / name)}")
        flash(f"Created folder “{name}”.", "success")
    except FileExistsError:
        flash("A file or folder with that name already exists.", "error")
    except (ValueError, OSError):
        flash("Could not create folder.", "error")
    return redirect(url_for("index", path=folder))


@app.route("/delete", methods=["POST"])
def delete():
    """Mark one or more items (path, repeated) for deletion. Only worker.py removes them, after the delay."""
    paths = request.form.getlist("path")
    back, marked, failed = "", [], 0
    if read_only():
        flash(READ_ONLY_MESSAGE, "error")
        return redirect(url_for("index", path=posixpath.dirname(paths[0]) if paths else ""))
    delay = settings.delete_delay()
    for rel_in in paths:
        try:
            parent, path = item_at(rel_in)
            back = folder_arg(parent)
            st = path.stat() if path.exists() else path.lstat()
            db.mark(relative(path), path.is_dir() and not path.is_symlink(), st.st_size, int(st.st_mtime), delay)
            note(f"marked for deletion in {delay_text()}: {relative(path)}")
            marked.append(path.name)
        except (ValueError, OSError):
            failed += 1
    if marked:
        what = f"“{marked[0]}”" if len(marked) == 1 else f"{len(marked)} items"
        flash(f"{what} will be deleted in {delay_text()}. Until then you can restore "
              f"{'it' if len(marked) == 1 else 'them'} from the trash.", "success")
    if failed or not paths:
        flash("Could not delete that item." if len(paths) <= 1 else f"Could not delete {failed} of the items.", "error")
    return redirect(url_for("index", path=back))


@app.route("/restore", methods=["POST"])
def restore():
    rel = request.form.get("path", "")
    back = posixpath.dirname(rel)
    marks = db.active_marks()
    parent = posixpath.dirname(rel)
    while parent and parent not in marks:
        parent = posixpath.dirname(parent)
    if db.unmark(rel):
        note(f"restored: {rel}")
        ok, message = True, f"Restored “{posixpath.basename(rel)}”."
    elif parent:
        ok, message = False, f"It's inside “{parent}”, which is marked for deletion. Restore that folder instead."
    else:
        ok, message = False, "Could not restore that item. The cleanup worker may already be removing it."
    if wants_json():
        return jsonify(ok=ok, message=message), (200 if ok else 409)
    flash(message, "success" if ok else "error")
    return redirect(url_for("index", path=back))


@app.route("/trash")
def trash():
    """What's waiting for the cleanup worker, for the trash list."""
    items = []
    for row in db.queue():
        rel = row["rel"]
        items.append({
            "rel": rel,
            "name": posixpath.basename(rel),
            "folder": posixpath.dirname(rel),
            "is_dir": bool(row["is_dir"]),
            "size_h": "" if row["is_dir"] else human_size(row["size"]),
            "status": row["status"],
            "next_try": row["next_try"],
            "attempts": row["attempts"],
            "error": row["last_error"] or "",
        })
    return jsonify(ok=True, now=int(time.time()), items=items)


@app.route("/trash/now", methods=["POST"])
def delete_now():
    """Make one marked item (path) or all of them (all=1) due now. worker.py deletes them."""
    if read_only():
        return jsonify(ok=False, error=READ_ONLY_MESSAGE), 409
    if request.form.get("all") == "1":
        count = db.expedite()
        note(f"delete now: everything ({count} item{'' if count == 1 else 's'})")
    else:
        rel = request.form.get("path", "")
        count = db.expedite(rel)
        note(f"delete now: {rel}" if count else f"delete now: nothing to do for {rel}")
    return jsonify(ok=count > 0, count=count), (200 if count else 409)


@app.route("/folders")
def folders():
    """A folder and its subfolders, for choosing where to copy or move to."""
    try:
        directory = safe_path(request.args.get("path", ""))
        if not directory.is_dir():
            raise ValueError("Not a folder")
    except (ValueError, OSError):
        directory = ROOT
    marks = db.active_marks()
    rel = folder_arg(directory)
    if mark_for(rel, marks):
        directory, rel = ROOT, ""
    subfolders = []
    try:
        for path in directory.iterdir():
            try:
                if not path.is_dir():
                    continue
            except OSError:
                continue
            sub = relative(path)
            if not mark_for(sub, marks):
                subfolders.append({"name": path.name, "path": sub, "hidden": path.name.startswith(".")})
    except OSError:
        pass
    subfolders.sort(key=lambda f: f["name"].lower())
    parts = Path(rel).parts if rel else ()
    crumbs = [{"name": "Home", "path": ""}] + [{"name": p, "path": "/".join(parts[:i + 1])} for i, p in enumerate(parts)]
    return jsonify(ok=True, path=rel, crumbs=crumbs, folders=subfolders, writable=can_write(directory))


# Folder sizes. Opening a folder queues a count of its subfolders on a background thread; the page
# asks /sizes until it's ready, then offers sorting by Largest. One count at a time, newest folder
# first. Every folder a count walks through is remembered, so going deeper is instant. A size is
# kept for SIZE_TTL seconds, or until a delete, restore, copy or move changes db.data_version.
SIZE_TTL = 600
size_cache: dict[str, tuple[float, tuple, int]] = {}  # folder rel -> (counted at, data version, bytes)
size_queue: list[str] = []                             # folders to count, newest last
size_cond = threading.Condition()
size_thread: threading.Thread | None = None


def subfolders(directory: Path) -> list[Path]:
    """Real folders inside directory (links to folders are left out: their size isn't theirs)."""
    found = []
    try:
        for path in directory.iterdir():
            try:
                if not path.is_symlink() and path.is_dir():
                    found.append(path)
            except OSError:
                continue
    except OSError:
        pass
    return found


def cached_size(rel: str, version: tuple, now: float) -> int | None:
    entry = size_cache.get(rel)
    return entry[2] if entry and entry[1] == version and now - entry[0] < SIZE_TTL else None


def count_tree(path: Path, marks: dict, version: tuple, now: float) -> int:
    """Bytes in a folder and everything below it, leaving out items marked for deletion.
    Links are not followed. Remembers the size of every folder on the way."""
    rel = relative(path)
    known = cached_size(rel, version, now)
    if known is not None:
        return known
    total = 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    child = Path(entry.path)
                    if marks and relative(child) in marks:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        total += count_tree(child, marks, version, now)
                    else:
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        pass
    size_cache[rel] = (now, version, total)
    return total


def size_counter() -> None:
    while True:
        with size_cond:
            while not size_queue:
                size_cond.wait()
            rel = size_queue.pop()  # the folder opened most recently
        try:
            directory = safe_path(rel)
            version, marks, now = db.data_version(), db.active_marks(), time.time()
            if len(size_cache) > 50000:
                size_cache.clear()
            for path in subfolders(directory):
                count_tree(path, marks, version, now)
        except Exception as exc:  # keep counting other folders
            note(f"could not count folder sizes in {rel or 'Home'}: {exc!r}")


def folder_sizes(directory: Path) -> dict[str, int] | None:
    """Sizes of the folders in directory if they're all counted; otherwise queue a count and return None."""
    global size_thread
    version, now = db.data_version(), time.time()
    sizes = {}
    for path in subfolders(directory):
        rel = relative(path)
        known = cached_size(rel, version, now)
        if known is None:
            break
        sizes[rel] = known
    else:
        return sizes
    with size_cond:
        rel = folder_arg(directory)
        if rel in size_queue:
            size_queue.remove(rel)
        size_queue.append(rel)
        if size_thread is None:
            size_thread = threading.Thread(target=size_counter, daemon=True)
            size_thread.start()
        size_cond.notify()
    return None


@app.route("/sizes")
def sizes():
    """Sizes of the folders in a folder, keyed by relative path, once they're counted."""
    try:
        directory = safe_path(request.args.get("path", ""))
        if not directory.is_dir():
            raise ValueError("Not a folder")
    except (ValueError, OSError):
        return jsonify(ok=False, error="That folder doesn't exist."), 400
    result = folder_sizes(directory)
    return jsonify(ok=True, ready=result is not None, sizes=result or {})


@app.route("/transfer", methods=["POST"])
def transfer():
    """Queue copies or moves (kind) of the items (path, repeated) into dest. worker.py does them."""
    kind = request.form.get("kind")
    if kind not in ("copy", "move"):
        return jsonify(ok=False, error="Unknown action."), 400
    try:
        dest = safe_path(request.form.get("dest", ""))
        if not dest.is_dir():
            raise ValueError("Not a folder")
    except (ValueError, OSError):
        return jsonify(ok=False, error="That folder doesn't exist."), 400
    dest_rel = folder_arg(dest)
    marks = db.active_marks()
    if mark_for(dest_rel, marks):
        return jsonify(ok=False, error="That folder is marked for deletion."), 400
    if read_only():
        return jsonify(ok=False, error=READ_ONLY_MESSAGE), 409
    if not can_write(dest):
        return jsonify(ok=False, error="Files can't be added to that folder."), 400
    items, problems = [], []
    for rel_in in request.form.getlist("path"):
        try:
            parent, path = item_at(rel_in)
            rel = relative(path)
            if mark_for(rel, marks):
                raise ValueError("it's marked for deletion")
            is_dir = path.is_dir() and not path.is_symlink()
            if is_dir and (dest == path.resolve() or path.resolve() in dest.parents):
                raise ValueError("a folder can't go inside itself")
            if kind == "move":
                if parent == dest:
                    raise ValueError("it's already in that folder")
                if not can_write(parent):
                    raise ValueError("its folder is read-only, so it can't be moved")
            items.append((rel, is_dir))
        except (ValueError, OSError) as exc:
            problems.append(f"“{posixpath.basename(rel_in)}”: {exc}")
    if items:
        db.add_jobs(kind, items, dest_rel)
        note(f"queued {kind} to {dest_rel or 'Home'}: {', '.join(rel for rel, _ in items)}")
    return jsonify(ok=bool(items), count=len(items), problems=problems,
                   error=None if items else "Nothing could be " + ("copied." if kind == "copy" else "moved.")), \
        (200 if items else 400)


@app.route("/jobs")
def jobs():
    """Copy and move jobs that are waiting, under way, or finished in the last few minutes."""
    items = [{
        "id": j["id"], "kind": j["kind"], "name": posixpath.basename(j["src"]), "src": j["src"],
        "dest_dir": j["dest_dir"], "dest": j["dest"], "is_dir": bool(j["is_dir"]), "status": j["status"],
        "total": j["total_bytes"], "done": j["done_bytes"], "note": j["note"] or "",
    } for j in db.jobs_view()]
    return jsonify(ok=True, jobs=items)


@app.route("/jobs/cancel", methods=["POST"])
def cancel_job():
    job_id = request.form.get("id", "")
    ok = job_id.isdigit() and db.cancel_job(int(job_id))
    if ok:
        note(f"cancel requested for job {job_id}")
    return jsonify(ok=ok), (200 if ok else 409)


@app.route("/options", methods=["POST"])
def save_options():
    """Save options from the Options dialog. Ones set by an environment variable can't change here."""
    values, problems = {}, []
    for entry in settings.current():
        option = entry["option"]
        if option.key not in request.form:
            continue  # not sent: unchanged
        raw = request.form[option.key]
        if entry["source"] == "env":
            continue  # greyed out in the dialog: the variable decides
        try:
            value = settings.parse(option, raw)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if value != entry["value"]:
            values[option.key] = "1" if value is True else "0" if value is False else f"{value:g}"
    if problems:
        return jsonify(ok=False, error=" ".join(problems)), 400
    if values:
        db.write_settings(values)
        for key, value in values.items():
            option = settings.BY_KEY[key]
            shown = ("on" if value == "1" else "off") if option.kind == "switch" else f"{value} {option.unit}"
            note(f"option changed: {option.label} → {shown}")
    return jsonify(ok=True, changed=len(values))


LOG_SOURCES = ("worker", "web", "system")


@app.route("/log")
def log_page():
    return render_template("log.html")


@app.route("/log/data")
def log_data():
    """Log lines for the Log page, newest first. source: worker, web, system, or all."""
    source = request.args.get("source", "all")
    source = source if source in LOG_SOURCES else None
    limit = 200

    def int_arg(name):
        value = request.args.get(name, "")
        return int(value) if value.isdigit() else None

    rows = db.read_log(source, before=int_arg("before"), after=int_arg("after"), limit=limit)
    items = [{"id": r["id"], "ts": r["ts"], "source": r["source"], "level": r["level"], "line": r["line"]} for r in rows]
    return jsonify(ok=True, items=items, more=len(rows) == limit)


if __name__ == "__main__":
    # Local development only; the container serves the app with gunicorn (see run.py).
    app.run(host="0.0.0.0", port=5000)
