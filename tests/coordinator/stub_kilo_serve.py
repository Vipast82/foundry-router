"""A stand-in for the kilo program, for kilo-delete-try: `--version`, `db path`, `debug paths`, and `serve` with the few
calls it uses, on the database that KILO_DB names. The first argument is a file with what the test wants of it (its own
environment is what kilo-delete-try gives it, and nothing of a test is in that). STUB_MODE says how it behaves: clean (every row of a session goes), keeps (the
change table keeps its rows), vacuum (clean, and the file is made smaller), elsewhere (it says the
copy and works on STUB_DB), other (it says STUB_DB), folder (its config folder is another one), silent (it does not answer),
refuses, dead. Each start is noted in STUB_STARTS."""
import base64
import json
import os
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

with open(sys.argv.pop(1), encoding="utf-8") as f:
    STUB = json.load(f)
MODE = STUB["STUB_MODE"]
with open(STUB["STUB_STARTS"], "a", encoding="utf-8") as f:
    f.write(" ".join(sys.argv[1:3]) + "\n")
if sys.argv[1:3] == ["db", "path"]:
    print(STUB["STUB_DB"] if MODE == "other" else os.environ["KILO_DB"]) if MODE != "silent" else None
    sys.exit(0)
if sys.argv[1:3] == ["debug", "paths"]:
    for k in ("data", "config", "state", "cache"):
        print(k.ljust(10), os.path.join(os.path.dirname(STUB["STUB_DB"]) if (MODE, k) == ("folder", "config")
                                        else os.environ[f"XDG_{k.upper()}_HOME"], "kilo"))
    sys.exit(0)
if "--version" in sys.argv:
    print("7.8.8-stand-in")
    sys.exit(0)
if MODE == "dead":
    print("cannot open the database, password " + os.environ["KILO_SERVER_PASSWORD"])
    sys.exit(3)
DB = STUB["STUB_DB"] if MODE == "elsewhere" else os.environ["KILO_DB"]
con = sqlite3.connect(DB, isolation_level=None)
with open(STUB["STUB_SAW"], "w", encoding="utf-8") as f:       # what this program was given
    private = [con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("credential", "session_share")]
    json.dump({"names": sorted(os.environ), "folders": {k: v for k, v in os.environ.items() if k == "HOME" or k == "USERPROFILE" or k.startswith("XDG_")}, "cwd": os.getcwd(), "private": private, "pid": os.getpid()}, f)


class H(BaseHTTPRequestHandler):
    def _say(self, code, d):
        b = json.dumps(d).encode()
        self.send_response(code)
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _ok(self):
        want = "Basic " + base64.b64encode(("kilo:" + os.environ["KILO_SERVER_PASSWORD"]).encode()).decode()
        if self.headers["authorization"] == want:
            return True
        self._say(401, {})
        return False

    def do_GET(self):
        if not self._ok():
            return
        if self.path == "/config":
            return self._say(200, {})
        r = con.execute("SELECT id, title FROM session WHERE id=?", (self.path.split("/")[-1],)).fetchone()
        self._say(200, {"id": r[0], "title": r[1]}) if r else self._say(404, {})

    def do_DELETE(self):
        if not self._ok():
            return
        if MODE == "refuses":
            return self._say(500, {})
        todo = [self.path.split("/")[-1]]
        while todo:
            i = todo.pop()
            todo += [r[0] for r in con.execute("SELECT id FROM session WHERE parent_id=?", (i,))]
            con.execute("DELETE FROM part WHERE session_id=?", (i,))
            con.execute("DELETE FROM message WHERE session_id=?", (i,))
            if MODE != "keeps":
                con.execute("DELETE FROM event WHERE aggregate_id=?", (i,))
            con.execute("DELETE FROM session WHERE id=?", (i,))
        if MODE == "vacuum":
            con.execute("VACUUM")
        self._say(200, True)

    def log_message(self, *a):
        pass


HTTPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])), H).serve_forever()
