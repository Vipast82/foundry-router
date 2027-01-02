"""v0.181.435: the Foundry Client reads Claude Code's session files for the training data, in small
steps, when it is switched on (foundry_client/claude_sessions.py). Made-up files and a made-up router."""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from foundry_client import claude_sessions as CS
from foundry_client import config, secrets
from foundry_client.manager import Manager

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "foundry_client" / "static" / "client.html"


def _cfg(tmp_path, **kw):
    c = config.merge_settings(config.DEFAULTS, {"client": {"state_dir": str(tmp_path / "state")}, "workspace": {"deploy": ""},
                                      "claude_sessions": {"folder": str(tmp_path / "logs"), **kw}})
    os.makedirs(tmp_path / "state", exist_ok=True)
    return c


@pytest.fixture()
def stored(monkeypatch):
    from foundry_platform import keys as KEYS
    for k in [k for k in os.environ if KEYS.is_key(k)]:          # of the machine the test runs on
        monkeypatch.delenv(k)
    monkeypatch.setattr(KEYS, "_HELD", {})
    have = {"FOUNDRY_COORDINATOR_KEY": "the-key", "KILO_SERVER_PASSWORD": "example-Kilo1"}
    monkeypatch.setattr(secrets, "env_for", lambda names: {n: have[n] for n in names if n in have})
    return have


@pytest.fixture()
def router():
    """What the reader says to a router, kept."""
    got = {"held": "", "events": [], "keys": set()}

    class H(BaseHTTPRequestHandler):
        def _say(self, d):
            b = json.dumps(d).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            got["keys"].add(self.headers.get("authorization"))
            self._say({"cursor": "", "held": got["held"]})

        def do_POST(self):
            got["events"] += json.loads(self.rfile.read(int(self.headers["content-length"])))["events"]
            self._say({"accepted": 1})

        def log_message(self, *a):
            pass
    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    got["url"] = f"http://127.0.0.1:{s.server_port}"
    yield got
    s.shutdown()
    s.server_close()


def _session(tmp_path):
    p = tmp_path / "logs" / "a" / "s1.jsonl"
    p.parent.mkdir(parents=True)
    rows = [{"type": "user", "uuid": "1", "sessionId": "s1", "cwd": "/nowhere/shop", "timestamp":
             "2026-12-01T10:00:00Z", "message": {"role": "user", "content": "say example-Kilo1"}},
            {"type": "assistant", "uuid": "2", "parentUuid": "1", "sessionId": "s1", "timestamp":
             "2026-12-01T10:00:01Z", "message": {"role": "assistant", "id": "m", "model": "claude-a",
                                                 "content": [{"type": "text", "text": "no"}]}}]
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    os.utime(p, (time.time() - 3 * 86400,) * 2)


def test_off_as_delivered_and_checked(tmp_path):
    d = config.DEFAULTS["claude_sessions"]
    assert d["enabled"] is False and CS.validate(d) == []
    for k, v in (("enabled", 1), ("minutes", 0), ("mb", True), ("every_hours", "6"), ("quiet_hours", 0),
                 ("folder", None), ("key", "a\nb")):
        assert CS.validate({**d, k: v}), k
        cfg = config.merge_settings(config.DEFAULTS, {"claude_sessions": {k: v}})
        assert any("claude_sessions." + k in e for e in config.validate(cfg)), k
    started = []
    c = CS.ClaudeSessions(lambda: _cfg(tmp_path), threading.Event(), popen=lambda *a, **k: started.append(a))
    c.next = 0
    assert c.maybe_start() is False and started == [] and c.thread is None


def test_every_setting_has_its_control():
    s = PAGE.read_text(encoding="utf-8")
    for k in config.DEFAULTS["claude_sessions"]:
        assert f'"claude_sessions.{k}"' in s, k


def test_the_client_asks_for_it_every_time_round():
    import inspect
    src = inspect.getsource(Manager)
    assert "self.claude_sessions.maybe_start()" in src and "ClaudeSessions(lambda: self.cfg, self.stop_evt" in src


def test_a_step_reads_and_sends_with_the_stored_key(tmp_path, router, stored):
    _session(tmp_path)
    cfg = _cfg(tmp_path, enabled=True)
    cfg["client"]["backend_url"] = router["url"]
    said, now = [], [1000.0]
    c = CS.ClaudeSessions(lambda: cfg, threading.Event(), clock=lambda: now[0], event=lambda k, t: said.append(t))
    assert c.maybe_start() is False                              # not right after a start
    now[0] += CS.FIRST_S
    assert c.maybe_start() is True and c.maybe_start() is False
    c.thread.join(60)
    assert said == ["Claude Code sessions: 1 file(s) read, 1 record(s) sent"]
    (e,) = router["events"]
    assert "example-Kilo1" not in json.dumps(e) and e["facts"]["content"] == "no"
    assert router["keys"] == {"Bearer the-key"}
    assert list(json.loads((tmp_path / "state" / "claude-sessions.json").read_text())["files"]) == ["a/s1.jsonl"]
    now[0] += 3600
    assert c.maybe_start() is False                              # the next step comes after every_hours
    c.once()
    assert len(router["events"]) == 1 and len(said) == 1         # nothing new: nothing said
    router["held"] = "the disk is full"
    (tmp_path / "state" / "claude-sessions.json").unlink()
    c.once()
    c.once()
    assert len(router["events"]) == 1 and len(said) == 2 and said[1].endswith("stopped: the disk is full")


class Slow:
    """A reader that never ends by itself."""
    pid = 0

    def __init__(self, argv, **kw):
        self.argv, self.kw, self.over = argv, kw, threading.Event()
        self.stdin, self.stdout, self.given = self, self, b""

    def write(self, b):
        self.given += b

    def close(self):
        pass

    def read(self, n):
        self.over.wait(20)
        return b""

    def poll(self):
        return 1 if self.over.is_set() else None


def test_switched_off_it_ends_and_no_secret_is_in_the_command(tmp_path, stored, monkeypatch):
    made = []
    cfg = _cfg(tmp_path, enabled=True)
    monkeypatch.setenv("FOUNDRY_COORDINATOR_KEY", "the-key")
    monkeypatch.setattr(CS._plat, "kill_tree", lambda p, *a, **k: p.over.set())
    c = CS.ClaudeSessions(lambda: cfg, threading.Event(), popen=lambda *a, **k: made.append(Slow(*a, **k)) or made[-1])
    t = threading.Thread(target=c.once)
    t.start()
    end = time.time() + 10
    while time.time() < end and not (made and made[0].given):
        time.sleep(0.02)
    assert t.is_alive()
    cfg["claude_sessions"]["enabled"] = False
    t.join(15)
    p = made[0]
    assert not t.is_alive() and p.over.is_set()
    assert "the-key" not in " ".join(p.argv) and "FOUNDRY_COORDINATOR_KEY" not in p.kw["env"]
    assert json.loads(p.given) == {"key": "the-key", "secrets": ["example-Kilo1", "the-key"]}


def test_the_keys_it_was_started_with_are_taken_out_too(tmp_path, router, stored, monkeypatch):
    """The reader's environment is without them, so it has to be told what they are."""
    from foundry_platform import keys as KEYS
    given, kept = "plain words of" + " a key", "other words of" + " a key"
    monkeypatch.setenv("FOUNDRY_MCP_TOKEN", given)
    monkeypatch.setattr(KEYS, "_HELD", {"FOUNDRY_SESSION_KEY": kept})
    _session(tmp_path)
    p = tmp_path / "logs" / "a" / "s1.jsonl"
    p.write_text(p.read_text(encoding="utf-8").replace("say exam", f"{given}, {kept}, exam"), encoding="utf-8")
    os.utime(p, (time.time() - 3 * 86400,) * 2)
    cfg = _cfg(tmp_path, enabled=True)
    cfg["client"]["backend_url"] = router["url"]
    got = CS.ClaudeSessions(lambda: cfg, threading.Event()).once()
    assert got["records"] == 1
    said = json.dumps(router["events"])
    assert "a key" not in said and "Kilo1" not in said and said.count("[REDACTED:known-secret]") == 3


def test_without_its_stored_secrets_it_does_not_start(tmp_path, monkeypatch):
    def broken(names):
        raise secrets.SecretsUnreadable("no")
    monkeypatch.setattr(secrets, "env_for", broken)
    said, started = [], []
    c = CS.ClaudeSessions(lambda: _cfg(tmp_path, enabled=True), threading.Event(), event=lambda k, t: said.append(t),
                          popen=lambda *a, **k: started.append(a))
    assert c.once()["held"] and started == [] and "stored secrets cannot be read" in said[0]


def test_a_broken_file_of_secrets_is_not_taken_for_an_empty_one(tmp_path, monkeypatch):
    path = tmp_path / "secrets.json"
    monkeypatch.setitem(secrets._mode, "store", "file")
    monkeypatch.setitem(secrets._mode, "file", str(path))
    monkeypatch.setenv("FOUNDRY_CLIENT_SECRET_FOUNDRY_COORDINATOR_KEY", "example-key")
    secrets.must_read()                                              # none there is none stored
    path.write_text("{broken", encoding="utf-8")
    started = []
    c = CS.ClaudeSessions(lambda: _cfg(tmp_path, enabled=True), threading.Event(), event=lambda k, t: None,
                          popen=lambda *a, **k: started.append(a))
    assert "cannot be read" in c.once()["held"] and started == []


def test_what_stays_here_is_said():
    assert CS.said({"files": 2, "records": 1, "errors": ["KeyError"], "counts": {"not_cleaned": 1, "failed": 3}}) == \
        "Claude Code sessions: 2 file(s) read, 1 record(s) sent, 1 record(s) stay on this PC: they could not be " \
        "cleaned, 3 file(s) could not be read (KeyError)"


def _answers(tmp_path, got):
    """What the events say when the reader ends with this answer."""
    import io
    said = []

    class P:
        pid = 0

        def __init__(self, *a, **k):
            self.stdin, self.stdout = io.BytesIO(), io.BytesIO(json.dumps(got).encode() + b"\n")

        def poll(self):
            return 0
    c = CS.ClaudeSessions(lambda: _cfg(tmp_path, enabled=True), threading.Event(), event=lambda k, t: said.append(t),
                          popen=P)
    c.once()
    return said


@pytest.mark.parametrize("counts,want", [
    ({"not_read": 2}, "2 could not be opened"), ({"failed": 1}, "1 file(s) could not be read"),
    ({"refused": 3}, "3 not taken by the router"), ({"not_cleaned": 1}, "stay on this PC")])
def test_a_step_that_read_no_file_still_says_what_went_wrong(tmp_path, stored, counts, want):
    said, = _answers(tmp_path, {"files": 0, "records": 0, "held": "", "passed": 4, "counts": counts})
    assert want in said and "4 passed over" in said


def test_a_step_with_nothing_to_do_is_silent(tmp_path, stored):
    assert _answers(tmp_path, {"files": 0, "records": 0, "held": "", "passed": 4, "counts": {}}) == []


def test_an_installed_client_without_the_checkout_says_so(tmp_path, monkeypatch):
    from foundry_client import components
    monkeypatch.setattr(components, "frozen", lambda: True)
    monkeypatch.setattr(components, "manager_python", lambda cfg: None)
    said = []
    c = CS.ClaudeSessions(lambda: _cfg(tmp_path, enabled=True), threading.Event(), event=lambda k, t: said.append(t))
    assert c.once() == {} and "needs the release checkout" in said[0]
