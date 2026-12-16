import os
import shutil
from datetime import datetime
from pathlib import Path

from flask import Flask, flash, jsonify, redirect, render_template, request, send_file, url_for

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-me")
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


def wants_json() -> bool:
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


@app.route("/")
def index():
    try:
        directory = safe_path(request.args.get("path", ""))
        if not directory.is_dir():
            raise ValueError("Not a directory")

        rel_path = folder_arg(directory)
        parts = Path(rel_path).parts if rel_path else ()
        breadcrumbs = [{"name": name, "path": "/".join(parts[:i + 1])} for i, name in enumerate(parts)]

        items = []
        total_size = 0
        for path in directory.iterdir():
            try:
                st = path.stat()
                is_dir = path.is_dir()
            except OSError:
                continue
            modified = datetime.fromtimestamp(st.st_mtime)
            items.append({
                "name": path.name,
                "rel": relative(path),
                "is_dir": is_dir,
                "kind": "folder" if is_dir else kind_of(path),
                "size": 0 if is_dir else st.st_size,
                "size_h": "" if is_dir else human_size(st.st_size),
                "mtime": int(st.st_mtime),
                "mtime_iso": modified.isoformat(timespec="minutes"),
                "mtime_text": modified.strftime("%b %d, %Y %H:%M"),
            })
            if not is_dir:
                total_size += st.st_size
        items.sort(key=lambda i: (not i["is_dir"], i["name"].lower()))
        n_dirs = sum(1 for i in items if i["is_dir"])
        counts = {"dirs": n_dirs, "files": len(items) - n_dirs, "size_h": human_size(total_size)}
        return render_template("index.html", root=str(ROOT), rel_path=rel_path, breadcrumbs=breadcrumbs,
                               items=items, counts=counts)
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
        if not directory.is_dir():
            raise ValueError("Invalid directory")
        for upload in request.files.getlist("files"):
            if upload.filename:
                destination = safe_path((Path(relative(directory)) / Path(upload.filename).name).as_posix())
                upload.save(destination)
                saved += 1
        if not saved:
            raise ValueError("No files")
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
        name = Path(request.form.get("name", "").strip()).name
        if not name or name in (".", ".."):
            raise ValueError("Invalid name")
        (parent / name).mkdir()
        flash(f"Created folder “{name}”.", "success")
    except FileExistsError:
        flash("A file or folder with that name already exists.", "error")
    except (ValueError, OSError):
        flash("Could not create folder.", "error")
    return redirect(url_for("index", path=folder))


@app.route("/delete", methods=["POST"])
def delete():
    back = ""
    try:
        path = safe_path(request.form.get("path", ""))
        if path == ROOT:
            raise ValueError("Cannot delete root")
        back = folder_arg(path.parent)
        if path.is_dir():
            shutil.rmtree(path)
        elif path.is_file():
            path.unlink()
        else:
            raise ValueError("Not found")
        flash(f"Deleted “{path.name}”.", "success")
    except (ValueError, OSError):
        flash("Could not delete item.", "error")
    return redirect(url_for("index", path=back))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
