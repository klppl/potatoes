import runpy
import secrets
import threading
from types import SimpleNamespace
from urllib.parse import quote_plus
from urllib.request import OpenerDirector
from pathlib import Path
from urllib.error import URLError

import pytest


@pytest.fixture
def tv(potato, monkeypatch):
    root = potato.root
    for name in ("Small", "Film", "Pilot", "Later"):
        (root / f"{name}.mkv").write_bytes(b"x" * (10 if name == "Film" else 1))
    monkeypatch.setenv("POTATO_DEV", "1")
    import app
    import tautulli
    monkeypatch.setattr(app, "ROOT", root)
    monkeypatch.setattr(app, "DEV", True)
    monkeypatch.setattr(app, "on_read_only_mount", lambda _: False)
    monkeypatch.setattr(app, "folder_sizes", lambda _: {})
    monkeypatch.setattr(tautulli, "PAGE", 2)
    for key in app.settings.TAUTULLI:
        monkeypatch.delenv("POTATO_" + key.upper(), raising=False)
    server = runpy.run_path(str(Path(__file__).parent / "fixtures/tautulli/server.py"))["server"]()
    thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
    thread.start()
    config = dict(app.settings.TAUTULLI, tautulli_url=f"http://127.0.0.1:{server.server_port}",
                  tautulli_api_key=secrets.token_hex(), plex_paths=f"/plex={root}")
    server.key = config["tautulli_api_key"]
    server.auth = "header"
    app.db.write_settings(config)
    clock = SimpleNamespace(now=0.0, time=tautulli.time.time)
    clock.monotonic = lambda: clock.now
    clock.sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)
    monkeypatch.setattr(tautulli, "time", clock)
    try:
        yield app, config, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def scan(tv):
    app, config, _ = tv
    api = app.tautulli
    return api.Client(config).scan(api.validate(config, app.ROOT), app.ROOT, int(config["tautulli_days"]))


@pytest.mark.parametrize("auth,rejection", [("header", 401), ("query", 401), ("query", 400), ("query", 200)])
def test_authentication(tv, auth, rejection):
    app, _, server = tv
    server.auth, server.rejection = auth, rejection
    result = app.app.test_client().post("/tautulli/test")
    assert result.status_code == 200
    assert "Movies: Found" in result.json["message"] and "Series: Found" in result.json["message"]
    expected = ["header"] if auth == "query" else []
    assert server.auth_calls == expected + [auth] * len(server.calls)


def test_never_played_first(tv):
    assert [row["plays"] == 0 for row in scan(tv)] == [True, True, False, False]


def test_oldest_play_first_even_with_more_plays(tv):
    assert [row["plays"] for row in scan(tv) if row["last"]] == [4, 1]


def test_largest_first_with_same_last_play(tv):
    assert [row["title"] for row in scan(tv) if not row["last"]] == ["Film", "Small"]


def test_recently_added_cutoff(tv):
    app, config, server = tv
    server.data["movie"][0]["added_at"] = str(int(app.tautulli.time.time()) - 29 * 86400)
    assert "Small" not in [row["title"] for row in scan(tv)]
    assert not any(p.get("rating_key") == "1" for p in server.calls)
    config["tautulli_days"] = "28"
    assert "Small" in [row["title"] for row in scan(tv)]


def test_pagination(tv, monkeypatch):
    app, _, server = tv
    monkeypatch.setattr(app.tautulli, "PAGE", 1)
    scan(tv)
    assert [p["start"] for p in server.calls if p.get("section_type") == "movie"] == ["0", "1", "2", "3"]


def test_show_season_episode(tv):
    episode, = [r for r in scan(tv) if r["rel"] == "Pilot.mkv"]
    assert episode["title"] == "Series · Season 1 · Pilot"
    assert episode["codec"] == "hevc"


def test_metadata_rate_limit(tv, monkeypatch):
    app, config, _ = tv
    client = app.tautulli.Client(config)
    sent = []
    original = client.opener.open

    def record(*args, **kwargs):
        sent.append(app.tautulli.time.monotonic())
        return original(*args, **kwargs)

    monkeypatch.setattr(client.opener, "open", record)
    for key in ("1", "2", "3"):
        client.call("get_metadata", rating_key=key)
    assert sent == [0, .25, .5]


def test_refresh_caches_results(tv):
    app, config, server = tv
    client = app.app.test_client()
    assert client.post("/least-watched", data={"refresh": "1"}).status_code == 302
    app.tautulli.tick(app.ROOT, False)
    assert not app.tautulli.snapshot(config)[0]["error"]
    before = len(server.calls)
    assert b"Pilot" in client.get("/least-watched").data
    assert len(server.calls) == before


def test_prefix_boundary(tv):
    app, config, _ = tv
    pairs = app.tautulli.validate(config, app.ROOT)
    assert app.tautulli.mapped("/plex/Film.mkv", pairs)[0] == app.ROOT / "Film.mkv"
    assert not app.tautulli.mapped("/plex2/Film.mkv", pairs)[0]


def test_missing_mapping_message(tv):
    app, _, _ = tv
    response = app.app.test_client().post("/tautulli/test", data={"plex_paths": ""})
    assert "Add a mapping for /plex" in response.json["message"]


def test_mapping_rejects_escape_and_missing_folders(tv, tmp_path):
    app, config, _ = tv
    api = app.tautulli
    assert not api.mapped("/plex/../Film.mkv", api.validate(config, app.ROOT))[0]
    (app.ROOT / "link").symlink_to(tmp_path)
    for folder in (tmp_path, app.ROOT / "link", app.ROOT / "missing"):
        with pytest.raises(ValueError):
            api.mappings(f"/plex={folder}", app.ROOT)


@pytest.mark.parametrize("failure", ["down", "timeout", "bad_json", "unconfigured"])
def test_other_pages_survive(tv, monkeypatch, failure):
    app, config, server = tv
    client = app.app.test_client()
    if failure == "unconfigured":
        app.db.write_settings({"tautulli_url": "", "tautulli_api_key": ""})
    elif failure == "bad_json":
        server.bad_json = True
    else:
        def fail(self, request, timeout):
            assert 0 < timeout <= 10
            if failure == "timeout":
                raise TimeoutError
            raise URLError("unreachable")
        monkeypatch.setattr("urllib.request.OpenerDirector.open", fail)
    assert client.post("/tautulli/test").status_code == (400 if failure == "unconfigured" else 502)
    client.post("/least-watched", data={"refresh": "1"})
    app.tautulli.tick(app.ROOT, False)
    if failure == "unconfigured":
        assert not server.auth_calls
    else:
        assert app.tautulli.snapshot(config)[0]["error"]
    for url in ("/", "/log", "/least-watched"):
        assert client.get(url, follow_redirects=True).status_code == 200


def test_env_locks_fields_and_overrides_db(tv, monkeypatch):
    app, _, _ = tv
    override = secrets.token_hex()
    monkeypatch.setenv("POTATO_TAUTULLI_API_KEY", override)
    monkeypatch.setenv("POTATO_TAUTULLI_DAYS", "12")
    assert app.settings.tautulli_config()[0]["tautulli_api_key"] == override
    client = app.app.test_client()
    html = client.get("/", follow_redirects=True).text
    assert 'name="tautulli_days" value="12"' in html
    for name in ("tautulli_api_key", "tautulli_days"):
        assert "disabled" in html.split(f'name="{name}"')[1].split(">")[0]
    assert client.post("/options", data={"clear_key": "1", "tautulli_days": "1"}).json["changed"] == 0


@pytest.mark.parametrize("auth", ["header", "query"])
@pytest.mark.parametrize("source", ["env", "saved"])
def test_no_key_in_html_connection_or_logs(tv, monkeypatch, caplog, capsys, auth, source):
    app, config, server = tv
    server.auth = auth
    if source == "env":
        server.key = secrets.token_hex()
        monkeypatch.setenv("POTATO_TAUTULLI_API_KEY", server.key)
        monkeypatch.setenv("POTATO_TAUTULLI_URL", config["tautulli_url"])
    client = app.app.test_client()
    responses = [client.post("/tautulli/test")]
    assert responses[0].status_code == 200
    client.post("/least-watched", data={"refresh": "1"})
    app.tautulli.tick(app.ROOT, False)
    responses.extend(client.get(url, follow_redirects=True) for url in ("/", "/log", "/least-watched"))
    monkeypatch.setattr(app, "DEV", False)
    responses.append(client.get("/login"))
    assert all(r.status_code == 200 for r in responses)
    output = capsys.readouterr()
    for key in (config["tautulli_api_key"], server.key):
        assert key not in caplog.text + output.out + output.err
        assert all(key not in r.text for r in responses)


def test_reflected_query_url_is_hidden(tv, caplog, capsys):
    app, config, server = tv
    server.auth, server.reflect = "query", True
    server.key = config["tautulli_api_key"] + "/+"
    app.db.write_settings({"tautulli_api_key": server.key})
    response = app.app.test_client().post("/tautulli/test")
    assert response.status_code == 502
    output = capsys.readouterr()
    for secret in (server.key, quote_plus(server.key)):
        assert secret not in response.text + caplog.text + output.out + output.err


def test_urllib_exception_drops_url_and_context(tv, monkeypatch, caplog, capsys):
    app, config, server = tv
    server.auth = "query"
    client = app.tautulli.Client(config)
    original = client.opener.open

    def fail(request, timeout):
        if "apikey=" in request.full_url:
            raise URLError(request.full_url)
        return original(request, timeout=timeout)

    monkeypatch.setattr(client.opener, "open", fail)
    with pytest.raises(ValueError) as caught:
        client.call("get_library_names")
    assert client.query_auth and caught.value.__context__ is None
    output = capsys.readouterr()
    assert server.key not in str(caught.value) + caplog.text + output.out + output.err


def test_replace_and_clear_key(tv):
    app, _, _ = tv
    client = app.app.test_client()
    assert "saved" in client.get("/", follow_redirects=True).text
    assert client.post("/options", data={"tautulli_api_key": secrets.token_hex()}).json["changed"] == 1
    assert client.post("/options", data={"clear_key": "1"}).json["changed"] == 1
    assert not app.settings.tautulli_config()[0]["tautulli_api_key"]


def test_changed_url_requires_new_key(tv):
    app, _, _ = tv
    assert app.app.test_client().post("/tautulli/test", data={"tautulli_url": "http://other"}).status_code == 400


def test_options_mapping_validation(tv):
    app, _, _ = tv
    client = app.app.test_client()
    assert client.post("/options", data={"plex_paths": "/plex=/missing"}).status_code == 400
    assert client.post("/options", data={"plex_paths": "", "tautulli_days": "0"}).json["changed"] == 2


def test_auto_limit_and_no_retries_after_history_clear(tv, monkeypatch):
    app, config, _ = tv
    api = app.tautulli
    monkeypatch.setattr(app.media, "writable_folder", lambda *args: True)
    app.db.write_settings({"tautulli_auto": "1", "tautulli_limit": "2", "tautulli_preset": "av1-balanced"})
    api.tick(app.ROOT, True)
    api.tick(app.ROOT, True)
    assert {r["src"] for r in app.db.shrinks_view()} == {"Film.mkv", "Small.mkv"}
    app.db.cancel_shrinks()
    app.db.clear_shrinks()
    api.tick(app.ROOT, True)
    assert {r["src"] for r in app.db.shrinks_view()} == {"Pilot.mkv", "Later.mkv"}


def test_manual_queue_and_changed_file(tv, monkeypatch):
    app, config, _ = tv
    client = app.app.test_client()
    client.post("/least-watched", data={"refresh": "1"})
    app.tautulli.tick(app.ROOT, False)
    monkeypatch.setattr(app.media, "writable_folder", lambda *args: True)
    (app.ROOT / "Film.mkv").write_bytes(b"changed")
    preset = config["tautulli_preset"]
    result = client.post("/least-watched", data={"one": "Film.mkv", "preset": preset}, follow_redirects=True)
    assert "This file changed since the last refresh. Refresh to see it again." in result.text
    assert not app.db.shrinks_view()
    client.post("/least-watched", data={"one": "Later.mkv", "preset": preset})
    client.post("/least-watched", data={"count": "1", "preset": preset})
    assert {r["src"] for r in app.db.shrinks_view()} == {"Later.mkv", "Small.mkv"}


def test_env_key_requires_env_url_even_with_saved_url(tv, monkeypatch):
    app, config, server = tv
    monkeypatch.setenv("POTATO_TAUTULLI_API_KEY", config["tautulli_api_key"])
    client = app.app.test_client()
    html = client.get("/", follow_redirects=True).text
    assert "disabled" in html.split('name="tautulli_url"')[1].split(">")[0]
    assert "Set POTATO_TAUTULLI_URL" in html
    assert not app.settings.tautulli_config()[0]["tautulli_url"]
    assert client.post("/tautulli/test", data={"tautulli_url": config["tautulli_url"]}).status_code == 400
    assert not server.auth_calls


def test_force_refresh_only_first_section_pages_with_longer_timeout(tv, monkeypatch):
    app, _, server = tv
    original = OpenerDirector.open
    timeouts = []

    def record(self, req, timeout):
        timeouts.append(("refresh=true" in req.full_url, timeout))
        return original(self, req, timeout=timeout)

    monkeypatch.setattr(OpenerDirector, "open", record)
    scan(tv)
    assert [(p["section_type"], p["start"]) for p in server.calls if p.get("refresh")] == [
        ("movie", "0"), ("show", "0")]
    assert all(t > 10 if refresh else t <= 10 for refresh, t in timeouts)


@pytest.mark.parametrize("kind", ["season", "episode"])
def test_failed_show_or_season_keeps_movies(tv, monkeypatch, kind):
    app, _, _ = tv
    original = app.tautulli.Client.call

    def fail(self, cmd, **params):
        if params.get("section_type") == kind:
            raise ValueError(app.tautulli.DOWN)
        return original(self, cmd, **params)

    monkeypatch.setattr(app.tautulli.Client, "call", fail)
    client = app.app.test_client()
    client.post("/least-watched", data={"refresh": "1"})
    app.tautulli.tick(app.ROOT, False)
    html = client.get("/least-watched").text
    assert "Film.mkv" in html and "Pilot.mkv" not in html
    assert "Skipped 1" in html


def test_page_cap_does_not_limit_queue_candidates(tv, monkeypatch):
    app, config, _ = tv
    rows = scan(tv)
    items = [dict(rows[0], rel=f"missing-{i}.mkv") for i in range(200)] + rows
    monkeypatch.setattr(app.tautulli, "snapshot", lambda _: ({"refreshed": 100}, items))
    monkeypatch.setattr(app.media, "writable_folder", lambda *args: True)
    client = app.app.test_client()
    html = client.get("/least-watched").text
    assert html.count("<article>") == 200 and "Showing the first 200 of 204" in html
    client.post("/least-watched", data={"count": 1, "preset": config["tautulli_preset"]})
    assert app.db.shrinks_view()[0]["src"] == "Film.mkv"


@pytest.mark.parametrize("name,value,expected", [
    ("PLEX_PATHS", "/plex=/nowhere", "Choose an existing folder"),
    ("TAUTULLI_DAYS", "-1", "Use 0 to 36500"),
    ("TAUTULLI_URL", "bogus", "Use a Tautulli URL"),
])
def test_config_errors_cached_and_logged(tv, monkeypatch, capsys, name, value, expected):
    app, config, _ = tv
    monkeypatch.setenv("POTATO_" + name, value)
    app.app.test_client().post("/least-watched", data={"refresh": "1"})
    app.tautulli.tick(app.ROOT, False)
    assert expected in app.tautulli.snapshot(config)[0]["error"]
    output = capsys.readouterr().out
    assert expected in output and config["tautulli_api_key"] not in output


@pytest.mark.parametrize("codec,preset,height,queued", [
    ("hevc", "x265-balanced", 1080, False), ("av1", "av1-balanced", 1080, False),
    ("h265", "x265-720p", 720, False), ("hevc", "x265-720p", 1080, True),
])
def test_auto_skips_target_codec_unless_downscaling(tv, monkeypatch, codec, preset, height, queued):
    app, _, server = tv
    server.data["get_metadata"]["2"]["media_info"][0].update(video_codec=codec, height=str(height))
    monkeypatch.setattr(app.media, "writable_folder", lambda *args: True)
    app.db.write_settings({"tautulli_auto": "1", "tautulli_preset": preset})
    app.tautulli.tick(app.ROOT, True)
    assert ("Film.mkv" in {r["src"] for r in app.db.shrinks_view()}) == queued


def test_recovery_records_finished_output(potato):
    import worker
    output = potato.root / "new.mkv"
    output.write_bytes(b"new")
    (potato.root / "original.old").write_bytes(b"original")
    job = potato.queue("original.avi")
    with worker.db.connect() as conn:
        conn.execute("UPDATE shrinks SET status='running', old='original.old', dest='new.mkv' WHERE id=?", (job,))
    worker.recover_shrinks()
    with worker.db.connect() as conn:
        rows = conn.execute("SELECT * FROM tautulli_attempts").fetchall()
    assert [tuple(row) for row in rows] == [(output.name, 3, output.stat().st_mtime_ns)]


def test_local_startup_registers_routes(tv, monkeypatch):
    app, _, _ = tv
    routes = []
    monkeypatch.setattr(app.Flask, "run", lambda self, **kwargs: routes.extend(self.view_functions))
    runpy.run_path(app.__file__, run_name="__main__")
    assert {"least_watched", "test_connection"} <= set(routes)


def test_blank_mapping_rows_ignored(tv):
    app, config, _ = tv
    assert app.tautulli.mappings("=;" + config["plex_paths"] + "; = ", app.ROOT) == {
        Path("/plex"): app.ROOT}


def test_windows_mapping_error(tv):
    app, _, _ = tv
    with pytest.raises(ValueError, match="Windows"):
        app.tautulli.mappings(f"D:\\Movies={app.ROOT}", app.ROOT)


def test_tautulli_option_change_logs(tv, capsys):
    app, config, _ = tv
    client = app.app.test_client()
    key = secrets.token_hex()
    client.post("/options", data={"tautulli_days": "12", "tautulli_api_key": key})
    client.post("/options", data={"clear_key": "1"})
    output = capsys.readouterr().out
    assert "option changed: Tautulli days" in output
    assert "key changed" in output and "key cleared" in output
    assert key not in output and config["tautulli_api_key"] not in output


def test_mixed_samples_and_unique_active_libraries(tv):
    app, _, server = tv
    server.mixed()
    response = app.app.test_client().post("/tautulli/test")
    lines = response.json["message"].splitlines()
    assert [line.split(":")[0] for line in lines] == ["Movies", "Empty", "Anime", "Series"]
    assert f"Found {app.ROOT}/Film.mkv." in lines[0]
    assert "(/RemoteA/Movies, /RemoteB/Movies)" in lines[0] and "Add a mapping" not in lines[0]
    assert "No videos yet." in lines[1]
    assert "Add a mapping for /RemoteB/Anime." in lines[2]
    assert "Pilot.mkv" in lines[3]


def test_sample_search_limited_to_one_page(tv):
    app, _, server = tv
    server.mixed()
    server.data["sections"]["1"] = server.data["sections"]["1"][:1] * 30
    app.app.test_client().post("/tautulli/test")
    assert len([p for p in server.calls if p.get("rating_key") == "11"]) == 25
    assert len([p for p in server.calls if p.get("section_id") == "1"]) == 1


def test_slow_library_keeps_prior_and_later_samples(tv, monkeypatch):
    app, _, server = tv
    server.mixed()
    server.delay = .15
    # Shorten just the socket wait for the sleeping library, keeping the real HTTP exchange.
    original = OpenerDirector.open

    def shorten(self, req, timeout):
        if "section_id=4" in req.full_url:
            assert 9 <= timeout <= 10
            timeout = .05
        return original(self, req, timeout=timeout)

    monkeypatch.setattr(OpenerDirector, "open", shorten)
    response = app.app.test_client().post("/tautulli/test")
    assert response.status_code == 200
    message = response.json["message"]
    assert "Empty: Tautulli took too long to list this library." in message
    assert "Film.mkv" in message and "Pilot.mkv" in message


def test_unmapped_files_counted_and_never_queued(tv, monkeypatch):
    app, config, server = tv
    server.mixed()
    monkeypatch.setattr(app.media, "writable_folder", lambda *args: True)
    client = app.app.test_client()
    client.post("/least-watched", data={"refresh": "1"})
    app.tautulli.tick(app.ROOT, False)
    state, items = app.tautulli.snapshot(config)
    assert not state["error"] and state["unmapped"] == 4
    assert "Skipped 4 files" in client.get("/least-watched").text
    client.post("/least-watched", data={"count": 10, "preset": config["tautulli_preset"]})
    assert {r["src"] for r in app.db.shrinks_view()} == {"Film.mkv", "Pilot.mkv"}


@pytest.mark.parametrize("failure", [401, 403, 200, "timeout", "refused", "dns"])
def test_known_errors_in_test_and_scan(tv, failure, monkeypatch, capsys):
    import socket
    app, config, server = tv
    if isinstance(failure, int):
        server.key = secrets.token_hex()
        server.rejection = failure
        server.error = "Invalid apikey"
        expected = "Tautulli refused the API key."
    else:
        def fail(*args, **kwargs):
            raise URLError({"timeout": TimeoutError(), "refused": ConnectionRefusedError(),
                            "dns": socket.gaierror()}[failure])

        monkeypatch.setattr(OpenerDirector, "open", fail)
        expected = ("Tautulli took too long to answer." if failure == "timeout"
                    else f"Couldn't reach Tautulli at {config['tautulli_url']}.")
    client = app.app.test_client()
    result = client.post("/tautulli/test")
    assert result.json["error"] == expected
    client.post("/least-watched", data={"refresh": "1"})
    app.tautulli.tick(app.ROOT, False)
    assert app.tautulli.snapshot(config)[0]["error"] == expected
    assert config["tautulli_api_key"] not in result.text + capsys.readouterr().out


def test_overall_deadline_preserves_earlier_results(tv, monkeypatch):
    app, _, server = tv
    server.mixed()
    monkeypatch.setattr(app.tautulli, "TEST_SECONDS", 1.1)
    result = app.app.test_client().post("/tautulli/test")
    assert result.status_code == 200
    assert "Film.mkv" in result.json["message"]
    assert "Series: Tautulli took too long to list this library." in result.json["message"]
    assert not any(call.get("section_id") == "2" for call in server.calls)


def test_scan_reports_partial_metadata_timeout(tv, monkeypatch):
    app, config, _ = tv
    original = OpenerDirector.open

    def fail_one(self, req, timeout):
        if "cmd=get_metadata&rating_key=1" in req.full_url:
            raise TimeoutError
        return original(self, req, timeout=timeout)

    monkeypatch.setattr(OpenerDirector, "open", fail_one)
    client = app.app.test_client()
    client.post("/least-watched", data={"refresh": "1"})
    app.tautulli.tick(app.ROOT, False)
    html = client.get("/least-watched").text
    assert "Film.mkv" in html and "Tautulli took too long to answer." in html
