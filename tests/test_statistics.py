"""The shrink history and the Statistics page."""
import json
import re
import sqlite3
import time
from datetime import datetime

import pytest

import db
import figures
import worker
from conftest import FAST


@pytest.fixture
def web(potato, monkeypatch):
    """The web app, signed in (dev mode), on the test folders."""
    import app
    monkeypatch.setattr(app, "ROOT", potato.root)
    monkeypatch.setattr(app, "DEV", True)
    for key in app.settings.TAUTULLI:
        monkeypatch.delenv("POTATO_" + key.upper(), raising=False)
    return app.app.test_client(), app


def history():
    return [dict(r) for r in db.history()]


def finished(rel, status, note, src_size=1000, new_size=None, facts=None, started_ago=60, preset=None):
    """A shrinks row that the worker finishes the usual way (finish_shrink)."""
    options = json.dumps({"preset": preset or FAST, "min_saving": 5})
    now = int(time.time())
    with db.connect() as conn:
        shrink_id = conn.execute(
            "INSERT INTO shrinks (src, options, status, src_size, created_at, started_at) VALUES (?, ?, 'running', ?, ?, ?)",
            (rel, options, src_size, now, now - started_ago if started_ago is not None else None)).lastrowid
        fields = {"new_size": new_size} if new_size is not None else {}
        worker.finish_shrink(conn, shrink_id, status, note, facts, **fields)
    return shrink_id


def page(web) -> str:
    client, _ = web
    response = client.get("/stats")
    assert response.status_code == 200
    return response.get_data(as_text=True)


# ---- The history is written whenever a shrink ends -----------------------------------------

def test_done_is_kept_with_its_details(potato, clips):
    potato.add(clips.big, "media/Movies/Clip (2001)/Clip.mkv")

    row = potato.shrink("media/Movies/Clip (2001)/Clip.mkv")

    assert row["status"] == "done", row["note"]
    [h] = history()
    assert h["status"] == "done"
    assert (h["library"], h["name"]) == ("media/Movies", "Clip.mkv")
    assert (h["src_size"], h["new_size"]) == (row["src_size"], row["new_size"])
    assert (h["codec"], h["height"], h["preset"], h["target"], h["encoder"]) == ("h264", 240, "Test", "x265", "cpu")
    assert h["seconds"] is not None and h["seconds"] >= 0
    assert h["finished_at"] == row["finished_at"]
    assert h["reason"] is None


def test_skipped_failed_and_cancelled_are_kept(potato, clips, monkeypatch):
    potato.add(clips.lean, "Lean.mkv")
    potato.add(clips.garbage, "Fake.mkv")
    potato.add(clips.big, "Cancel.mkv")
    assert potato.shrink("Lean.mkv", {**FAST, "crf": 0})["status"] == "skipped"
    assert potato.shrink("Fake.mkv")["status"] == "failed"

    def cancelled(*args):
        raise worker.Cancelled()

    monkeypatch.setattr(worker, "encode", cancelled)
    assert potato.shrink("Cancel.mkv")["status"] == "cancelled"

    rows = {h["name"]: h for h in history()}
    assert rows["Lean.mkv"]["status"] == "skipped"
    assert rows["Lean.mkv"]["reason"] == "Not worth it"
    assert rows["Lean.mkv"]["new_size"] is not None
    assert rows["Fake.mkv"]["status"] == "failed"
    assert rows["Fake.mkv"]["reason"] == "ffprobe couldn't read it"
    assert rows["Cancel.mkv"]["status"] == "cancelled"
    assert rows["Cancel.mkv"]["codec"] == "h264"


def test_finished_after_a_restart_is_kept(potato):
    (potato.root / "Clip.mkv").write_bytes(b"new")
    (potato.root / "Clip.mkv.old").write_bytes(b"the original")
    stopped = potato.root / "Stopped.mkv"
    stopped.write_bytes(b"original")
    options = json.dumps({"preset": FAST, "min_saving": 5})
    with db.connect() as conn:
        for src, status, old, dest in (("Clip.mkv", "running", "Clip.mkv.old", "Clip.mkv"),
                                       ("Stopped.mkv", "cancelling", None, None)):
            conn.execute("INSERT INTO shrinks (src, options, status, src_size, old, dest, created_at, started_at) "
                         "VALUES (?, ?, ?, 12, ?, ?, 1, 1)", (src, options, status, old, dest))

    worker.recover_shrinks()

    rows = {h["name"]: h for h in history()}
    assert rows["Clip.mkv"]["status"] == "done"
    assert (rows["Clip.mkv"]["src_size"], rows["Clip.mkv"]["new_size"]) == (12, 3)
    assert rows["Clip.mkv"]["preset"] == "Test"
    assert rows["Stopped.mkv"]["status"] == "cancelled"
    assert db.stats()["saved_bytes"] == 9


def test_restart_that_starts_over_writes_nothing(potato):
    (potato.root / "Clip.mkv").write_bytes(b"original")
    with db.connect() as conn:
        conn.execute("INSERT INTO shrinks (src, options, status, created_at) VALUES ('Clip.mkv', '{}', 'running', 1)")

    worker.recover_shrinks()

    assert history() == []


def test_trimming_job_history_keeps_the_statistics(potato):
    finished("Movies/A/A.mkv", "done", "Saved", 1000, 400)
    finished("Movies/B/B.mkv", "skipped", "It's already x265 (HEVC).")
    with db.connect() as conn:
        conn.execute("UPDATE shrinks SET finished_at = 1")   # long ago

    worker.run_once()

    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM shrinks").fetchone()[0] == 0
    assert [h["name"] for h in history()] == ["A.mkv", "B.mkv"]


def test_clearing_the_potato_list_keeps_the_statistics(potato):
    finished("A.mkv", "done", "Saved", 1000, 400)

    db.clear_shrinks()

    assert len(history()) == 1


# ---- An older database -------------------------------------------------------------------

OLD_SCHEMA = """
CREATE TABLE shrinks (id INTEGER PRIMARY KEY, src TEXT NOT NULL, options TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', stage TEXT, progress REAL NOT NULL DEFAULT 0, speed TEXT,
    src_size INTEGER NOT NULL DEFAULT 0, new_size INTEGER, dest TEXT, old TEXT, temp TEXT,
    created_at INTEGER NOT NULL, started_at INTEGER, finished_at INTEGER, note TEXT);
CREATE TABLE stats (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
INSERT INTO stats VALUES ('created_at', 1700000000), ('saved_bytes', 9600), ('shrunk_count', 3);
"""


def test_backfill_from_an_older_database(potato, monkeypatch):
    path = db.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    options = json.dumps({"preset": {**FAST, "name": "x265 · Balanced"}, "min_saving": 5})
    old = sqlite3.connect(path)
    old.executescript(OLD_SCHEMA)
    rows = [
        ("plex/MOVIES/A (2001)/A.mkv", "done", 5000, 2000, 100, 400,
         "Saved 60%: 4.9 KB → 2.0 KB, on Intel graphics, VMAF 95.3. The original is in the trash as “A.mkv.old”."),
        ("TV/Show/Season 1/B.mkv", "done", 1000, 400, 100, 200, "Saved 60%: 1000 B → 400 B. The original is in the trash."),
        ("C.mkv", "skipped", 300, 290, 100, 150, "Not worth it: the new file would be 290 B, only 3% smaller. The original was kept."),
        ("D.mkv", "failed", 0, None, None, 150, "Couldn’t shrink it: ffmpeg stopped: Conversion failed!. The original was left as it is."),
        ("E.mkv", "cancelled", 0, None, None, 150, "Cancelled."),   # still waiting when cancelled
        ("F.mkv", "cancelled", 0, None, 100, 150, "Cancelled. The original was left as it is."),
        ("G.mkv", "running", 0, None, 100, None, None),
    ]
    old.executemany("INSERT INTO shrinks (src, options, status, src_size, new_size, created_at, started_at, finished_at, note) "
                    "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)",
                    [(src, options, status, size, new, started, done, note) for src, status, size, new, started, done, note in rows])
    old.commit()
    old.close()

    found = {h["name"]: h for h in history()}

    assert sorted(found) == ["A.mkv", "B.mkv", "C.mkv", "D.mkv", "F.mkv"]
    a = found["A.mkv"]
    assert (a["library"], a["encoder"], a["vmaf"], a["preset"], a["target"], a["seconds"]) == \
        ("plex/MOVIES", "gpu", 95.3, "x265 · Balanced", "x265", 300)
    assert (found["B.mkv"]["library"], found["B.mkv"]["encoder"]) == ("TV", "cpu")
    assert found["C.mkv"]["reason"] == "Not worth it"
    assert found["D.mkv"]["reason"] == "ffmpeg stopped"
    # Once only: a restart doesn't copy them again.
    monkeypatch.setattr(db, "_started", False)
    assert len(history()) == 5
    # The totals already counted a video that's no longer listed; the page says so.
    data = figures.compute(db.history(), db.stats())
    assert (data["earlier_count"], data["earlier_saved"]) == (1, 9600 - 3000 - 600)


def test_a_new_database_backfills_nothing(potato):
    assert history() == []
    assert "history_backfilled" in db.stats()


# ---- What the numbers add up to ----------------------------------------------------------

def row(when: datetime, saved: int = 100, src: int = 1000, **more) -> dict:
    base = {"finished_at": int(when.timestamp()), "status": "done", "library": "Movies", "name": "x.mkv",
            "src_size": src, "new_size": src - saved, "codec": "h264", "height": 1080, "preset": "x265 · Balanced",
            "target": "x265", "encoder": "cpu", "seconds": 60, "vmaf": None, "reason": None}
    return {**base, **more}


def test_months_across_a_year_boundary():
    now = datetime(2027, 2, 10, 12)
    assert figures.last_months(now)[0] == (2026, 3)
    assert figures.last_months(now)[-1] == (2027, 2)
    assert figures.last_months(datetime(2027, 1, 1), 3) == [(2026, 11), (2026, 12), (2027, 1)]
    rows = [row(datetime(2026, 12, 31, 23, 30), 300), row(datetime(2027, 1, 1, 0, 30), 200),
            row(datetime(2027, 1, 20), 50), row(datetime(2026, 2, 27), 999)]   # 2026-02 is 12 months back: left out

    data = figures.compute(rows, {"shrunk_count": 4, "saved_bytes": 1549}, now=now)

    months = {(m["year"], m["month"]): m for m in data["months"]}
    assert len(data["months"]) == 12
    assert months[(2026, 12)]["saved"] == 300
    assert months[(2027, 1)]["saved"] == 250
    assert (2026, 2) not in months
    assert months[(2026, 12)]["width"] == 100
    assert months[(2027, 1)]["label"] == "Jan 2027"
    assert data["months"][0]["label"] == "Mar 2026"
    assert months[(2026, 12)]["label"] == "Dec"


def test_groups_biggest_reasons_and_time():
    when = datetime(2027, 1, 5)
    rows = [row(when, 600, 1000, library="media/Movies", name="Big.mkv", encoder="gpu", seconds=10),
            row(when, 100, 1000, library="media/TV", name="Small.mkv", codec="mpeg4", target="av1", preset="AV1 · Balanced"),
            row(when, 0, 0, status="skipped", new_size=None, reason="Not worth it"),
            row(when, 0, 0, status="skipped", new_size=None, reason="Not worth it"),
            row(when, 0, 0, status="failed", new_size=None, reason="ffmpeg stopped", seconds=None)]

    data = figures.compute(rows, {"shrunk_count": 2, "saved_bytes": 700}, now=when)

    assert [g["name"] for g in data["libraries"]] == ["media/Movies", "media/TV"]
    assert [g["name"] for g in data["codecs"]] == ["H.264 → x265", "MPEG-4 → AV1"]
    assert data["presets"][0] == {"name": "x265 · Balanced", "count": 1, "saved": 600, "before": 1000, "percent": 60}
    assert [b["name"] for b in data["biggest"]] == ["Big.mkv", "Small.mkv"]
    assert data["percent"] == 35
    assert (data["skipped"], data["failed"]) == (2, 1)
    assert data["reasons"][0] == {"text": "Not worth it", "count": 2}
    assert data["seconds"] == 10 + 60 + 60 + 60
    assert data["per_gb"]["gpu"] == pytest.approx(10 / (1000 / 1e9))
    assert data["earlier_count"] == 0 and data["earlier_saved"] == 0


def test_estimate_only_with_candidates():
    when = datetime(2027, 1, 5)
    assert figures.compute([], {}, now=when)["estimate"] is None
    candidates = [{"size": 1000, "codec": "h264"}, {"size": 1000, "codec": "hevc"}]
    assert figures.compute([], {}, now=when, candidates=candidates)["estimate"] == {"count": 2, "saved": 450}


@pytest.mark.parametrize("rel,library", [
    ("Movies/Film (2001)/Film (2001).mkv", "Movies"),
    ("Movies/Film/Film.mkv", "Movies"),
    ("Movies/Two Parts/Two Parts - pt1.mkv", "Movies"),
    ("TV/Show/Season 1/e1.mkv", "TV"),
    ("TV/Show (2010)/Season 1/e1.mkv", "TV"),
    ("TV/Show/Specials/e0.mkv", "TV"),
    ("media/Movies/Film (2001)/Film.mkv", "media/Movies"),
    ("media/Movies/Loose Film (1999).avi", "media/Movies"),
    ("plex/TV/Show/Season 1/e1.mkv", "plex/TV"),
    ("Downloads/clip.mkv", "Downloads"),
    ("clip.mkv", ""),
])
def test_library_of(rel, library):
    assert db.library_of(rel) == library


@pytest.mark.parametrize("status,note,reason", [
    ("skipped", "Its video bitrate (1.2 Mb/s) is already low for 1080p (under 3.0 Mb/s).", "Its video bitrate is already low for 1080p"),
    ("skipped", "It's already x265 (HEVC).", "It's already x265"),
    ("skipped", "Quality too low: VMAF 88.1 (minimum is 93). The original was kept.", "Quality too low"),
    ("failed", "Couldn’t shrink it: Map a work folder to /work first. The original was left as it is.",
     "Map a work folder to … first"),
    ("failed", "Couldn’t shrink it: No space left on device. The original was left as it is.", "No space left on device"),
    ("done", "Saved 40%", None),
    ("cancelled", "Cancelled.", None),
])
def test_short_reason(status, note, reason):
    assert db.short_reason(status, note) == reason


# ---- The page ----------------------------------------------------------------------------

def test_page_with_nothing_yet(web):
    html = page(web)
    assert "No videos shrunk yet" in html
    assert "Saved per month" not in html


def test_page_with_one_video(web):
    finished("Movies/A (2001)/A.mkv", "done", "Saved", 4_000_000, 1_000_000)

    html = page(web)

    assert "So far" in html
    assert "A.mkv" in html and "75% smaller" in html
    assert "Saved per month" not in html


def test_page_with_data(web):
    finished("media/Movies/A (2001)/A.mkv", "done", "Saved", 4_000_000, 1_000_000,
             {"codec": "h264", "height": 1080, "encoder": "gpu", "preset": "Test"})
    finished("media/TV/Show/Season 1/B.mkv", "done", "Saved", 2_000_000, 1_500_000, {"codec": "mpeg4", "encoder": "cpu"})
    finished("C.mkv", "skipped", "Not worth it: the new file would be 1 MB, only 2% smaller. The original was kept.")
    finished("D.mkv", "failed", "Couldn’t shrink it: ffmpeg stopped: boom. The original was left as it is.")

    html = page(web)

    for text in ("Saved per month", "Per library", "media/Movies", "media/TV", "H.264 → x265", "MPEG-4 → x265",
                 "Per preset", "Biggest savings", "<b>1</b> skipped", "<b>1</b> failed", "Not worth it", "ffmpeg stopped",
                 "Graphics chip", "Processor", "Time spent"):
        assert text in html, text
    assert "Estimate" not in html


def test_totals_line_and_page_agree(web):
    _, app = web
    finished("Movies/A (2001)/A.mkv", "done", "Saved", 5_000_000, 1_000_000)
    finished("Movies/B (2002)/B.mkv", "done", "Saved", 3_000_000, 2_500_000)
    finished("Movies/C (2003)/C.mkv", "skipped", "Not worth it")

    html = page(web)
    with app.app.test_request_context():
        line = app.savings_text()
    size = app.human_size(4_500_000)

    assert line.startswith("Saved " + size.replace(" ", "\u00a0"))
    assert "2 videos" in line
    tile = re.search(r"<small>Saved[^<]*</small><b>([^<]+)</b>", html)[1]
    assert tile == size
    assert re.search(r"<small>Videos shrunk</small><b>2</b>", html)
    data = figures.compute(db.history(), db.stats())
    assert sum(g["saved"] for g in data["libraries"]) == db.stats()["saved_bytes"]
    assert url_in(html, "/stats")   # the totals line links here


def url_in(html: str, path: str) -> bool:
    return f'href="{path}"' in html


def test_totals_line_links_to_the_page(web):
    client, _ = web
    html = client.get("/log").get_data(as_text=True)
    assert url_in(html, "/stats")


def test_estimate_from_the_tautulli_cache(web, monkeypatch):
    _, app = web
    monkeypatch.setattr(app.tautulli, "configured", lambda config: True)
    monkeypatch.setattr(app.tautulli, "snapshot", lambda config: (
        {"refreshed": 1}, [{"size": 10_000_000_000, "codec": "h264"}, {"size": 10_000_000_000, "codec": "hevc"}]))

    html = page(web)

    assert "Estimate" in html
    assert "About " + app.human_size(4_500_000_000) in html
    assert "2 least-watched videos" in html


def test_no_estimate_before_tautulli_has_looked(web, monkeypatch):
    _, app = web
    monkeypatch.setattr(app.tautulli, "configured", lambda config: True)
    monkeypatch.setattr(app.tautulli, "snapshot", lambda config: ({"refreshed": None}, []))

    assert "Estimate" not in page(web)


def test_no_paths_outside_the_data_folder(web, potato):
    finished("media/Movies/A (2001)/A.mkv", "done", "Saved", 4_000_000, 1_000_000)
    finished("media/Movies/B (2001)/B.mkv", "failed",
             f"Couldn’t shrink it: Map a work folder to {potato.work} (on the cache drive) first. The original was left as it is.")
    finished("media/Movies/C (2001)/C.mkv", "failed",
             f"Couldn’t shrink it: could not read {potato.root}/media/Movies/C (2001)/C.mkv. The original was left as it is.")

    html = page(web)

    for h in history():
        assert "/" not in h["name"]
        assert not h["library"].startswith("/")
        assert str(potato.root) not in (h["reason"] or "") and str(potato.work) not in (h["reason"] or "")
    assert str(potato.root) not in html
    assert str(potato.work) not in html
    assert str(potato.root.parent) not in html
