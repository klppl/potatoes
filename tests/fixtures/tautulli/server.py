"""Small fake Tautulli for manual container checks and pytest."""
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

DATA = json.loads(Path(__file__).with_name("library.json").read_text())


def mixed():
    extra = json.loads(Path(__file__).with_name("mixed.json").read_text())
    DATA["get_library_names"] = extra["get_library_names"]
    DATA["sections"] = extra["sections"]
    DATA["get_metadata"].update(extra["get_metadata"])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        params = dict(parse_qsl(urlsplit(self.path).query))
        header = self.headers.get("X-Api-Key")
        query = params.pop("apikey", None)
        mode = "header" if header else "query"
        self.server.auth_calls.append(mode)
        if (mode != self.server.auth or bool(header) == bool(query)
                or self.server.key and self.server.key != (header or query)):
            self.send_response(self.server.rejection)
            self.end_headers()
            self.wfile.write(json.dumps(dict(response=dict(result="error", message=self.server.error))).encode())
            return
        if self.server.bad_json:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"bad json")
            return
        self.server.calls.append(params)
        cmd = params["cmd"]
        key = params.get("rating_key")
        if cmd == "get_library_media_info":
            kind = params["section_type"]
            assert key == {"season": "5", "episode": "6"}.get(kind)
            start = int(params["start"])
            if params["section_id"] == "4" and self.server.delay:
                time.sleep(self.server.delay)
            rows = DATA.get("sections", {}).get(params["section_id"], DATA[kind])
            data = dict(recordsFiltered=len(rows), data=rows[start:start + int(params["length"])])
        elif cmd == "get_metadata":
            data = DATA[cmd][key]
        else:
            data = DATA[cmd]
        if self.server.reflect:
            data = [{"section_name": self.path, "section_type": "artist"}]
        self.send_response(200)
        self.end_headers()
        try:
            self.wfile.write(json.dumps(dict(response=dict(result="success", data=data))).encode())
        except (BrokenPipeError, ConnectionResetError):
            pass  # The slow test deliberately times out.


def server(host="127.0.0.1", port=0):
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.calls = []
    httpd.auth = os.getenv("FAKE_AUTH", "header")
    httpd.key = None
    httpd.auth_calls = []
    httpd.rejection = 401
    httpd.error = "Parameter apikey is required"
    httpd.delay = 0
    httpd.mixed = mixed
    httpd.bad_json = httpd.reflect = False
    httpd.data = DATA
    return httpd


if __name__ == "__main__":
    fake = server("", 18385)
    if os.getenv("FAKE_MIXED"):
        fake.mixed()
    fake.delay = float(os.getenv("FAKE_DELAY", "0"))
    fake.serve_forever()
