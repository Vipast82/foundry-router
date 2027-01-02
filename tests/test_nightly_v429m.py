"""The nightly backups of the router (nightly.py): through the page's routes, onto a folder and onto a stand-in
for a share that drops, hangs, is full and refuses to replace a file (tests/stub_share.py)."""
import hashlib
import io
import json
import shutil
import sqlite3
import sys
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_router import backup as B
from foundry_router import nightly as N
from tests.stub_share import Share

PW = "correct horse battery staple"
STORE = "the passphrase of the store"
A = "/admin/api/backup/nightly"
DAY = 86400


@pytest.fixture()
def app(tmp_path):
    """As it is installed: the data and the settings in a folder each, and a target (tmp_path / "disk") in neither.
    The suite's own fixture has its database in tmp_path itself, where every folder beside it is in the data folder."""
    from foundry_router import agent_guard
    from foundry_router.main import create_app
    from tests.conftest import TEST_CONFIG
    for d in ("router", "settings"):
        (tmp_path / d).mkdir()
    (tmp_path / "settings" / "config.yaml").write_text(TEST_CONFIG, encoding="utf-8")
    yield create_app(config_path=tmp_path / "settings" / "config.yaml", database_path=tmp_path / "router" / "foundry.sqlite")
    agent_guard.install(None)


@pytest.fixture()
def svc(app):
    s = app.state.services
    s.secret_store.initialize(STORE)
    yield s
    N.SMB_LIB = None


def _set(client, **kw):
    r = client.post(A + "/settings", json=kw)
    assert r.status_code == 200, r.text


def _ready(client, where):
    where.mkdir(exist_ok=True)
    _set(client, target_dir=str(where))
    r = client.post(A + "/password", json={"password": PW, "again": PW})
    assert r.status_code == 200, r.text
    r = client.post(A + "/target", json={"do": "use"})
    assert r.status_code == 200, r.text
    _set(client, enabled=True)


def _share(client, svc, tmp_path, **kw):
    share = N.SMB_LIB = Share(tmp_path / "nas", **kw)
    (tmp_path / "nas" / "vault").mkdir()
    _set(client, target_type="smb", smb_server="nas.example.com", smb_share="vault", smb_path="foundry", smb_user="keeper")
    assert client.post(A + "/password", json={"share_password": "example-share-1"}).status_code == 200
    assert client.post(A + "/password", json={"password": PW, "again": PW}).status_code == 200
    r = client.post(A + "/target", json={"do": "use"})
    assert r.status_code == 200, r.text
    _set(client, enabled=True)
    return share


def _run(svc, job="night", **kw):
    N.start(svc, job, wait=True, **kw)
    return N.state(svc)["last" if job == "night" else "last_" + job]


def _older(svc, days):
    """All there is was made `days` days earlier."""
    def go(s):
        for r in s["files"].values():
            r["created"] -= days * DAY
        s["since"] = s.get("since", time.time()) - days * DAY
    N.change(svc, go)


def _there(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def _opens(path):
    with open(path, "rb") as f:
        return B.probe(f, path.stat().st_size, PW)


def _alerts(svc):
    return {r["dedupe_key"]: dict(r) for r in svc.control.db.query(
        "SELECT * FROM cc_alerts WHERE kind='backup' AND status IN ('new','acknowledged')")}


# -- as delivered ---------------------------------------------------------------------------------

def test_off_as_delivered_and_nothing_happens(client, app):
    svc = app.state.services
    data = B._paths(svc)[0]
    before = sorted(p.name for p in data.iterdir())
    N.tick(svc)
    assert N.running(svc) is None and not _alerts(svc) and sorted(p.name for p in data.iterdir()) == before
    d = client.get(A).json()
    assert d["settings"]["enabled"] is False and d["settings"]["target_dir"] == "" and d["waits"]["code"] == "off"
    assert N.want(svc, "0123456789ab", "desk") == {"due": False, "why": "off"}
    assert not N.state(svc)


def test_what_is_missing_is_said(client, svc, tmp_path):
    r = client.post(A + "/settings", json={"enabled": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_password"
    for body in ({"password": "short", "again": "short"}, {"password": PW, "again": PW + "x"}, {"password": PW}):
        assert client.post(A + "/password", json=body).status_code == 400
    assert not N.has_secret(svc, N.PASSWORD)
    assert client.post(A + "/password", json={"password": PW, "again": PW}).status_code == 200
    assert client.post(A + "/run", json={}).json()["error"]["code"] == "off"
    _set(client, enabled=True)
    assert client.post(A + "/run", json={}).json()["error"]["code"] == "no_target"
    _set(client, target_dir=str(B._paths(svc)[0] / "backups"))
    assert "own data folder" in client.post(A + "/run", json={}).json()["error"]["message"]
    (tmp_path / "disk").mkdir()
    _set(client, target_dir=str(tmp_path / "disk"))
    # the folder is there, but nobody said it is the one (a mount that is missing leaves an empty folder)
    assert "not set up for this router" in _run(svc)["text"] and _there(tmp_path / "disk") == []
    assert client.post(A + "/settings", json={"other": 1}).status_code == 400
    assert client.post(A + "/settings", json={"keep_days": 0}).status_code == 400
    assert client.post(A + "/settings", json={"target_dir": "not/whole"}).status_code == 400


# -- the whole way ------------------------------------------------------------------------------------

def test_a_night_the_paper_and_a_restore_from_the_target(client, app, svc, tmp_path):
    disk = tmp_path / "disk"
    _ready(client, disk)
    assert client.post(A + "/target", json={"do": "try"}).json()["ok"] and len(_there(disk)) == 1
    svc.db.kv_set("note.before", "kept")
    N.tick(svc)
    for _ in range(600):
        if not N.running(svc):
            break
        time.sleep(0.05)
    last = N.state(svc)["last"]
    assert last["ok"], last
    base = N.base(svc)
    marker, name = _there(disk)
    assert marker == f"{base}/{N.MARKER}" and N.NAME.match(name.split("/")[-1]) and name.startswith(f"{base}/router/")
    head = _opens(disk / name)
    assert head["format"] == B.PACKED and head["router_id"] == N.router_id(svc) and head["password_of"]
    assert PW not in json.dumps(head)
    assert list(N.work_dir(svc).iterdir()) == []                          # nothing stays on the router
    # the same night has one; the first run also did the month's check
    N.tick(svc)
    assert N.running(svc) is None and N.state(svc)["check"]["ok"], N.state(svc)
    d = client.get(A).json()
    assert d["good"]["name"] == name.split("/")[-1] and not d["due"] and d["waits"] is None
    # the paper
    bad = client.post(A + "/paper", json={"password": PW[:-1]})
    assert bad.status_code == 400 and "not its password" in bad.json()["error"]["message"]
    ok = client.post(A + "/paper", json={"password": PW})
    assert ok.status_code == 200 and ok.json()["file"] == d["good"]["name"]
    assert client.get(A).json()["paper"]["ok"] > 0
    # back again
    svc.db.kv_set("note.before", "changed since")
    f = client.get(A + "/files").json()["files"]
    assert [x["path"] for x in f] == [name] and f[0]["own"]
    assert client.post(A + "/fetch", json={"path": "../" + name}).status_code == 404
    assert client.post(A + "/fetch", json={"path": name}).json()["ok"]
    while N.running(svc):
        time.sleep(0.05)
    assert N.state(svc)["fetched"]["path"] == name, N.state(svc)
    r = client.post("/admin/api/backup/restore", json={"passphrase": PW})
    assert r.status_code == 200, r.text
    from foundry_router.main import create_app
    svc.db.close()
    svc.secret_store.conn.close()
    app2 = create_app(config_path=svc.config_store.path, database_path=svc.db.path)
    two = app2.state.services
    assert two.restored_from and two.db.kv_get("note.before") == "kept" and two.config_store.config.backups.enabled
    # it may not be the only one now: nothing is written and nothing removed until somebody says so
    assert N.blocked(two).code == "held"
    N.tick(two)
    assert N.running(two) is None and _there(disk) == [marker, name]
    two.secret_store.unlock(STORE)
    N.go_on(two)
    assert N.blocked(two) is None and _run(two, force=True)["ok"]
    assert len(_there(disk)) == 3 and sum(r["ok"] for r in N.state(two)["files"].values()) == 2


def test_the_other_router_still_runs_so_this_one_gets_a_folder_of_its_own(client, svc, tmp_path):
    disk = tmp_path / "disk"
    _ready(client, disk)
    assert _run(svc)["ok"]
    old, was = _there(disk), N.base(svc)
    N.hold(svc.db, {"created": "then", "host": "there"})
    assert client.post(A + "/go-on", json={"own_folder": True}).status_code == 200
    assert N.base(svc) != was and _run(svc)["ok"]
    now = _there(disk)
    assert set(old) < set(now) and len(now) == 4
    # a third router is told of them first
    svc.db.kv_set(N.ROUTER_ID, "ab" * 6)
    r = client.post(A + "/target", json={"do": "use"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "other_router"
    assert client.post(A + "/target", json={"do": "use", "beside": True}).status_code == 200


def test_the_list_comes_from_the_target(client, svc, tmp_path):
    disk = tmp_path / "disk"
    _ready(client, disk)
    for _ in range(2):
        assert _run(svc, force=True)["ok"]
    files = dict(N.state(svc)["files"])
    folder = disk / N.base(svc) / "router"
    (folder / "foundry-router-000900-20261230-030000.fbak").write_bytes(b"no backup at all")
    (folder / "something.txt").write_text("not ours")
    N.change(svc, lambda s: s.update(files={}, seq=0))
    assert _run(svc)["ok"]
    s = N.state(svc)
    again = {k: v for k, v in s["files"].items() if v["ok"]}
    assert set(again) == set(files) and all(abs(again[k]["created"] - files[k]["created"]) < 1 for k in files)
    assert s["seq"] >= 900                                       # the next number is above all that are there
    assert (folder / "something.txt").is_file()
    # a file made with a password that nobody has any more is listed, and not counted as good
    N.change(svc, lambda s: s.update(files={}))
    svc.secret_store.set_value(N.ROUTER_GROUP, N.PASSWORD, "another password 1234")
    N.take_in(svc, N.destination(svc), SimpleNamespace(known=N.secrets_now(svc), moved=lambda n=0: None))
    rows = [r for k, r in N.state(svc)["files"].items() if k in files]
    assert rows and not any(r["ok"] for r in rows) and all("another password" in r["why"] for r in rows)


def test_a_new_password_keeps_the_old_files_open(client, svc, tmp_path):
    disk = tmp_path / "disk"
    _ready(client, disk)
    assert _run(svc)["ok"]
    time.sleep(2.1)                                       # (a file's head says when to the second)
    new = "a completely new one 99"
    assert client.post(A + "/password", json={"password": new, "again": new}).status_code == 200
    # the paper of now does not open what was made before it, and the old one is no proof either
    assert client.post(A + "/paper", json={"password": new}).status_code == 400
    assert client.post(A + "/paper", json={"password": PW}).json()["error"]["code"] == "older_file"
    N.change(svc, lambda s: s.update(files={}))
    N.take_in(svc, N.destination(svc), SimpleNamespace(known=N.secrets_now(svc), moved=lambda n=0: None))
    assert all(r["ok"] for r in N.state(svc)["files"].values())
    assert _run(svc, force=True)["ok"] and client.post(A + "/paper", json={"password": new}).status_code == 200
    assert len(N.openers(N.secrets_now(svc))) == 2


# -- a share ----------------------------------------------------------------------------------------------

def test_the_share_is_cut_at_every_call_and_no_backup_is_ever_lost(client, svc, tmp_path):
    share = _share(client, svc, tmp_path)
    root = tmp_path / "nas" / "vault" / "foundry"
    _set(client, check_days=0, keep_days=90)
    assert _run(svc)["ok"]
    share.calls.clear()
    _older(svc, 1)
    assert _run(svc)["ok"]
    total = len(share.calls)
    assert total > 8 and {"rename", "open_file"} <= set(share.calls) and "replace" not in share.calls
    for n in range(1, total + 1):
        good = {k for k, r in N.state(svc)["files"].items() if r["ok"]}
        seen = []

        def pause(what, n=n, seen=seen):
            if what not in ("read", "write"):
                seen.append(what)
                share.down = share.down or len(seen) == n
        _older(svc, 1)
        share.pause = pause
        out = _run(svc)
        share.pause, share.down = (lambda w: None), False
        # whatever was cut: each one that was good is still there under its name, whole
        for rel in good:
            _opens(root / rel)
        if not out["ok"]:
            assert "example-share-1" not in json.dumps(N.state(svc))
            assert _run(svc)["ok"], (n, N.state(svc)["last"])
        files = [p for p in _there(root) if p.endswith(".fbak")]
        assert not [p for p in _there(root) if p.endswith(".part")], n
        assert set(files) == {k for k, r in N.state(svc)["files"].items() if r["ok"]}, n
        assert len(files) >= len(good) and not N.state(svc).get("ready"), n
    assert len(share.sessions) >= total and share.closed >= total         # signed in and out for each run


@pytest.mark.parametrize("what", ["write", "read"])
def test_the_share_drops_in_the_middle_of_a_piece(client, svc, tmp_path, what):
    share = _share(client, svc, tmp_path)
    assert _run(svc)["ok"]
    _older(svc, 1)
    before = dict(N.state(svc)["files"])
    share.cut_bytes[what] = 3000 if what == "write" else 9000
    out = _run(svc)
    assert not out["ok"] and out["text"]
    root = tmp_path / "nas" / "vault" / "foundry"
    assert set(N.state(svc)["files"]) == set(before) and len(N.state(svc)["ready"]) == 1
    assert len([p for p in _there(root) if p.endswith(".fbak")]) == 1
    share.down = False
    seq = N.state(svc)["seq"]
    assert _run(svc)["ok"] and N.state(svc)["seq"] == seq            # the same one was sent, no second was made
    assert len([p for p in _there(root) if p.endswith(".fbak")]) == 2 and not [p for p in _there(root) if p.endswith(".part")]


def test_a_full_share_takes_nothing_and_loses_nothing(client, svc, tmp_path):
    share = _share(client, svc, tmp_path)
    assert _run(svc)["ok"]
    _older(svc, 1)
    _set(client, keep_days=1, keep_weeks=0, keep_months=0)
    share.free = N.TARGET_SPARE + 1000
    out = _run(svc)
    assert not out["ok"] and out["code"] == "target_full" and len(N.state(svc)["files"]) == 1
    # and one that says it has room and has not
    with pytest.MonkeyPatch.context() as m:
        m.setattr(N, "TARGET_SPARE", -(1 << 40))
        share.free = 2000
        assert not _run(svc)["ok"]
    assert len(N.state(svc)["files"]) == 1
    share.free = 50 << 30
    assert _run(svc)["ok"] and len(N.state(svc)["files"]) == 2


def test_a_finished_file_waits_over_a_restart_and_goes_first(client, svc, tmp_path):
    share = _share(client, svc, tmp_path)
    _run(svc)
    _older(svc, 1)
    share.cut["rename"] = 0
    assert not _run(svc)["ok"]
    d = N.work_dir(svc)
    assert [p.name.startswith("ready-router--") for p in d.iterdir()] == [True]
    (d / "foundry-router-000001-20270101-030000.fbak.tmp").write_bytes(b"cut off")
    (d / "check").mkdir()
    svc.__dict__.pop("_nightly")                                      # the router was started again
    N.change(svc, lambda s: s.pop("ready"))                           # and even this note is lost
    # three nights without the share: no second file is made
    for _ in range(3):
        assert not _run(svc)["ok"] and len([p for p in d.iterdir() if p.name.startswith("ready")]) == 1
    share.down = False
    out = _run(svc)
    assert out["ok"] and list(d.iterdir()) == [] and len(N.state(svc)["files"]) == 2


def test_a_hanging_share_is_given_up_and_the_next_run_goes_on(client, svc, tmp_path, monkeypatch):
    share = _share(client, svc, tmp_path)
    free, hangs = threading.Event(), threading.Event()

    def pause(what):
        if what == "write" and not hangs.is_set():
            hangs.set()
            free.wait(30)
    share.pause = pause
    N.start(svc, "night")
    assert hangs.wait(20)
    old = N._box(svc)["run"]
    assert N.start(svc, "night") == {"ok": False, "busy": True, "run": old.view()}
    N.tick(svc)                                                       # the look for alerts does not wait for it
    monkeypatch.setattr(N, "STUCK_S", 0.0)
    time.sleep(0.05)
    assert N.start(svc, "night", wait=True)["ok"] and old.dead
    s = N.state(svc)
    assert s["last"]["ok"] and len(s["files"]) == 1
    free.set()
    for t in threading.enumerate():
        if t.name == "foundry-nightly-backup":
            t.join(20)
    assert N.state(svc)["files"] == s["files"] and N.running(svc) is None
    share.pause = lambda w: None
    assert _run(svc, force=True)["ok"]
    assert not [p for p in _there(tmp_path / "nas") if p.endswith(".part")]


def test_the_share_password_goes_to_its_server_only(client, svc, tmp_path):
    share = _share(client, svc, tmp_path)
    assert share.sessions[-1] == ("nas.example.com", "keeper", "example-share-1")
    svc.config_store.save(lambda raw: raw["backups"].update(smb_server="192.0.2.66"))      # past the page
    share.sessions.clear()
    assert not _run(svc)["ok"] and not share.sessions
    svc.config_store.save(lambda raw: raw["backups"].update(smb_server="nas.example.com"))
    _set(client, smb_server="192.0.2.67")
    assert not N.has_secret(svc, N.SHARE_PASSWORD) and client.get(A).json()["share_password"] is False


def test_an_error_never_shows_a_password(client, svc, tmp_path):
    share = _share(client, svc, tmp_path)

    def pause(what):
        if what == "listdir":
            raise OSError(f"cannot sign in with example-share-1 or {PW}")
    share.pause = pause
    assert not _run(svc)["ok"]
    r = client.post(A + "/target", json={"do": "try"})
    assert r.status_code == 409
    text = r.text + json.dumps(N.state(svc)) + client.get(A).text + json.dumps(
        [dict(x) for x in svc.db.query("SELECT * FROM event_log")], default=str)
    assert "example-share-1" not in text and PW not in text and "cannot sign in" in text


def test_the_real_library_keeps_two_sign_ins_on_one_server_apart(monkeypatch):
    smbclient = pytest.importorskip("smbclient")
    from smbclient import _pool
    made = []

    class Conn:
        def __init__(self, guid, server, port, **kw):
            self.server_name, self.session_table = server, {}
            self.transport = SimpleNamespace(connected=True)

        def connect(self, *a, **k):
            pass

        def disconnect(self, *a, **k):
            self.transport.connected = False

    class Sess:
        def __init__(self, conn, username=None, password=None, **kw):
            self.username, self.connection = username, conn
            made.append((conn, username))

        def connect(self):
            self.connection.session_table[len(self.connection.session_table)] = self

        def disconnect(self, *a, **k):
            self.connection.session_table.clear()
    monkeypatch.setattr(_pool, "Connection", Conn)
    monkeypatch.setattr(_pool, "Session", Sess)
    monkeypatch.setattr(_pool, "_SMB_CONNECTIONS", {})
    smbclient.register_session("nas.example.com", username="archive", password="a")
    mine = N._OwnSessions()
    mine.register_session("nas.example.com", username="keeper", password="b")
    assert [u for _, u in made] == ["archive", "keeper"] and made[0][0] is not made[1][0]
    assert list(_pool._SMB_CONNECTIONS.values()) == [made[0][0]] and list(mine.cache.values()) == [made[1][0]]
    mine.close()
    assert not made[1][0].transport.connected and made[0][0].transport.connected and mine.cache == {}


# -- what stays and what goes ------------------------------------------------------------------------------

def test_which_ones_are_kept():
    now = time.mktime((2027, 6, 30, 3, 0, 0, 0, 0, -1))
    rows = [{"name": f"n{i:03d}", "seq": 400 - i, "created": now - i * DAY} for i in range(400)]
    stay = N.kept(rows, 7, 4, 6)
    assert {f"n{i:03d}" for i in range(7)} <= stay and 12 <= len(stay) <= 17
    months = {time.strftime("%Y-%m", time.localtime(r["created"])) for r in rows if r["name"] in stay}
    assert months == {"2027-06", "2027-05", "2027-04", "2027-03", "2027-02", "2027-01"}
    # after a pause of a year nothing of before it is lost: the numbers count those that are there
    assert N.kept(rows[300:], 7, 4, 6) >= {r["name"] for r in rows[300:307]}
    # a clock that jumped two years ahead once: the newest three by number stay, whatever it says
    rows[2]["created"] += 730 * DAY
    assert {"n000", "n001", "n002"} <= N.kept(rows, 1, 0, 0)


def test_older_ones_go_after_a_good_one_and_only_this_routers(client, svc, tmp_path):
    disk = tmp_path / "disk"
    _ready(client, disk)
    _set(client, keep_days=1, keep_weeks=0, keep_months=0, check_days=0)
    for _ in range(5):
        assert _run(svc, force=True)["ok"]
        _older(svc, 1)
    folder = disk / N.base(svc) / "router"
    assert len(list(folder.iterdir())) == 3                            # never fewer than three
    other = disk / "router-aaaaaaaaaaaa" / "router"
    other.mkdir(parents=True)
    shutil.copy(next(folder.iterdir()), other / "foundry-router-000001-20200101-030000.fbak")
    (folder / "by-hand.fbak").write_bytes(b"x")
    assert _run(svc, force=True)["ok"] and len(list(folder.glob("foundry-router-*"))) == 3
    assert len(list(other.iterdir())) == 1 and (folder / "by-hand.fbak").is_file()
    # a lower number that came with a config file and not from the page removes nothing
    _set(client, keep_days=7, keep_weeks=4, keep_months=6)
    for _ in range(3):
        _older(svc, 1)
        assert _run(svc)["ok"]
    n = len(list(folder.glob("foundry-router-*")))
    svc.config_store.save(lambda raw: raw["backups"].update(keep_days=1, keep_weeks=0, keep_months=0))
    _older(svc, 1)
    assert _run(svc)["ok"] and len(list(folder.glob("foundry-router-*"))) == n + 1


def test_a_clean_up_that_is_cut_leaves_the_list_as_the_folder_is(client, svc, tmp_path):
    share = _share(client, svc, tmp_path)
    _set(client, keep_days=1, keep_weeks=0, keep_months=0, check_days=0)
    for _ in range(3):
        assert _run(svc, force=True)["ok"]
        _older(svc, 1)
    share.cut["remove"] = 0
    assert _run(svc)["ok"] and len(N.state(svc)["files"]) == 4        # the night is good, the old one is still listed
    share.down = False
    _older(svc, 1)
    assert _run(svc)["ok"] and len(N.state(svc)["files"]) == 3
    assert set(N.state(svc)["files"]) == {p for p in _there(tmp_path / "nas" / "vault" / "foundry") if p.endswith(".fbak")}


def test_a_much_smaller_one_is_told_and_removes_nothing_until_it_is_said_to_be_right(client, svc, tmp_path):
    disk = tmp_path / "disk"
    _ready(client, disk)
    _set(client, keep_days=1, keep_weeks=0, keep_months=0, check_days=0)
    for _ in range(3):
        _older(svc, 1) if N.state(svc).get("files") else None
        assert _run(svc, force=True)["ok"]
    N.change(svc, lambda s: [r.update(used=r["used"] * 9) for r in s["files"].values()])
    # night after night: the next small one is not compared with the small one before it
    for n in range(4, 8):
        _older(svc, 1)
        assert _run(svc)["ok"] and len(N.state(svc)["files"]) == n
        assert [k for k in N.watch(svc) if k.startswith("backup:small:router")]
    [x] = client.get(A).json()["small"]
    assert x["group"] == "router" and x["seq"] == 4 and x["was"] > 8 * x["now"] and x["last"] == 7
    # only an answer to the file that is asked about counts
    assert client.post(A + "/right", json={"group": "router", "seq": 3}).status_code == 409
    assert client.post(A + "/right", json={"group": "router", "seq": "4"}).status_code == 400
    assert client.post(A + "/right", json={"group": "router", "seq": 4}).json()["more"] is None
    assert client.get(A).json()["small"] == [] and not [k for k in N.watch(svc) if "small" in k]
    _older(svc, 1)
    assert _run(svc)["ok"] and sorted(r["seq"] for r in N.state(svc)["files"].values()) == [6, 7, 8]


def test_numbers_that_no_page_ever_saved_do_not_clean_more(client, svc, tmp_path):
    """A config file brought lower numbers, and the page never saved any."""
    _ready(client, tmp_path / "disk")
    N.change(svc, lambda s: s.pop("agreed"))
    svc.config_store.save(lambda raw: raw["backups"].update(keep_days=1, keep_weeks=0, keep_months=0, check_days=0))
    for _ in range(5):
        assert _run(svc, force=True)["ok"]
        _older(svc, 1)
    assert len(N.state(svc)["files"]) == 5


def test_the_training_archive_is_never_a_target(client, svc, tmp_path):
    from foundry_router.training_vault import LEGACY, MARKER
    for name in (MARKER, LEGACY):
        root = tmp_path / name.strip(".")
        (root / "in" / "it").mkdir(parents=True)
        (root / name).write_text("{}")
        for p in (root, root / "in" / "it"):
            _set(client, target_dir=str(p))
            r = client.post(A + "/target", json={"do": "use"})
            assert r.status_code == 409 and r.json()["error"]["code"] == "archive", p
        assert _there(root) == [name]
    share = N.SMB_LIB = Share(tmp_path / "nas")
    (tmp_path / "nas" / "vault" / "a").mkdir(parents=True)
    (tmp_path / "nas" / "vault" / "a" / MARKER).write_text("{}")
    _set(client, target_type="smb", smb_server="nas.example.com", smb_share="vault", smb_path="a/b")
    assert client.post(A + "/target", json={"do": "use"}).json()["error"]["code"] == "archive"
    assert "open_file" not in share.calls


# -- is it good? --------------------------------------------------------------------------------------------

def test_the_check_finds_a_backup_that_is_no_good_any_more(client, svc, tmp_path):
    disk = tmp_path / "disk"
    _ready(client, disk)
    assert _run(svc)["ok"] and "personas" in N.state(svc)["check"]["text"]
    f = next((disk / N.base(svc) / "router").iterdir())
    raw = bytearray(f.read_bytes())
    raw[len(raw) // 2] ^= 255
    f.write_bytes(raw)
    out = _run(svc, "check")
    assert not out["ok"] and f.is_file() and not N.state(svc)["check"]["ok"]
    key = [k for k in N.watch(svc) if k.startswith("backup:check")]
    assert key and _alerts(svc)[key[0]]["severity"] == "critical"
    assert not (N.work_dir(svc) / "check").exists()
    # the next night's is checked at once, without waiting for the month
    _older(svc, 1)
    assert _run(svc)["ok"] and N.state(svc)["check"]["ok"] and not [k for k in N.watch(svc) if "check" in k]


def test_a_check_that_finds_a_fault_comes_before_the_clean_up(client, svc, tmp_path, monkeypatch):
    _ready(client, tmp_path / "disk")
    _set(client, keep_days=1, keep_weeks=0, keep_months=0)
    for _ in range(3):
        assert _run(svc, force=True)["ok"]
        _older(svc, 1)
    N.change(svc, lambda s: s["check"].update(ok=False))
    with monkeypatch.context() as m:
        m.setattr(N, "_opens", lambda *a: (_ for _ in ()).throw(B.BackupError("it is damaged", "damaged")))
        for n in (4, 5):
            assert not _run(svc)["ok"] and len(N.state(svc)["files"]) == n and N.state(svc)["check"]["bad"] == ["router"]
            _older(svc, 1)
    # the two that are no good have places of their own: the three newest good ones stay beside them
    assert _run(svc)["ok"] and sorted((r["seq"], "no_good" in r) for r in N.state(svc)["files"].values()) == [
        (2, False), (3, False), (4, True), (5, True), (6, False)]


def test_what_the_check_found_stays_until_it_was_opened_again(client, svc, tmp_path, monkeypatch):
    _ready(client, tmp_path / "disk")
    _set(client, keep_days=1, keep_weeks=0, keep_months=0)
    _coordinator_key(svc)
    raw, size = _packed(tmp_path)
    group = "pc-" + DESK
    assert _want(client)["due"] and _send(client, raw, size).status_code == 200 and _run(svc)["ok"]
    [rel] = [k for k, r in N.state(svc)["files"].items() if r["group"] == group]
    f = tmp_path / "disk" / rel
    good = f.read_bytes()
    f.write_bytes(good[:len(good) // 2] + bytes([good[len(good) // 2] ^ 255]) + good[len(good) // 2 + 1:])
    assert not _run(svc, "check")["ok"] and N.state(svc)["check"]["bad"] == [group]
    row = N.state(svc)["files"][rel]
    assert row["ok"] and "damaged" in row["no_good"] and N.newest(N.state(svc), group, time.time(), True) is None
    real = N.room_or_wait

    def room(where, n, what, svc=None):
        if "coordinator" in what:
            raise N.Waits("no_room", N.room_text(n, 5, what))
        real(where, n, what, svc)
    with monkeypatch.context() as m:
        m.setattr(N, "room_or_wait", room)
        out = _run(svc, "check")
    c = N.state(svc)["check"]
    assert not out["ok"] and not c["ok"] and c["bad"] == [group] and "desk" in c["text"] and c["again"]
    [one] = [k for k in N.watch(svc) if k.startswith("backup:check")]
    # the router's own is no good either: the alert that is open says so
    N.change(svc, lambda s: s["check"].update(bad=[group, "router"], text="both of them"))
    [two] = [k for k in N.watch(svc) if k.startswith("backup:check")]
    assert two == one and "both of them" in _alerts(svc)[one]["detail"]
    f.write_bytes(good)                                       # (it was the way to it after all)
    assert _run(svc, "check")["ok"] and N.state(svc)["check"]["bad"] == [] and "no_good" not in N.state(svc)["files"][rel]


def test_one_pc_without_room_does_not_stop_the_check_of_the_others(client, svc, tmp_path):
    _ready(client, tmp_path / "disk")
    assert _run(svc)["ok"]
    name = "coordinator-000009-20270101-030000.fbak"
    run = N.Run("check")
    run.known = N.secrets_now(svc)
    N.change(svc, lambda s: s.update(pcs={"aaaaaaaaaaaa": {"name": "desk"}}))
    N.change(svc, lambda s: s["files"].update({f"{N.base(svc)}/pc-aaaaaaaaaaaa/{name}": {
        "group": "pc-aaaaaaaaaaaa", "name": name, "seq": 9, "bytes": 5, "created": time.time(), "unpacked": 10**15, "ok": True, "why": "",
        "password": ""}}))
    dest = N.destination(svc, run, run.known)
    assert "personas" in N._check(svc, run, dest)
    c = N.state(svc)["check"]
    assert c["ok"] and c["again"] and name in N.state(svc)["check_waits"] and N._check_due(svc)


def test_a_target_that_hangs_answers_the_page_and_does_not_use_up_the_threads(client, svc, tmp_path, monkeypatch):
    from foundry_router import nightly_api
    _ready(client, tmp_path / "disk")
    go = threading.Event()
    with monkeypatch.context() as m:
        m.setattr(nightly_api, "ASIDE_S", 0.2)
        m.setattr(N, "try_target", lambda svc: go.wait(30))
        said = [client.post(A + "/target", json={"do": "try"}).json()["error"]["message"] for _ in range(5)]
        assert "did not answer within" in said[0] and "earlier looks at it still wait" in said[4]
        go.set()
    time.sleep(0.3)
    assert client.post(A + "/target", json={"do": "try"}).status_code == 200


def test_the_password_changed_among_the_secrets_is_changed_as_on_the_card(client, svc, tmp_path):
    _ready(client, tmp_path / "disk")
    assert _run(svc)["ok"] and client.post(A + "/paper", json={"password": PW}).status_code == 200
    s, new = "/admin/api/secrets/router-only/", "another password of the owner"
    time.sleep(1.1)
    r = client.put(s + "BACKUP_PASSWORD", json={"value": new})
    assert r.status_code == 200 and "Check my paper" in r.json()["note"] and new not in r.text
    assert N.state(svc)["paper"]["ok"] == 0 and sorted(N.secrets_now(svc).values()) == sorted([PW, new])
    assert client.put(s + "BACKUP_PASSWORD", json={"value": "short"}).status_code == 400
    for r in (client.put(s + "BACKUP_SHARE_PASSWORD", json={"value": "x" * 20}), client.delete(s + "BACKUP_PASSWORD"),
              client.post(s + "BACKUP_PASSWORD/clear"), client.delete(s + "BACKUP_PASSWORD_" + time.strftime("%Y%m%d"))):
        assert r.status_code == 409 and "Logs → Data" in r.json()["error"]["message"]
    _older(svc, 1)
    assert _run(svc)["ok"] and all(x["ok"] for x in N.state(svc)["files"].values())


def test_no_room_on_the_router(client, svc, tmp_path, monkeypatch):
    _ready(client, tmp_path / "disk")
    assert _run(svc)["ok"]
    _older(svc, 1)
    real = shutil.disk_usage
    with monkeypatch.context() as m:
        m.setattr(shutil, "disk_usage", lambda p: real(p)._replace(free=N.SPARE + 10))
        out = _run(svc)
        assert out["code"] == "no_room" and "GB" in out["text"] and list(N.work_dir(svc).iterdir()) == []
        # a check that has no room says nothing against the backup
        N.change(svc, lambda s: s.pop("check"))
        assert "check waits" in _run(svc, "check")["text"] and "check" not in N.state(svc)
        with pytest.raises(B.BackupError) as e:
            f = next((tmp_path / "disk" / N.base(svc) / "router").iterdir())
            with open(f, "rb") as h:
                B.stage(h, PW, tmp_path / "x")
        assert e.value.code == "no_room"
    assert _run(svc)["ok"]


def _with_empty_pages(con, mb=3):
    con.execute("CREATE TABLE dump (b BLOB)")
    for _ in range(mb):
        con.execute("INSERT INTO dump VALUES (zeroblob(1000000))")
    con.execute("DELETE FROM dump")


def test_no_room_because_of_empty_pages_says_where_to_shrink(client, svc, tmp_path, monkeypatch):
    _ready(client, tmp_path / "disk")
    _with_empty_pages(svc.db)
    data, config = B._paths(svc)
    need, held = N.worst(data, config)
    size = B._on_disk(N.Path(svc.db.path))
    assert size > 3_000_000 and held < size - 2_500_000               # what is empty is not counted
    real = shutil.disk_usage
    with monkeypatch.context() as m:
        m.setattr(shutil, "disk_usage", lambda p: real(p)._replace(free=N.SPARE + need - 1))
        text = _run(svc)["text"]
        assert f"needs {need / 1e6:.0f} MB" in text and "1 GB must stay free" in text and " is free" in text
        assert "shrink the database first, on Logs → Storage" in text and "Router database has" in text
        assert list(N.work_dir(svc).iterdir()) == [] and client.get(A).json()["room"] == text
    with monkeypatch.context() as m:
        m.setattr(shutil, "disk_usage", lambda p: real(p)._replace(free=N.SPARE + need + 50_000_000))
        assert _run(svc)["ok"] and client.get(A).json()["room"] is None
    # nothing empty: nothing to shrink
    assert "shrink" not in N.room_text(50_000_000_000, 5, "it", svc)


# -- a copy of a live database -----------------------------------------------------------------------------------

def _live(p, mb=6):
    c = sqlite3.connect(p, isolation_level=None, check_same_thread=False)
    c.executescript("""PRAGMA auto_vacuum=INCREMENTAL; PRAGMA journal_mode=WAL; PRAGMA user_version=77; PRAGMA application_id=4242;
        CREATE TABLE ev (id INTEGER PRIMARY KEY AUTOINCREMENT, k TEXT, body TEXT); CREATE INDEX ev_k ON ev (k) WHERE k <> '';
        CREATE TABLE loose (x TEXT); CREATE TABLE pair (a TEXT, b INT, PRIMARY KEY (a, b)) WITHOUT ROWID;
        CREATE VIRTUAL TABLE ft USING fts5 (body, content='ev', content_rowid='id');
        CREATE VIEW few AS SELECT id FROM ev WHERE id < 5;
        CREATE TRIGGER ev_in AFTER INSERT ON ev BEGIN INSERT INTO ft (rowid, body) VALUES (new.id, new.body); END;""")
    c.execute("BEGIN")
    c.executemany("INSERT INTO ev (k, body) VALUES (?, ?)", ((f"k{i % 7}", f"word{i % 50} " * 30) for i in range(3000)))
    c.executemany("INSERT INTO loose VALUES (?)", ((f"l{i}",) for i in range(900)))
    c.executemany("INSERT INTO pair VALUES ('a', ?)", ((i,) for i in range(500)))
    c.execute("DELETE FROM loose WHERE rowid % 3 = 0")
    c.execute("COMMIT")
    _with_empty_pages(c, mb)
    return c


def _all(p):
    c = sqlite3.connect(p)
    try:
        return [c.execute("SELECT * FROM ev ORDER BY id").fetchall(), c.execute("SELECT rowid, x FROM loose ORDER BY rowid").fetchall(),
                c.execute("SELECT * FROM pair").fetchall(), c.execute("SELECT rowid FROM ft WHERE ft MATCH 'word7' ORDER BY rowid").fetchall(),
                c.execute("SELECT * FROM few").fetchall(), c.execute("SELECT * FROM sqlite_sequence").fetchall(),
                c.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall(),
                [c.execute(f"PRAGMA {k}").fetchone()[0] for k in ("user_version", "application_id", "auto_vacuum", "integrity_check")]]
    finally:
        c.close()


def test_a_copy_has_everything_but_the_empty_pages(tmp_path):
    src, dst, asked = tmp_path / "live.sqlite", tmp_path / "copy.sqlite", []
    c = _live(src)
    assert B.copy_live(src, dst, lambda n, what: asked.append(n), "it") == ("used", "")
    assert dst.stat().st_size < B._on_disk(src) - 5_000_000 and asked[0] >= 0.95 * dst.stat().st_size
    assert _all(dst) == _all(src) and _all(dst)[-1] == [77, 4242, 2, "ok"]
    c.close()


def test_a_copy_that_is_not_the_same_is_made_again_whole(tmp_path, monkeypatch):
    src, dst, asked = tmp_path / "live.sqlite", tmp_path / "copy.sqlite", []
    c = _live(src)
    facts = B._facts
    with monkeypatch.context() as m:
        m.setattr(B, "_facts", lambda con: {**facts(con), "x": object()})
        assert B.copy_live(src, dst, lambda n, what: asked.append(n), "it") == ("whole", "")
    assert dst.stat().st_size >= src.stat().st_size and max(asked) >= src.stat().st_size and _all(dst) == _all(src)
    c.close()


@pytest.mark.parametrize("whole", [False, True])
def test_a_copy_is_one_moment_of_a_database_that_others_write(tmp_path, monkeypatch, whole):
    src, dst = tmp_path / "live.sqlite", tmp_path / "copy.sqlite"
    c = _live(src)
    c.execute("CREATE TABLE twins (n INTEGER, twin INTEGER)")
    stop = threading.Event()

    def write():
        n = 0
        while not stop.is_set():
            c.execute("BEGIN")
            c.execute("INSERT INTO twins VALUES (?, 0)", (n,))
            c.execute("UPDATE twins SET twin = n WHERE n = ?", (n,))
            c.execute("COMMIT")
            n += 1
            time.sleep(0.002)
    t = threading.Thread(target=write)
    t.start()
    try:
        with monkeypatch.context() as m:
            m.setattr(B._Pace, "STEP", 1 << 20)
            if whole:
                B._sqlite_copy(src, dst, B._Pace(dst, lambda n, what: None, "it"))
            else:
                assert B.copy_live(src, dst, lambda n, what: None, "it") == ("used", "")
    finally:
        stop.set()
        t.join()
    d = sqlite3.connect(dst)
    assert d.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert d.execute("SELECT COUNT(*) = COALESCE(MAX(n), -1) + 1 AND COALESCE(SUM(n != twin), 0) = 0 FROM twins").fetchone() == (1,)
    d.close()
    c.close()


def _damage(p):
    """A page in the middle of a table that can not be read any more."""
    c = sqlite3.connect(p)
    page = c.execute("PRAGMA page_size").fetchone()[0]
    c.close()
    raw = bytearray(p.read_bytes())
    at = raw.rfind(b"word7 word7") // page * page
    raw[at:at + page] = b"\xff" * page
    p.write_bytes(raw)


def _second(svc, damaged=False):
    """One more database in the router's folder, so that its own stays whole."""
    p = B._paths(svc)[0] / "second.sqlite"
    for s in ("", "-wal", "-shm"):
        p.with_name(p.name + s).unlink(missing_ok=True)
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE ev (id INTEGER PRIMARY KEY, body TEXT)")
    c.executemany("INSERT INTO ev (body) VALUES (?)", ((f"word{i % 50} " * 60,) for i in range(2000)))
    c.commit()
    c.close()
    if damaged:
        _damage(p)


def test_a_damaged_database_is_told_the_same_night_and_nothing_old_goes(client, svc, tmp_path):
    _ready(client, tmp_path / "disk")
    _set(client, keep_days=1, keep_weeks=0, keep_months=0, check_days=0)
    _second(svc)
    for _ in range(3):
        assert _run(svc, force=True)["ok"]
        _older(svc, 1)
    _second(svc, damaged=True)
    for n in (4, 5):
        out = _run(svc)
        assert out["ok"] and "damaged: data/second.sqlite" in out["text"], out
        assert len(N.state(svc)["files"]) == n
        [x] = client.get(A).json()["damaged"]
        assert x["who"] == "the router" and x["name"] in out["text"] and "-000003-" in x["sound"]
        [k] = [k for k in N.watch(svc) if k.startswith("backup:damaged:router")]
        assert _alerts(svc)[k]["severity"] == "critical" and "-000003-" in _alerts(svc)[k]["detail"]
        _older(svc, 1)
    # sound again: cleaned again, and the two of the damaged time took no place of a good one
    _second(svc)
    assert _run(svc)["ok"] and not client.get(A).json()["damaged"] and not [k for k in N.watch(svc) if "damaged" in k]
    assert sorted(r["seq"] for r in N.state(svc)["files"].values()) == [2, 3, 4, 5, 6]


def test_after_a_restore_the_last_sound_one_from_before_stays(client, svc, tmp_path, monkeypatch):
    _ready(client, tmp_path / "disk")
    _set(client, keep_days=1, keep_weeks=0, keep_months=0, check_days=0)
    monkeypatch.setitem(B.KDF, "n", 2 ** 10)
    _second(svc)
    for _ in range(3):
        assert _run(svc, force=True)["ok"]
        _older(svc, 1)
    was = json.loads(json.dumps(N.state(svc)))
    assert _run(svc, force=True)["ok"]                                                    # 4: the last sound one
    _older(svc, 1)
    _second(svc, damaged=True)
    for _ in range(5):
        assert _run(svc)["ok"]
        _older(svc, 1)
    f = next((tmp_path / "disk" / N.base(svc) / "router").glob("*-000009-*"))
    assert "second.sqlite" in _opens(f)["damaged"]                                        # it stands in the head
    # the router as it was on the third night, restored from the second file; the page's restore brought a sound database
    made = next(r for r in was["files"].values() if r["seq"] == 2)["created"]
    was["held"] = {"at": time.time(), "created": "x", "host": "y"}
    N.change(svc, lambda s: (s.clear(), s.update(was)))
    _second(svc)
    with monkeypatch.context() as m:
        m.setattr(N, "_created", lambda h, real=N._created: made if h.get("created") == "x" else real(h))
        assert client.post(A + "/go-on", json={}).status_code == 200
    for _ in range(6):
        assert _run(svc, force=True)["ok"]
        _older(svc, 1)
    rows = {r["seq"]: r for r in N.state(svc)["files"].values()}
    assert rows[4]["stays"] and rows[2]["stays"] and 3 not in rows and len([r for r in rows.values() if r.get("stays")]) == 2
    assert {13, 14, 15} <= set(rows) and 10 not in rows


def test_a_full_target_names_the_question_that_is_open(client, svc, tmp_path):
    share = _share(client, svc, tmp_path)
    _set(client, check_days=0)
    for _ in range(2):
        assert _run(svc, force=True)["ok"]
        _older(svc, 1)
    share.free = N.TARGET_SPARE + 1000
    assert "while this is open" not in _run(svc)["text"]
    N.change(svc, lambda s: [r.update(used=r["used"] * 9) for r in s["files"].values() if r["seq"] == 1])
    out = _run(svc)
    assert out["code"] == "target_full" and "not cleaned while this is open: the router: a backup is much smaller" in out["text"]
    _older(svc, 4)
    [k] = [k for k in N.watch(svc) if k.startswith("backup:late")]
    assert "much smaller" in _alerts(svc)[k]["detail"]


def test_the_head_says_what_comes_out_when_a_database_was_copied_whole(client, svc, tmp_path, monkeypatch):
    _ready(client, tmp_path / "disk")
    c = _live(B._paths(svc)[0] / "second.sqlite", 9)
    with monkeypatch.context() as m:
        m.setattr(B, "LARGER", 1 << 20)
        assert _run(svc, force=True)["ok"]
        m.setattr(B, "_used_pages", lambda *a: None)
        assert _run(svc, force=True)["ok"]
    c.close()
    one, two = sorted(N.state(svc)["files"].values(), key=lambda r: r["seq"])
    f = tmp_path / "disk" / N.base(svc) / "router" / two["name"]
    head = _opens(f)
    with open(f, "rb") as h:
        really = sum(x["size"] for x in B.unpack(h, PW, tmp_path / "opened")["files"])
    assert two["unpacked"] == really > one["unpacked"] + 8_000_000 and abs(head["unpacked"] - really) < 1 << 20
    # and that is no smaller one the night after
    assert abs(two["used"] - one["used"]) < 1 << 20 and N.shrunk(N.state(svc), "router") is None


def test_the_disk_is_watched_while_the_copy_is_compared(tmp_path, monkeypatch):
    src, dst, real = tmp_path / "live.sqlite", tmp_path / "copy.sqlite", B._facts
    c, comparing = _live(src), []

    def room(n, what):
        if n == 0 and comparing:
            raise N.Waits("no_room", N.room_text(0, 5, what))
    with monkeypatch.context() as m:
        m.setattr(B._Pace, "SECOND", 0.0)
        m.setattr(B, "_facts", lambda con: comparing.append(1) or real(con))
        with pytest.raises(N.Waits):
            B.copy_live(src, dst, room, "it")
    assert not dst.exists()
    c.close()


def test_a_disk_that_fills_up_meanwhile_ends_the_copy(tmp_path, monkeypatch):
    src, dst = tmp_path / "live.sqlite", tmp_path / "copy.sqlite"
    c = _live(src)
    c.execute("INSERT INTO ev (k, body) SELECT k, hex(randomblob(900)) FROM ev")

    def room(n, what):
        if n == 0:
            raise N.Waits("no_room", N.room_text(0, 5, what))
    with monkeypatch.context() as m:
        m.setattr(B._Pace, "STEP", 1 << 18)
        m.setattr(B._Pace, "REST", 0.0)
        with pytest.raises(N.Waits) as e:
            B.copy_live(src, dst, room, "it")
        assert "filled up" in str(e.value) and not dst.exists()
        with pytest.raises(N.Waits):
            B._sqlite_copy(src, dst, B._Pace(dst, room, "it"))
    c.execute("INSERT INTO loose VALUES ('the live one goes on')")
    c.close()


def test_a_backup_beside_a_busy_writer(client, svc, tmp_path):
    _ready(client, tmp_path / "disk")
    svc.db.execute("CREATE TABLE busy (n INTEGER, twin INTEGER)")
    stop, slow = threading.Event(), []

    def write():
        n = 0
        while not stop.is_set():
            t = time.monotonic()
            svc.db.execute("INSERT INTO busy VALUES (?, ?)", (n, n))
            slow.append(time.monotonic() - t)
            n += 1
            time.sleep(0.005)
    t = threading.Thread(target=write)
    t.start()
    try:
        assert _run(svc)["ok"], N.state(svc)["last"]
    finally:
        stop.set()
        t.join()
    assert len(slow) > 5 and max(slow) < 5
    f = next((tmp_path / "disk" / N.base(svc) / "router").iterdir())
    with open(f, "rb") as h:
        m = B.unpack(h, PW, tmp_path / "out")
    assert "data/" + N.Path(svc.db.path).name in [x["path"] for x in m["files"]]
    c = sqlite3.connect(tmp_path / "out" / "data" / N.Path(svc.db.path).name)
    assert c.execute("SELECT COUNT(*) = MAX(n) + 1 AND SUM(n != twin) = 0 FROM busy").fetchone()[0] in (1, None)
    c.close()


# -- the owner is told -----------------------------------------------------------------------------------------

def test_every_way_of_not_being_backed_up_is_told(client, svc, tmp_path):
    share = _share(client, svc, tmp_path)
    assert _run(svc)["ok"]
    assert client.post(A + "/paper", json={"password": PW}).status_code == 200
    N.tick(svc)
    assert _alerts(svc) == {}
    now = time.time()
    # the share is away: after three days, not before
    share.down = True
    assert N.watch(svc, now + 2.9 * DAY) == []
    [late] = [k for k in N.watch(svc, now + 3.1 * DAY) if "late" in k]
    assert _alerts(svc)[late]["severity"] == "high"
    # dismissed, it is back the week after
    svc.control.db.execute("UPDATE cc_alerts SET status='dismissed' WHERE dedupe_key=?", (late,))
    N.watch(svc, now + 3.2 * DAY)
    assert late not in _alerts(svc)
    [again] = [k for k in N.watch(svc, now + 10.2 * DAY) if "late" in k]
    assert again != late and again in _alerts(svc)
    # the store is locked (after a start), or the router is held after a restore: one day after the missed night
    svc.secret_store.lock()
    good = N.state(svc)["files"]
    missed = N.planned(3, now) + DAY
    assert not [k for k in N.watch(svc, missed + 0.9 * DAY) if "late" in k]
    [k] = [k for k in N.watch(svc, missed + 1.1 * DAY) if "late" in k]
    assert "locked" in _alerts(svc)[k]["detail"]
    svc.secret_store.unlock(STORE)
    N.hold(svc.db, {"created": "x", "host": "y"})
    [k] = [k for k in N.watch(svc, missed + 1.1 * DAY) if "late" in k]
    assert "restored from a backup" in _alerts(svc)[k]["detail"]
    N.change(svc, lambda s: s.pop("held"))
    # a clock that was ahead: a good one from the future is none
    N.change(svc, lambda s: [r.update(created=now + 90 * DAY) for r in s["files"].values()])
    assert N.due(svc) and not N.newest(N.state(svc), "router", now)
    N.change(svc, lambda s: s.update(files=good, since=now + 90 * DAY))
    N.tick(svc, now)
    assert N.state(svc)["since"] == now
    # off: all of it is cleared
    _set(client, enabled=False)
    N.tick(svc, now)
    assert _alerts(svc) == {}


def test_a_reason_that_changes_with_every_try_is_one_alert(client, svc, tmp_path):
    """Away and failed in turn, every hour: one alert, told once, with the reason of now. Dismissed, it stays away."""
    _ready(client, tmp_path / "disk")
    assert _run(svc)["ok"]
    now, db = time.time() + 20 * DAY, svc.control.db
    now += (3 - time.localtime(now).tm_wday) * DAY              # (a Thursday, so that the week stays the same one)
    told = lambda key: db.query_one("SELECT COUNT(*) AS n FROM cc_alert_log WHERE detail LIKE ? AND event IN ('raised', 'reopened')",     # noqa: E731
                                    (key.split(":2")[0] + "%",))["n"]

    def said(hour):
        code = ("away", "failed")[hour % 2]
        N.change(svc, lambda s: s.update(last={"ok": False, "code": code, "text": f"it was {code}"}))
        [key] = [k for k in N.watch(svc, now + hour * 3600) if "late" in k]
        return key, f"it was {code}"
    keys, seqs = set(), set()
    for hour in range(24):
        key, text = said(hour)
        row = _alerts(svc)[key]
        assert text in row["detail"] and row["status"] == "new", hour
        keys.add(key)
        seqs.add(row["seq"])
    assert len(keys) == len(seqs) == told(key) == 1
    # acknowledged, it is still the same one, and says what is so now
    db.execute("UPDATE cc_alerts SET status='acknowledged' WHERE dedupe_key=?", (key,))
    for hour in range(24, 27):
        again, text = said(hour)
        assert again == key and _alerts(svc)[key]["status"] == "acknowledged" and text in _alerts(svc)[key]["detail"]
    db.execute("UPDATE cc_alerts SET status='dismissed' WHERE dedupe_key=?", (key,))
    for hour in range(27, 31):
        assert said(hour)[0] == key and key not in _alerts(svc)
    assert told(key) == 1
    # what waits for the owner himself is another alert
    svc.secret_store.lock()
    [locked] = [k for k in N.watch(svc, now + 31 * 3600) if "late" in k]
    assert locked != key and "locked" in _alerts(svc)[locked]["detail"]


def test_the_paper_is_asked_for(client, svc, tmp_path):
    _ready(client, tmp_path / "disk")
    assert _run(svc)["ok"]
    now = time.time()
    paper = lambda at: [k for k in N.judge(svc, N.state(svc), at) if "paper" in k]       # noqa: E731
    assert not paper(now) and paper(now + 1.1 * DAY)
    assert client.post(A + "/paper", json={"password": PW}).status_code == 200
    assert not paper(now + 1.1 * DAY) and paper(now + 190 * DAY)


# -- a PC ---------------------------------------------------------------------------------------------------------

PC, OTHER = "0123456789ab", "ba9876543210"          # the coordinators' own numbers
KEY = {"authorization": "Bearer coord-key-of-the-test"}
KEY_2 = {"authorization": "Bearer second-key-of-the-test"}
DESK = N.pc_id("desk")                               # the number a PC's files go under comes from its key


def _coordinator_key(svc):
    svc.config_store.save(lambda raw: raw.update(clients=[
        {"name": n, "key": k["authorization"].split()[1], "scopes": ["inference", "orchestration"]}
        for n, k in (("desk", KEY), ("laptop", KEY_2))]))


def _packed(tmp_path, tasks=3, kind="pc"):
    src = tmp_path / "coordinator.sqlite"
    src.unlink(missing_ok=True)
    c = sqlite3.connect(src)
    for t in sorted(N.COORDINATOR):
        c.execute(f"CREATE TABLE {t} (id TEXT)")
    c.executemany("INSERT INTO tasks VALUES (?)", [(f"S-{i}",) for i in range(tasks)])
    c.commit()
    c.close()
    out = io.BytesIO()
    B.pack_plain(out, [("pc/coordinator.sqlite", src)], {"kind": kind})
    return out.getvalue(), src.stat().st_size


def _send(client, raw, size, **h):
    return client.post("/v1/foundry/backup/upload", content=raw, headers={
        "x-foundry-machine": PC, "x-foundry-name": "whatever", "x-foundry-sha256": hashlib.sha256(raw).hexdigest(),
        "x-foundry-unpacked": str(size), **KEY, **h})


def test_a_pcs_coordinator_is_in_it_too(client, svc, tmp_path):
    disk = tmp_path / "disk"
    _ready(client, disk)
    _coordinator_key(svc)
    assert client.post("/v1/foundry/backup/want", json={"machine": PC}).status_code in (401, 403)       # no key
    want = lambda said="": client.post("/v1/foundry/backup/want", headers=KEY, json={      # noqa: E731
        "machine": PC, "name": "whatever", "said": said}).json()
    assert want("the disk was full")["due"] is True and N.state(svc)["pcs"][DESK]["said"] == "the disk was full"
    raw, size = _packed(tmp_path)
    assert _send(client, raw, size, **{"x-foundry-sha256": "0" * 64}).json()["error"]["code"] == "length"
    assert _send(client, raw, size, **{"x-foundry-machine": "../x"}).status_code == 400
    assert list(N.work_dir(svc).iterdir()) == []
    r = _send(client, raw, size)
    assert r.status_code == 200, r.text
    [here] = N.work_dir(svc).iterdir()
    assert b"SQLite format 3" not in here.read_bytes() and raw[:200] not in here.read_bytes()
    assert want()["due"] is False and _send(client, raw, size).status_code == 409
    assert _run(svc)["ok"], N.state(svc)["last"]
    [f] = (disk / N.base(svc) / f"pc-{DESK}").iterdir()
    assert _opens(f)["kind"] == "pc" and "a coordinator with 3 sprints" in N.state(svc)["check"]["text"]
    with open(f, "rb") as h, pytest.raises(B.BackupError) as e:
        B.stage(h, PW, tmp_path / "no")
    assert e.value.code == "other_kind"
    # refused because of plain HTTP: what to do is said to the PC, and from there on the card and in the alert
    svc.config_store.save(lambda raw: raw.setdefault("secrets", {}).update(allow_http=False))
    r = _send(client, raw, size).json()["error"]
    assert r["code"] == "https_only" and "[foundry]" in r["message"] and "Access → Secrets" in r["message"]
    want("the router answered 403: " + r["message"])
    assert r["message"] in client.get(A).json()["pcs"][0]["said"]
    [k] = [k for k in N.watch(svc, time.time() + 3.05 * DAY) if DESK in k]
    svc.config_store.save(lambda raw: raw["secrets"].update(allow_http=True))
    # it stops asking: told after three days, whatever the router's own do, until somebody says it is gone
    now = time.time()
    assert not [k for k in N.watch(svc, now + 2 * DAY) if DESK in k]
    [k] = [k for k in N.watch(svc, now + 3.1 * DAY) if DESK in k]
    assert "desk" in _alerts(svc)[k]["title"] and "last asked" in _alerts(svc)[k]["detail"]
    assert client.post(A + "/forget", json={"id": DESK}).status_code == 200
    assert not [k for k in N.watch(svc, now + 3.1 * DAY) if DESK in k] and f.is_file()
    _set(client, coordinator=False)
    assert want() == {"due": False, "why": "off"}


def _want(client, key=KEY, machine=PC):
    return client.post("/v1/foundry/backup/want", headers=key, json={"machine": machine}).json()


def test_only_its_own_key_sends_as_a_pc(client, svc, tmp_path):
    _ready(client, tmp_path / "disk")
    _coordinator_key(svc)
    raw, size = _packed(tmp_path)
    assert _want(client)["due"] and _want(client, KEY_2)["due"]
    # a second PC with the same key is told, and the other PC's number on another key reaches nothing of it
    no = _want(client, machine=OTHER)
    assert no["why"] == "other_pc" and '"desk"' in no["text"] and "key of its own" in no["text"]
    assert _send(client, raw, size, **{"x-foundry-machine": OTHER}).status_code == 409
    assert _send(client, raw, size, **KEY_2).status_code == 200
    assert list(N.state(svc)["ready"]) == ["pc-" + N.pc_id("laptop")]
    for n in range(20):
        _want(client, machine=f"{n:012x}")
    assert len(N.state(svc)["pcs"]) == 2
    assert [k for k in N.watch(svc) if k.startswith("backup:two:" + DESK)]
    # the first one is gone: after Forget the key is free for the next
    assert client.post(A + "/forget", json={"id": DESK}).status_code == 200
    assert _want(client, machine=OTHER)["due"] and _want(client)["why"] == "other_pc"


def test_what_is_not_a_coordinators_database_replaces_nothing(client, svc, tmp_path):
    _ready(client, tmp_path / "disk")
    _set(client, keep_days=1, keep_weeks=0, keep_months=0, check_days=0)
    _coordinator_key(svc)
    raw, size = _packed(tmp_path)
    group = "pc-" + DESK

    def mine():
        return sorted(r["name"] for r in N.state(svc)["files"].values() if r["group"] == group)
    for _ in range(3):
        assert _want(client)["due"] and _send(client, raw, size).status_code == 200
        assert _run(svc)["ok"]
        _older(svc, 1)
    good = mine()
    assert len(good) == 3
    text, other = io.BytesIO(), tmp_path / "other.sqlite"
    sqlite3.connect(other).executescript("CREATE TABLE tasks (id TEXT);")
    B.pack_plain(text, [("pc/coordinator.sqlite", other)], {"kind": "pc"})
    for bad, n, why in ((b"plain text " * 170, 1900, "damaged"), (text.getvalue(), other.stat().st_size, "not a coordinator's database"),
                        (_packed(tmp_path, kind="x")[0], size, "not what a coordinator sends"), (raw, size - 1, "more comes out of it")):
        assert _want(client)["due"] and _send(client, bad, n).status_code == 200
        assert _want(client)["due"] is False
        out = _run(svc)
        assert out["ok"] and why in out["text"] and "desk is no good" in out["text"], out
        assert mine() == good and "no good" in _want(client)["why"]
        [x] = client.get(A).json()["doubt"]
        assert x["who"] == "desk" and why in x["why"]
        assert len(list(N.work_dir(svc).iterdir())) == 1                    # one is kept to look at, not one a night
        assert [k for k in N.watch(svc) if k.startswith("backup:doubt:" + group)]
        N.change(svc, lambda s: s["doubt"][group].update(created=s["doubt"][group]["created"] - DAY))
        _older(svc, 1)
    assert _send(client, raw, 10**15).json()["error"]["code"] == "headers"       # no packed file holds so much
    assert _send(client, raw, size).status_code == 200 and _run(svc)["ok"]
    assert mine()[-1] not in good and len(mine()) == 3 and client.get(A).json()["doubt"] == [] and list(N.work_dir(svc).iterdir()) == []


def _inside(manifest, names=("pc/coordinator.sqlite",)):
    """A packed file with a manifest as no coordinator writes it."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, body in (*((n, b"x" * 50) for n in names), ("manifest.json", json.dumps(manifest).encode())):
            ti = tarfile.TarInfo(name)
            ti.size = len(body)
            tar.addfile(ti, io.BytesIO(body))
    return out.getvalue()


@pytest.mark.parametrize("manifest", [[1], 5, {"kind": "pc", "files": [{"size": 50}]}, {"kind": "pc", "files": 7}])
def test_whatever_a_pc_sent_the_router_is_backed_up(client, svc, tmp_path, manifest):
    _ready(client, tmp_path / "disk")
    _coordinator_key(svc)
    raw = _inside(manifest)
    assert _want(client)["due"] and _send(client, raw, 500).status_code == 200
    out = _run(svc)
    assert out["ok"] and "foundry-router-" in out["text"] and "desk is no good" in out["text"], out
    assert [r["group"] for r in N.state(svc)["files"].values()] == ["router"]
    assert client.get(A).json()["doubt"][0]["who"] == "desk" and "pc-" + DESK not in N.state(svc)["ready"]


def test_a_note_of_a_pcs_file_that_is_gone_stops_nothing(client, svc, tmp_path):
    _ready(client, tmp_path / "disk")
    _coordinator_key(svc)
    raw, size = _packed(tmp_path)
    assert _want(client)["due"] and _send(client, raw, size).status_code == 200
    for p in N.work_dir(svc).iterdir():
        p.unlink()
    assert _want(client)["due"] is False
    out = _run(svc)
    assert out["ok"] and "not here any more" in out["text"] and [r["group"] for r in N.state(svc)["files"].values()] == ["router"]
    assert _want(client)["due"] is True
    # the same after a restore: what waited when the backup was made is not taken over
    assert _send(client, raw, size).status_code == 200
    for p in N.work_dir(svc).iterdir():
        p.unlink()
    N.change(svc, lambda s: s.update(held={"created": "x", "host": "y"}, unsent=["a"], doubt={"pc-" + DESK: {"local": "b", "name": "b", "why": "c",
                                                                                                             "created": 1, "bytes": 1}}))
    assert client.post(A + "/go-on", json={}).status_code == 200
    s = N.state(svc)
    assert (s["ready"], s["unsent"], s["doubt"]) == ({}, [], {}) and _run(svc, force=True)["ok"]


def _errors_at_every_call(svc, tmp_path, monkeypatch, turn, setup, after):
    """One night for each place in the code where `turn(frame)` says that a PC is the subject: an error comes from there.
    (A call of a function of this repository, known by the line it is called from.)"""
    monkeypatch.setitem(B.KDF, "n", 2 ** 10)                                         # (the tries are many, the password is not the point)
    done, seen = set(), []
    for _ in range(300):
        setup()
        hit = []

        def trace(frame, event, arg):
            f = frame.f_back
            if event != "call" or hit or f is None or \
                    Path(frame.f_code.co_filename).name not in ("nightly.py", "backup.py", "training_vault.py", "training_archive.py"):
                return None
            at = (f.f_code.co_filename, f.f_lineno, frame.f_code.co_name)
            if at in done or not turn(f):
                return None
            done.add(at)
            hit.append(at)
            raise PermissionError(13, "made up")
        run = N.Run("night")
        run.known = N.secrets_now(svc)
        before, old = {r["seq"] for r in N.state(svc)["files"].values() if r["group"] == "router"}, sys.gettrace()
        sys.settrace(trace)
        try:
            N._night(svc, run, force=True)
        except (N.Waits, B.BackupError) as e:
            assert getattr(e, "code", "") == "pc_failed" or isinstance(e, B.BackupError), (hit, e)
        finally:
            sys.settrace(old)
        new = [r for r in N.state(svc)["files"].values() if r["group"] == "router" and r["seq"] not in before]
        assert len(new) == 1 and new[0]["ok"], hit
        after(hit)
        if not hit:
            return seen
        seen.append(hit[0][2])
    raise AssertionError("it never came to an end")


def _in_pcs_part(f):
    while f is not None:
        if f.f_code in (N._pcs.__code__, N._take_in_pcs.__code__) or f.f_code is N._by_itself.__code__ and f.f_locals.get("what"):
            return True
        if f.f_code is N._adopt.__code__:
            return "-pc-" in getattr(f.f_locals.get("p"), "name", "")
        f = f.f_back
    return False


def test_an_error_at_any_call_of_the_pcs_part_never_costs_the_routers_backup(client, svc, tmp_path, monkeypatch):
    _ready(client, tmp_path / "disk")
    _set(client, check_days=0, keep_days=1, keep_weeks=0, keep_months=0)
    _coordinator_key(svc)
    raw, size = _packed(tmp_path)
    for _ in range(4):
        for k in (KEY, KEY_2):
            assert _want(client, k)["due"] and _send(client, raw, size, **k).status_code == 200
        assert _run(svc, force=True)["ok"]
        _older(svc, 1)
    junk = _inside([1])

    def setup():
        """A night with everything in it: one PC sent a good one, one sent junk, one file is not known, one note is lost."""
        N._box(svc)["run"] = None
        N.change(svc, lambda s: (s.update(ready={}, doubt={}), s["files"].pop(next((k for k, r in s["files"].items() if r["group"] == "pc-" + DESK), None), None)))
        for p in N.work_dir(svc).iterdir():
            p.unlink()
        _older(svc, 1)
        assert _send(client, raw, size).status_code == 200 and _send(client, junk, 500, **KEY_2).status_code == 200
        N.change(svc, lambda s: s["ready"].pop("pc-" + DESK))
    seen = _errors_at_every_call(svc, tmp_path, monkeypatch, _in_pcs_part, setup, lambda hit: None)
    assert {"take_in", "_look_at", "_look_inside", "_opens", "_send", "_keep", "names", "size", "open_read", "drop", "read_header", "_item",
            "pc_name", "put_file", "change"} <= set(seen), sorted(set(seen))
    setup()
    assert _run(svc, force=True)["ok"] and not N.state(svc)["ready"]
    # and the whole night without an error: nobody was forgotten
    assert N.newest(N.state(svc), "pc-" + DESK, time.time())["created"] > time.time() - DAY


def test_a_file_or_a_folder_of_a_pc_that_can_not_be_read_stops_nothing(client, svc, tmp_path, monkeypatch):
    _ready(client, tmp_path / "disk")
    _set(client, check_days=0)
    _coordinator_key(svc)
    raw, size = _packed(tmp_path)
    assert _want(client)["due"] and _send(client, raw, size).status_code == 200 and _run(svc)["ok"]
    group, real_open, real_names = "pc-" + DESK, N.Folder.open_read, N.Folder.names
    [rel] = [k for k, r in N.state(svc)["files"].items() if r["group"] == group]
    lost = rel.replace("coordinator-0", "coordinator-9")
    shutil.copy(tmp_path / "disk" / rel, tmp_path / "disk" / lost)

    def no(real, bad):
        def go(self, rel=""):
            if bad(rel):
                raise PermissionError(13, "access denied")
            return real(self, rel)
        return go
    with monkeypatch.context() as m:
        m.setattr(N.Folder, "open_read", no(real_open, lambda r: r == lost))
        _older(svc, 1)
        assert _run(svc)["ok"]
        s = N.state(svc)
        assert s["files"][rel]["ok"] and not s["files"][lost]["ok"] and "access denied" in s["files"][lost]["why"] and s["seq"] >= 900000
        m.setattr(N.Folder, "names", no(real_names, lambda r: r.endswith(group)))
        _older(svc, 1)
        N.change(svc, lambda s: s.update(unread=True))
        out = _run(svc)
        assert not out["ok"] and "the folder of desk on the target" in out["text"] and "foundry-router-" in out["text"]
        assert N.state(svc)["files"][rel]["ok"]                                       # what was known stays known
        assert "read first" in _want(client)["why"] and _want(client, KEY_2)["due"]   # its next number is not known, the others' are
    _older(svc, 1)
    assert _run(svc)["ok"] and N.state(svc)["files"][lost]["ok"] and "read first" not in _want(client)["why"] and sum(
        r["group"] == "router" for r in N.state(svc)["files"].values()) == 4


def test_a_forgotten_pc_is_asked_about_no_more(client, svc, tmp_path):
    _ready(client, tmp_path / "disk")
    _coordinator_key(svc)
    raw, size = _packed(tmp_path)
    assert _want(client)["due"] and _send(client, raw, size, **{"x-foundry-damaged": "row 3 missing"}).status_code == 200 and _run(svc)["ok"]
    group = "pc-" + DESK
    f = next((tmp_path / "disk" / N.base(svc) / group).iterdir())
    f.write_bytes(f.read_bytes()[:-9] + b"123456789")
    assert not _run(svc, "check")["ok"]
    N.change(svc, lambda s: s.update(doubt={group: {"local": "doubt-x", "name": "n", "why": "w", "created": time.time(), "bytes": 1}}))
    about = lambda: [k for k in N.watch(svc) if group in k or "check" in k]               # noqa: E731
    assert len(about()) == 3
    assert client.post(A + "/forget", json={"id": DESK}).status_code == 200
    d = client.get(A).json()
    assert about() == [] and not d["doubt"] and not d["damaged"] and N.state(svc)["check"]["ok"] and "desk was forgotten" in d["check"]["text"]
    assert _run(svc, "check")["ok"] and f.is_file() and len(d["files"]) == 2
    _want(client)                                                                         # it is back: so are its files
    assert [k for k in about() if "damaged" in k]


def test_a_pc_that_can_not_be_stored_is_named_and_waits(client, svc, tmp_path, monkeypatch):
    _ready(client, tmp_path / "disk")
    _coordinator_key(svc)
    raw, size = _packed(tmp_path)
    for k in (KEY, KEY_2):
        assert _want(client, k)["due"] and _send(client, raw, size, **k).status_code == 200
    real = N._send

    def send(svc, run, dest, group, item):
        if group == "pc-" + DESK:
            raise RuntimeError("something nobody thought of")
        return real(svc, run, dest, group, item)
    with monkeypatch.context() as m:
        m.setattr(N, "_send", send)
        out = _run(svc)
    assert not out["ok"] and out["code"] == "pc_failed" and "what desk sent could not be stored" in out["text"]
    assert {r["group"] for r in N.state(svc)["files"].values()} == {"router", "pc-" + N.pc_id("laptop")}
    assert N._box(svc)["again"] > time.time() + 3000                                # once an hour, not once a minute
    assert _run(svc)["ok"] and len({r["group"] for r in N.state(svc)["files"].values()}) == 3


def test_a_pcs_damaged_database_is_stored_and_marked(client, svc, tmp_path):
    _ready(client, tmp_path / "disk")
    _set(client, check_days=0)
    _coordinator_key(svc)
    raw, size = _packed(tmp_path)
    assert _want(client)["due"]
    assert _send(client, raw, size, **{"x-foundry-damaged": "row 3 missing from index x", "x-foundry-used": str(size - 1)}).status_code == 200
    out = _run(svc)
    assert out["ok"] and "damaged: row 3 missing" in out["text"]
    [x] = client.get(A).json()["damaged"]
    assert x["who"] == "desk" and x["sound"] is None and [k for k in N.watch(svc) if k.startswith("backup:damaged:pc-" + DESK)]
    [row] = [r for r in N.state(svc)["files"].values() if r["group"] == "pc-" + DESK]
    assert (row["used"], row["unpacked"]) == (size - 1, size)


@pytest.mark.parametrize("then, code", [("stalls", "stalled"), ("closes", "length")])
def test_an_upload_that_stops_half_way_holds_up_nothing(client, app, svc, tmp_path, monkeypatch, then, code):
    import asyncio

    from foundry_router import nightly_api
    _ready(client, tmp_path / "disk")
    _coordinator_key(svc)
    out, got, seen = [], [], {}

    async def receive():
        got.append(1)
        if len(got) == 1:
            return {"type": "http.request", "body": b"a" * 500, "more_body": True}
        seen["busy"] = B.under_way()
        if then == "closes":
            return {"type": "http.disconnect"}
        await asyncio.sleep(600)

    async def send(m):
        out.append(m)
    head = {**KEY, "content-length": "1000", "x-foundry-machine": PC, "x-foundry-sha256": "0" * 64, "x-foundry-unpacked": "1000"}
    scope = {"type": "http", "http_version": "1.1", "method": "POST", "path": "/v1/foundry/backup/upload", "query_string": b"", "scheme": "http",
             "raw_path": b"/v1/foundry/backup/upload", "headers": [(k.encode(), v.encode()) for k, v in head.items()], "root_path": "",
             "client": ("127.0.0.1", 1), "server": ("testserver", 80)}

    async def go():
        await asyncio.wait_for(app(scope, receive, send), 30)
    with monkeypatch.context() as m:
        m.setattr(nightly_api, "PIECE_S", 0.3)
        client.portal.call(go)
    assert seen["busy"] and json.loads(out[1]["body"])["error"]["code"] == code
    assert not B.under_way() and not N._box(svc)["coming"] and list(N.work_dir(svc).iterdir()) == [] and _want(client)["due"]


def test_after_a_restore_a_pc_waits_until_the_folder_was_read(client, svc, tmp_path):
    _ready(client, tmp_path / "disk")
    _coordinator_key(svc)
    N.change(svc, lambda s: s.update(held={"created": "x", "host": "y"}))
    assert client.post(A + "/go-on", json={}).status_code == 200
    assert _want(client)["due"] is False and _run(svc, force=True)["ok"] and _want(client)["due"] is True


# -- who may ------------------------------------------------------------------------------------------------------------

def test_only_the_owner_sets_it_up(client, svc, tmp_path, monkeypatch):
    from foundry_router import usage_stop
    from foundry_router import project_limits as PL
    with monkeypatch.context() as m:
        m.setattr(usage_stop, "who_may", lambda cfg: {"code": "sign_in_needed", "need": "sign in"})
        for path, body in (("settings", {"enabled": False}), ("password", {"password": PW, "again": PW}), ("target", {"do": "try"}),
                           ("go-on", {}), ("forget", {"id": DESK}), ("right", {"group": "router", "seq": 1}), ("fetch", {"path": "x"})):
            r = client.post(f"{A}/{path}", json=body)
            assert r.status_code == 403 and r.json()["code"] == "sign_in_needed", path
    _coordinator_key(svc)
    with monkeypatch.context() as m:
        m.setattr(PL, "held_admin", lambda cur=None: True)
        raw, size = _packed(tmp_path)
        assert client.post("/v1/foundry/backup/want", headers=KEY, json={"machine": PC}).json()["code"] == "limited_to_projects"
        assert _send(client, raw, size).status_code == 403
    from foundry_router import chat_router_tools as T
    assert T.config_reason("backups.keep_days", 1) and T._admin_path_problem("/admin/api/backup/nightly/run", "POST", True)


# -- the file itself -------------------------------------------------------------------------------------------------------

def _dirs(tmp_path):
    data, config = tmp_path / "data", tmp_path / "config"
    data.mkdir()
    config.mkdir()
    (config / "config.yaml").write_text("server: {}\n")
    c = sqlite3.connect(data / "foundry.sqlite")
    c.execute("CREATE TABLE t (v)")
    c.execute("INSERT INTO t VALUES ('x')")
    c.commit()
    c.close()
    return data, config


def test_a_packed_file_and_one_from_before_open_alike(tmp_path):
    data, config = _dirs(tmp_path)
    for packed in (False, True):
        out = io.BytesIO()
        B.create(out, PW, data, config, packed=packed)
        raw = out.getvalue()
        assert B.probe(io.BytesIO(raw), len(raw), PW)["format"] == (B.PACKED if packed else B.FORMAT)
        B.stage(io.BytesIO(raw), PW, tmp_path / f"s{packed}")
        m = B.unpack(io.BytesIO(raw), PW, tmp_path / f"u{packed}")
        assert len(m["files"]) == 2
        with pytest.raises(B.BackupError) as e:
            B.unpack(io.BytesIO(raw), PW, tmp_path / f"u{packed}")        # never over anything
        assert e.value.code == "not_empty"
        for cut in (len(raw) - 1, len(raw) - 40, len(raw) // 2):
            with pytest.raises(B.BackupError):
                B.probe(io.BytesIO(raw[:cut]), cut, PW)
            with pytest.raises(B.BackupError):
                B.unpack(io.BytesIO(raw[:cut]), PW, tmp_path / "broken")
            assert not (tmp_path / "broken").exists()


def test_the_command_opens_one_into_a_new_folder(tmp_path, monkeypatch, capsys):
    data, config = _dirs(tmp_path)
    f = tmp_path / "b.fbak"
    with open(f, "wb") as out:
        B.create(out, PW, data, config, packed=True)
    monkeypatch.setattr("sys.stdin", io.StringIO(PW + "\n"))
    assert B.main(["unpack", str(f), str(tmp_path / "new")]) == 0
    assert (tmp_path / "new" / "data" / "foundry.sqlite").is_file() and PW not in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO(PW + "\n"))
    assert B.main(["unpack", str(f), str(tmp_path / "new")]) != 0
