from flask import Flask, render_template_string, send_file, request, redirect, url_for, flash
from pathlib import Path
import shutil
import os

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-me")
ROOT = Path(os.environ.get("DATA_ROOT", "/data")).resolve()
ROOT.mkdir(parents=True, exist_ok=True)

PAGE = r'''<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>File Manager</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 1000px; margin: 2rem auto; padding: 0 1rem; }
    table { width: 100%; border-collapse: collapse; }
    th, td { padding: .6rem; border-bottom: 1px solid #ddd; text-align: left; }
    form { display: inline; }
    .toolbar { display: flex; gap: 1rem; flex-wrap: wrap; margin: 1rem 0 1.5rem; }
    .muted { color: #666; }
  </style>
</head>
<body>
  <h1>File Manager</h1>
  <p class="muted">Mounted volume: {{ root }}</p>
  <p><a href="{{ url_for('index') }}">🏠 Root</a>{% for part in breadcrumbs %} / <a href="{{ url_for('index', path=part.path) }}">{{ part.name }}</a>{% endfor %}</p>
  {% for message in get_flashed_messages() %}<p><strong>{{ message }}</strong></p>{% endfor %}
  <div class="toolbar">
    <form method="post" action="{{ url_for('upload') }}" enctype="multipart/form-data">
      <input type="hidden" name="path" value="{{ rel_path }}">
      <input type="file" name="files" multiple required>
      <button type="submit">Upload</button>
    </form>
    <form method="post" action="{{ url_for('mkdir') }}">
      <input type="hidden" name="path" value="{{ rel_path }}">
      <input name="name" placeholder="New folder" required>
      <button type="submit">Create folder</button>
    </form>
  </div>
  <table>
    <thead><tr><th>Name</th><th>Type</th><th>Size</th><th>Actions</th></tr></thead>
    <tbody>
    {% for item in items %}
      <tr>
        <td>{% if item.is_dir %}<a href="{{ url_for('index', path=item.rel) }}">📁 {{ item.name }}</a>{% else %}{{ item.name }}{% endif %}</td>
        <td>{{ 'Folder' if item.is_dir else 'File' }}</td>
        <td>{{ item.size if not item.is_dir else '-' }}</td>
        <td>
          {% if not item.is_dir %}<a href="{{ url_for('download', path=item.rel) }}">Download</a>{% endif %}
          <form method="post" action="{{ url_for('delete', _external=False) }}" onsubmit="return confirm('Delete {{ item.name }}?')">
            <input type="hidden" name="path" value="{{ item.rel }}">
            <button type="submit">Delete</button>
          </form>
        </td>
      </tr>
    {% else %}<tr><td colspan="4" class="muted">This folder is empty.</td></tr>{% endfor %}
    </tbody>
  </table>
</body>
</html>'''


def safe_path(rel: str = "") -> Path:
    rel = (rel or "").replace("\\", "/")
    candidate = (ROOT / rel).resolve()
    if candidate != ROOT and ROOT not in candidate.parents:
        raise ValueError("Invalid path")
    return candidate


def relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


@app.route("/")
def index():
    try:
        directory = safe_path(request.args.get("path", ""))
        if not directory.is_dir():
            raise ValueError("Not a directory")

        rel_path = relative(directory)
        parts = [] if rel_path == "." else Path(rel_path).parts
        breadcrumbs = []
        for i, name in enumerate(parts):
            breadcrumbs.append({"name": name, "path": "/".join(parts[:i + 1])})

        items = []
        for path in sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            try:
                items.append({"name": path.name, "rel": relative(path), "is_dir": path.is_dir(), "size": path.stat().st_size})
            except OSError:
                pass
        return render_template_string(PAGE, root=str(ROOT), rel_path=rel_path if rel_path != "." else "", breadcrumbs=breadcrumbs, items=items)
    except (ValueError, OSError):
        flash("The requested path is invalid.")
        return redirect(url_for("index"))


@app.route("/download")
def download():
    try:
        path = safe_path(request.args.get("path", ""))
        if not path.is_file():
            raise ValueError("Not a file")
        return send_file(path, as_attachment=True)
    except (ValueError, OSError):
        flash("File not found.")
        return redirect(url_for("index"))


@app.route("/upload", methods=["POST"])
def upload():
    try:
        directory = safe_path(request.form.get("path", ""))
        if not directory.is_dir():
            raise ValueError("Invalid directory")
        for upload in request.files.getlist("files"):
            if upload.filename:
                destination = safe_path((Path(relative(directory)) / Path(upload.filename).name).as_posix())
                upload.save(destination)
        flash("Upload complete.")
    except (ValueError, OSError):
        flash("Upload failed.")
    return redirect(url_for("index", path=request.form.get("path", "")))


@app.route("/mkdir", methods=["POST"])
def mkdir():
    try:
        parent = safe_path(request.form.get("path", ""))
        name = Path(request.form.get("name", "")).name
        if not name:
            raise ValueError("Invalid name")
        (parent / name).mkdir()
        flash("Folder created.")
    except (FileExistsError, ValueError, OSError):
        flash("Could not create folder.")
    return redirect(url_for("index", path=request.form.get("path", "")))


@app.route("/delete", methods=["POST"])
def delete():
    try:
        path = safe_path(request.form.get("path", ""))
        if path == ROOT:
            raise ValueError("Cannot delete root")
        if path.is_dir():
            shutil.rmtree(path)
        elif path.is_file():
            path.unlink()
        else:
            raise ValueError("Not found")
        flash("Deleted.")
    except (ValueError, OSError):
        flash("Could not delete item.")
    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
