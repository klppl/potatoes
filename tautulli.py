"""Read Plex play history in the worker. Web requests use the last complete snapshot."""
import hashlib
import json
import time
from itertools import islice
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import db
import media
import presets
import settings

PAGE = 100
SAMPLES = 25
LIBRARY_SECONDS = 10
TEST_SECONDS = 60
REFUSED = "Tautulli refused the API key."
TIMEOUT = "Tautulli took too long to answer."
SLOW_LIBRARY = "Tautulli took too long to list this library."
DOWN = "Couldn’t read Tautulli. Check the URL, API key and connection."


def mappings(text, root):
    pairs = {}
    for pair in filter(None, text.split(";")):
        left, _, right = pair.partition("=")
        if not left.strip() and not right.strip():
            continue
        if PureWindowsPath(left.strip()).drive or PureWindowsPath(right.strip()).drive:
            raise ValueError("Windows paths aren’t supported. Use absolute Unix paths like /media/Movies.")
        prefix, folder = PurePosixPath(left.strip()), Path(right.strip())
        if not prefix.is_absolute() or ".." in prefix.parts or prefix in pairs:
            raise ValueError("Use a different absolute Plex path for each row.")
        if not folder.is_relative_to(root) or ".." in folder.parts or folder.resolve() != folder or not folder.is_dir():
            raise ValueError(f"Choose an existing folder under {root}.")
        pairs[prefix] = folder
    return pairs


def mapped(file, pairs):
    path = PurePosixPath(file)
    for prefix in sorted(pairs, key=lambda p: -len(p.parts)):
        if path.is_relative_to(prefix):
            tail = path.relative_to(prefix)
            if tail.parts and not any(part.startswith(".") for part in tail.parts):
                local = pairs[prefix] / tail
                if local.resolve() == local and local.is_file():
                    return local, str(local)
            return None, f"Can’t see {file} under {pairs[prefix]}."
    return None, f"Add a mapping for {path.parent}."


def validate(config, root):
    url = config["tautulli_url"]
    try:
        parts = urlsplit(url)
        if url and (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                    or parts.query or parts.fragment or parts.port == 0):
            raise ValueError
    except ValueError:
        raise ValueError("Use a Tautulli URL like http://server:8181.") from None
    for name, low, high in (("tautulli_days", 0, 36500), ("tautulli_limit", 1, 100)):
        value = config[name]
        if not value.isdecimal() or not low <= int(value) <= high:
            raise ValueError(f"Use {low} to {high} for {name.split('_')[-1]}.")
    if config["tautulli_auto"] not in ("0", "1") or (config["tautulli_auto"] == "1" and
            (not presets.find(config["tautulli_preset"]) or not configured(config) or not config["plex_paths"])):
        raise ValueError("For automatic shrinking, add a URL, key, mapping and preset.")
    return mappings(config["plex_paths"], root)


def configured(config):
    return bool(config["tautulli_url"] and config["tautulli_api_key"])


class APIError(ValueError):
    """Only messages safe to display and log, never the underlying request URL."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Client:
    def __init__(self, config, testing=False):
        self.url = config["tautulli_url"].rstrip("/")
        self.base = self.url + "/api/v2?"
        self.key = config["tautulli_api_key"]
        self.opener = build_opener(NoRedirect)
        self.end = time.monotonic() + TEST_SECONDS if testing else None
        self.deadline = self.end
        self.next_call = 0
        self.query_auth = False
        self.skipped = 0
        self.unmapped = 0
        self.warnings = set()

    def skip(self, exc):
        if isinstance(exc, APIError):
            if str(exc) == REFUSED:
                raise exc  # A refused key affects every subsequent request.
            self.warnings.add(str(exc))
        self.skipped += 1

    def _request(self, cmd, params):
        if self.deadline and max(time.monotonic(), self.next_call) >= self.deadline:
            raise TimeoutError
        time.sleep(max(0, self.next_call - time.monotonic()))
        self.next_call = time.monotonic() + (0.25 if cmd == "get_metadata" else 0.1)
        timeout = min(LIBRARY_SECONDS, self.deadline - time.monotonic()) if self.deadline else 10
        if params.get("refresh") and not self.deadline:
            timeout = 60  # Rebuilding a whole section may require a round trip to Plex.
        if timeout <= 0:
            raise TimeoutError
        query = dict(cmd=cmd, **params)
        headers = {}
        if self.query_auth:
            query["apikey"] = self.key
        else:
            headers["X-Api-Key"] = self.key
        request = Request(self.base + urlencode(query), headers=headers)
        try:
            response = self.opener.open(request, timeout=timeout)
        except HTTPError as exc:
            with exc:
                if exc.code in (401, 403):
                    return None
                if exc.code != 400:
                    raise
                result = json.load(exc)["response"]
        else:
            with response:
                result = json.load(response)["response"]
        if result["result"] == "success":
            # Never display or cache a URL reflected by a proxy or API.
            payload = json.dumps(result["data"], ensure_ascii=False)
            if result["data"] is None or self.key in payload or quote_plus(self.key) in payload:
                raise ValueError
            return result["data"]
        message = str(result.get("message", "")).lower()
        if "invalid apikey" in message:
            raise APIError(REFUSED)
        if "apikey is required" in message:
            return None
        raise ValueError

    def call(self, cmd, **params):
        try:
            data = self._request(cmd, params)
            if data is None and not self.query_auth:
                # Older servers require the query parameter. Remember this for the scan.
                self.query_auth = True
                data = self._request(cmd, params)
            if data is not None:
                return data
            error = REFUSED
        except APIError as exc:
            error = str(exc)
        except HTTPError:
            error = DOWN
        except OSError as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            url = self.url.replace(self.key, "…").replace(quote_plus(self.key), "…")
            error = TIMEOUT if isinstance(reason, TimeoutError) else f"Couldn't reach Tautulli at {url}."
        except Exception:
            error = DOWN
        # Leave the exception handler before raising, dropping urllib's URL and context.
        raise APIError(error)

    def leaves(self, section, kind, parent=None, title=""):
        start = 0
        while True:
            args = dict(section_id=section, section_type=kind, start=start, length=SAMPLES if self.end else PAGE,
                        order_column="last_played", order_dir="asc")
            if parent:
                args["rating_key"] = parent
            if not parent and not start and not self.deadline:
                args["refresh"] = "true"
            page = self.call("get_library_media_info", **args)
            rows = page["data"]
            for row in rows:
                name = title + row["title"]
                if kind in ("show", "season"):
                    child = "season" if kind == "show" else "episode"
                    try:
                        yield from self.leaves(section, child, row["rating_key"], name + " · ")
                    except (ValueError, KeyError, TypeError) as exc:
                        if self.deadline:
                            raise
                        self.skip(exc)
                else:
                    yield row, name
            if self.end:
                break  # Only sample the first page at each level.
            start += len(rows)
            total = page.get("recordsFiltered", page.get("recordsTotal"))
            if not rows or (start >= int(total) if total is not None else len(rows) < PAGE):
                break

    def files(self, row):
        metadata = self.call("get_metadata", rating_key=row["rating_key"])
        for info in metadata.get("media_info", []):
            for part in info.get("parts", []):
                if part.get("file"):
                    codec = info.get("video_codec") or row.get("video_codec") or "Unknown"
                    yield part["file"], codec, int(info.get("height") or 0)

    def libraries(self):
        seen = set()
        for lib in self.call("get_library_names"):
            section = str(lib["section_id"])
            if section in seen or str(lib.get("is_archived", "")).lower() in settings.TRUE:
                continue
            seen.add(section)
            kind = lib["section_type"]
            rows = self.leaves(section, kind) if kind in ("movie", "show") else None
            yield lib["section_name"], rows

    def sample(self, rows, pairs):
        remote = set()
        missing = None
        files = (file for row, _ in islice(rows, SAMPLES) for file, _, _ in self.files(row))
        for file in islice(files, SAMPLES):
            prefix = PurePosixPath(file).parent
            if not any(prefix.is_relative_to(p) for p in pairs):
                remote.add(str(PurePosixPath(*prefix.parts[:3])))
                continue
            local, message = mapped(file, pairs)
            if local:
                found = f"Found {local}."
                if remote:
                    found += f" Some files are on paths potato can't see ({', '.join(sorted(remote))}); those are skipped."
                return found
            missing = message
        if missing:
            return missing
        if remote:
            return f"Add a mapping for {', '.join(sorted(remote))}."
        return "No videos yet."

    def samples(self, pairs):
        messages = []
        for name, rows in self.libraries():
            self.deadline = min(self.end, time.monotonic() + LIBRARY_SECONDS)
            try:
                message = self.sample(rows, pairs) if rows else "Not a movie or TV library."
            except APIError as exc:
                message = SLOW_LIBRARY if str(exc) == TIMEOUT else str(exc)
            except (KeyError, TypeError, ValueError):
                message = DOWN
            messages.append(f"{name}: {message}")
        return "\n".join(messages) or "No libraries found."

    def scan(self, pairs, root, days):
        cutoff = time.time() - days * 86400
        items = {}
        for _, rows in self.libraries():
            for row, name in rows or ():
                added = int(row.get("added_at") or 0)
                if days and (not added or added > cutoff):
                    continue
                try:
                    files = list(self.files(row))
                except (ValueError, KeyError, TypeError) as exc:
                    self.skip(exc)
                    continue
                for file, codec, height in files:
                    plex_path = PurePosixPath(file)
                    if not any(plex_path.is_relative_to(p) for p in pairs):
                        self.unmapped += 1
                        continue
                    path, _ = mapped(file, pairs)
                    if path and media.is_video(path):
                        rel = str(path.relative_to(root))
                        stat = path.stat()
                        items[rel] = dict(rel=rel, title=name, codec=codec, height=height, size=stat.st_size,
                                          mtime=stat.st_mtime_ns, plays=int(row.get("play_count") or 0),
                                          last=int(row.get("last_played") or 0))
        return sorted(items.values(), key=lambda i: (bool(i["plays"] or i["last"]), i["last"], -i["size"]))


def source(config):
    fields = [config[k] for k in ("tautulli_url", "tautulli_api_key", "plex_paths", "tautulli_days")]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def snapshot(config, auto=False):
    with db.connect() as conn:
        state = dict(conn.execute("SELECT * FROM tautulli_cache").fetchone())
        items = json.loads(state.pop("items") or "[]") if state["source"] == source(config) else []
        # Earlier snapshots stored just the ordered list.
        state["skipped"] = 0
        state["unmapped"] = 0
        if isinstance(items, dict):
            state["skipped"] = items["skipped"]
            state["unmapped"] = items.get("unmapped", 0)
            state["warning"] = items.get("warning", "")
            items = items["rows"]
        if state["source"] != source(config):
            state["refreshed"] = None
        skip = {r["src"] for r in conn.execute("SELECT src, status FROM shrinks")
                if auto or r["status"] in db.SHRINK_ACTIVE}
        attempts = {tuple(r) for r in conn.execute("SELECT * FROM tautulli_attempts")} if auto else set()
    return state, [i for i in items if i["rel"] not in skip and (i["rel"], i["size"], i["mtime"]) not in attempts]


def changed(root, item):
    path = root / item["rel"]
    try:
        if not path.is_relative_to(root) or ".." in path.parts or path.resolve() != path or not path.is_file():
            return True
        stat = path.stat()
        return (stat.st_size, stat.st_mtime_ns) != (item["size"], item["mtime"])
    except (OSError, RuntimeError):
        return True


def queue(root, items, preset, count, capacity=None):
    if not preset or settings.get("read_only") or media.work_ready():
        return 0
    marks = db.active_marks()
    paths, attempts = [], {}
    target = ("hevc", "h265", "x265") if preset["codec"] == "x265" else ("av1",)
    for item in items:
        if capacity is not None and item["codec"].lower() in target:
            if not preset["height"] or item.get("height", 0) <= preset["height"]:
                continue
        rel = item["rel"]
        path = root / rel
        try:
            if changed(root, item):
                continue
            if any(str(p) in marks for p in (Path(rel), *Path(rel).parents)):
                continue
            if not media.is_video(path) or not media.writable_folder(path.parent, root):
                continue
        except (OSError, RuntimeError):
            continue
        paths.append((rel, item["size"]))
        attempts[rel] = item["mtime"]
        if len(paths) == count:
            break
    options = presets.job_options(preset, settings.get("shrink_min_saving"))
    return db.add_shrinks(paths, options, capacity=capacity, attempts=attempts)


def record_failure(message):
    print(f"Tautulli: {message}", flush=True)
    with db.connect() as conn:
        conn.execute("UPDATE tautulli_cache SET requested=0, error=?", (message,))


def tick(root, scheduled):
    config, _ = settings.tautulli_config()
    auto = scheduled and config["tautulli_auto"] == "1"
    with db.connect() as conn:
        requested = conn.execute("SELECT requested FROM tautulli_cache").fetchone()[0]
    if not requested and not auto:
        return
    try:
        pairs = validate(config, root)
        if not configured(config):
            raise ValueError("Set the Tautulli URL and API key first.")
    except ValueError as exc:
        record_failure(str(exc))
        return
    except (OSError, RuntimeError):
        record_failure("Check the mapped folders.")
        return
    try:
        state, items = snapshot(config, auto)
        if requested or state["error"] or time.time() - (state["refreshed"] or 0) >= 86400:
            client = Client(config)
            rows = client.scan(pairs, root, int(config["tautulli_days"]))
            warning = " ".join(sorted(client.warnings))
            payload = json.dumps(dict(rows=rows, skipped=client.skipped, unmapped=client.unmapped, warning=warning))
            if client.skipped:
                print(f"Tautulli: skipped {client.skipped} unreadable entries. {warning}", flush=True)
            with db.connect() as conn:
                conn.execute("UPDATE tautulli_cache SET source=?, refreshed=?, items=?, requested=0, error=NULL",
                             (source(config), int(time.time()), payload))
            if auto:
                _, items = snapshot(config, True)
        if auto and settings.tautulli_config()[0] == config:
            limit = int(config["tautulli_limit"])
            queue(root, items, presets.find(config["tautulli_preset"]), limit, limit)
    except APIError as exc:
        record_failure(str(exc))
    except Exception:
        record_failure(DOWN)
