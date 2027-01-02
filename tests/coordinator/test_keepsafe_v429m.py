"""A PC's part of the router's nightly backup (keepsafe.py), against a small router of its own over real HTTP."""
import gzip
import hashlib
import io
import json
import shutil
import sqlite3
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from foundry_coordinator import keepsafe as K
from foundry_coordinator.adapters.foundry import FoundryClient
from foundry_coordinator.store import Store


@pytest.fixture()
def router():
    got = SimpleNamespace(due=True, code=200, asked=[], files=[], heads=[], gate=None, more={})

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["content-length"]))
            out, code = {"error": {"message": "no such route"}}, 404
            if self.path.endswith("/want") and got.code != 404:
                got.asked.append(json.loads(raw))
                out, code = {"due": got.due, "why": "", **got.more}, 200
            elif self.path.endswith("/upload"):
                if got.gate:
                    got.gate.wait(20)
                got.heads.append(dict(self.headers))
                got.files.append(raw)
                out, code = {"ok": True, "name": "coordinator-000001"}, got.code
                if code != 200:
                    out = {"error": {"message": "the router's disk is too full", "code": "no_room"}}
            b = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("content-length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    got.url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield got
    srv.shutdown()
    srv.server_close()


@pytest.fixture()
def coord(tmp_path, router):
    store = Store(str(tmp_path / "state" / "coordinator.sqlite"))
    c = SimpleNamespace(store=store, state_dir=str(tmp_path / "state"), now=1000.0, said=[],
                        projects={"game": SimpleNamespace(foundry=FoundryClient(router.url, "the-key"))})
    c.keep = K.KeepSafe(c, log=c.said.append, clock=lambda: c.now, name="desk")
    yield c
    store.conn.close()


def _hour(c, n=1):
    c.now += n * K.EVERY_S
    c.keep.poll()
    if c.keep.thread:
        c.keep.thread.join(30)


def _tmp(c):
    return K.Path(c.state_dir) / "backup-tmp"


def test_it_asks_and_sends_nothing_while_the_router_wants_nothing(coord, router):
    router.due = False
    coord.keep.poll()
    assert not router.asked                                   # not in the first minutes after a start
    _hour(coord)
    coord.keep.poll()                                         # and not with every tick
    assert len(router.asked) == 1 and not router.files and not _tmp(coord).exists() and coord.said == []
    router.code = 404                                         # a router from before
    _hour(coord)
    assert coord.said == [] and coord.keep.said == ""


def test_the_database_arrives_whole_while_the_coordinator_writes_on(coord, router):
    coord.store.set_meta("before", "1")
    stop = threading.Event()

    def write():
        n = 0
        while not stop.is_set():
            coord.store.set_meta("n", str(n))
            n += 1
            time.sleep(0.002)
    t = threading.Thread(target=write)
    t.start()
    try:
        _hour(coord)
    finally:
        stop.set()
        t.join()
    assert coord.said and "went to the router" in coord.said[-1], coord.said
    [raw], [head] = router.files, router.heads
    head = {k.lower(): v for k, v in head.items()}
    assert head["x-foundry-sha256"] == hashlib.sha256(raw).hexdigest() and head["authorization"] == "Bearer the-key"
    assert head["x-foundry-machine"] == coord.store.meta(K.MACHINE) == router.asked[0]["machine"]
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(raw))) as tar:
        assert tar.getnames() == ["pc/coordinator.sqlite", "manifest.json"]
        db = tar.extractfile("pc/coordinator.sqlite").read()
    assert len(db) == int(head["x-foundry-unpacked"])
    p = K.Path(coord.state_dir) / "opened.sqlite"
    p.write_bytes(db)
    c = sqlite3.connect(p)
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert c.execute("SELECT value FROM meta WHERE key='before'").fetchone()[0] == "1"
    c.close()
    assert not _tmp(coord).exists()


def test_a_damaged_database_goes_all_the_same_and_says_so(coord, router, monkeypatch):
    from foundry_router import backup as B
    real = B.copy_live
    monkeypatch.setattr(B, "copy_live", lambda *a: (real(*a)[0], "row 3 missing from index \u00fc\r\nx: y"))
    _hour(coord)
    [head] = router.heads
    head = {k.lower(): v for k, v in head.items()}
    assert head["x-foundry-damaged"] == "row 3 missing from index ???x: y" and len(router.files) == 1
    assert 0 < int(head["x-foundry-used"]) <= int(head["x-foundry-unpacked"])
    assert any("is damaged: row 3" in x for x in coord.said)


def test_a_failure_is_said_once_tried_again_and_told_to_the_router(coord, router, monkeypatch):
    router.code = 507
    _hour(coord)
    _hour(coord)
    assert router.asked[1]["said"].startswith("the router answered 507: the router's disk is too full")
    assert len(coord.said) == 1 and "too full" in coord.said[0] and "the-key" not in coord.said[0]
    assert "too full" in router.asked[1]["said"] and not _tmp(coord).exists()
    router.code = 200
    real = shutil.disk_usage
    with monkeypatch.context() as m:
        m.setattr(shutil, "disk_usage", lambda p: real(p)._replace(free=K.SPARE + 5))
        n = len(router.files)
        _hour(coord)
        assert len(router.files) == n and "this PC's disk is too full" in coord.keep.said and not _tmp(coord).exists()
    _hour(coord)
    assert coord.keep.said == "" and "went to the router" in coord.said[-1]
    _hour(coord)
    assert router.asked[-1]["said"] == ""


def test_a_slow_router_holds_up_no_tick_and_leftovers_go(coord, router):
    _tmp(coord).mkdir(parents=True)
    (_tmp(coord) / "packed").write_bytes(b"of a run that was cut off")
    router.gate = threading.Event()
    coord.now += K.EVERY_S
    coord.keep.poll()
    t0 = time.monotonic()
    for _ in range(50):
        coord.now += K.EVERY_S
        coord.keep.poll()                                     # one at a time
    assert time.monotonic() - t0 < 2
    router.gate.set()
    coord.keep.thread.join(30)
    assert len(router.files) == 1 and len(router.asked) == 1 and not _tmp(coord).exists()


def test_the_running_coordinator_has_it():
    import inspect

    from foundry_coordinator import cli
    assert "KeepSafe(c, log=c.log).poll" in inspect.getsource(cli)


def test_a_second_pc_on_the_same_key_says_what_to_do(coord, router):
    router.due, router.more = False, {"why": "other_pc", "text": "each PC needs a key of its own"}
    _hour(coord)
    _hour(coord)
    assert len(coord.said) == 1 and "a key of its own" in coord.said[0] and not router.files


def test_what_a_cut_off_run_left_goes_at_the_start(coord, router):
    """Also when the router never asks for one again."""
    router.due = False
    _tmp(coord).mkdir(parents=True)
    (_tmp(coord) / "coordinator.sqlite").write_bytes(b"x")
    coord.keep.poll()
    assert not _tmp(coord).exists() and not router.asked
