"""v0.181.326: training exports leave out users not ticked "include in training exports" (D15),
and a user sees their own usage with a plain ok/tight status for the shared subscriptions
(D16) (Roblox game factory plan phase 4, item 4.11)."""

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from foundry_router import my_usage as MU
from foundry_router import training_prep
from foundry_training.schema import Event
from foundry_training.store import TrainingStore
from tests.test_isolation_v317 import COORD, H, PW, env  # noqa: F401
from tests.as_owner import signed_in_admin  # noqa: F401  (every owner change here is a signed-in admin's)

ROOT = Path(__file__).resolve().parents[1]
SYS = {"role": "system", "content": "You build Roblox games."}


def _login(env, name="son"):
    c = TestClient(env["peer"], base_url="https://testserver")
    assert c.post("/auth/login", json={"username": name, "password": PW}).status_code == 200
    return c


# ----------------------------------------------------------------------------- D15 exports

def test_the_leave_out_list_follows_the_tick(env):                     # noqa: F811
    svc = env["svc"]
    lo = training_prep.leave_out(svc)
    # the son is a user and not ticked: his named project and his key are left out; the
    # admin's (and AnimalUprising, nobody's by name) never (v0.181.331: for his time only)
    assert {k: lo[k] for k in ("users", "projects", "clients")} == \
        {"users": ["son"], "projects": ["sonsgame"], "clients": ["sons-key"]}
    r = env["c"].post("/admin/api/users", headers=H, json={"name": "son", "training_include": True})
    assert r.status_code == 200, r.text
    lo = training_prep.leave_out(svc)
    assert (lo["users"], lo["spans"], lo["projects"], lo["clients"]) == ([], [], [], [])


def test_a_users_rows_stay_out_after_their_project_or_key_moves(env):   # noqa: F811
    svc = env["svc"]
    for kind, name in (("project", "sonsgame"), ("client", "sons-key")):
        r = env["c"].post("/admin/api/owners", headers=H, json={"kind": kind, "name": name,
                                                                "owner": "victor"})
        assert r.status_code == 200, r.text
    # now the admin's, but the son's history on them stays out until he is ticked
    lo = training_prep.leave_out(svc)
    assert {k: lo[k] for k in ("users", "projects", "clients")} == \
        {"users": ["son"], "projects": ["sonsgame"], "clients": ["sons-key"]}
    assert all(s["end"] is not None for s in lo["spans"]       # v0.181.331: his time only
               if s["kind"] != "account")
    # a key given to a user on any page is noted when the config is saved
    from foundry_router.client_keys import hash_key
    svc.config_store.save(lambda raw: raw["clients"].append(
        {"name": "sons-2", "key_hash": hash_key("k" * 40), "scopes": ["inference"],
         "owner": "son"}))
    svc.config_store.save(lambda raw: raw.__setitem__(
        "clients", [c for c in raw["clients"] if c["name"] != "sons-2"]))
    assert "sons-2" in training_prep.leave_out(svc)["clients"]
    # a user made again under a deleted user's name never ticks the old rows back in
    from foundry_router import owners as O
    O.forget(svc, "son")
    rows = svc.db.query("SELECT DISTINCT user FROM training_owner_spans WHERE user IN (?, ?) "
                        "AND kind != 'account'", ("son", training_prep.GONE))   # his sign-in: his
    assert [r["user"] for r in rows] == [training_prep.GONE]
    env["c"].post("/admin/api/users", headers=H, json={"name": "son", "training_include": True})
    assert "sonsgame" in training_prep.leave_out(svc)["projects"]


def test_the_other_exports_leave_them_out(env, monkeypatch):            # noqa: F811
    svc = env["svc"]
    cap = svc.capture
    rows = [{"id": 1, "project_id": "animaluprising", "client_id": "coordinator", "boundary": 0,
             "kind": "backend_call"},
            {"id": 2, "project_id": "animaluprising", "client_id": "sons-key", "boundary": 0,
             "kind": "backend_call"},
            {"id": 3, "project_id": "sonsgame", "client_id": "coordinator", "boundary": 0,
             "kind": "backend_call"}]
    monkeypatch.setattr(cap, "_store", object())
    monkeypatch.setattr(cap, "records", lambda after, limit, project="", **kw:
                        [r for r in rows if r["id"] > after][:limit])
    monkeypatch.setattr(training_prep, "capture_top", lambda svc: 3)   # v0.181.331: snapshot
    monkeypatch.setattr(training_prep, "_session_sets", lambda svc, lo, top=None: {})
    r = env["c"].get("/v1/foundry/capture/records", headers=H)
    assert r.status_code == 200, r.text
    assert [x["id"] for x in r.json()["records"]] == [1] and r.json()["next_after_id"] == 3
    r = env["c"].get("/v1/foundry/capture/records?include_users=1", headers=H)
    assert [x["id"] for x in r.json()["records"]] == [1, 2, 3]
    # a page that is all left out reads on, so the reader never stops there for good
    r = env["c"].get("/v1/foundry/capture/records?after_id=1&limit=1", headers=H)
    assert r.json()["records"] == [] and r.json()["next_after_id"] == 3
    r = env["c"].get("/v1/foundry/capture/records?limit=1", headers=H)
    assert [x["id"] for x in r.json()["records"]] == [1] and r.json()["next_after_id"] == 1
    from foundry_training.adapters import foundry as FA
    pages = [{"records": [], "next_after_id": 3}, {"records": [{"id": 4}], "next_after_id": 4},
             {"records": [], "next_after_id": 4}]

    class Resp:
        def __init__(self, d):
            self.d = d

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(self.d).encode()
    monkeypatch.setattr(FA.urllib.request, "urlopen", lambda req, timeout=60: Resp(pages.pop(0)))
    assert [x["id"] for x in FA.from_api("http://r", "", after_id=1)] == [4]
    r = env["c"].get("/admin/api/training/capture/download?format=raw", headers=H)
    assert r.status_code == 200 and [json.loads(x)["id"] for x in r.text.splitlines()] == [1]
    r = env["c"].get("/admin/api/training/capture/download?format=raw&include_users=1", headers=H)
    assert [json.loads(x)["id"] for x in r.text.splitlines()] == [1, 2, 3]
    monkeypatch.setattr(training_prep, "leave_out", lambda svc: 1 / 0)
    assert env["c"].get("/v1/foundry/capture/records", headers=H).status_code == 503
    assert env["c"].get("/admin/api/training/capture/download", headers=H).status_code == 503


def test_the_build_passes_the_list_and_refuses_when_it_cannot_read_it(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    seen = []

    class P:
        def __init__(self, cmd, **kw):
            seen.append(cmd)

        def poll(self):
            return 0
    monkeypatch.setattr(training_prep.subprocess, "Popen", P)
    training_prep._start(svc)
    cmd = seen[-1]
    f = Path(cmd[cmd.index("--leave-out") + 1])
    lo = json.loads(f.read_text(encoding="utf-8"))
    assert {k: lo[k] for k in ("projects", "clients")} == {"projects": ["sonsgame"],
                                                           "clients": ["sons-key"]}
    assert {(s["kind"], s["name"]) for s in lo["spans"]} == {("project", "sonsgame"),
                                                              ("client", "sons-key"),
                                                              ("account", "son")}
    env["c"].post("/admin/api/users", headers=H, json={"name": "son", "training_include": True})
    training_prep._start(svc)
    lo = json.loads(f.read_text(encoding="utf-8"))               # v0.181.331: the snapshot time
    assert lo["spans"] == [] and lo["at"] > 0
    # the owners cannot be read: no dataset (it would hold users' rows), and the lock is freed
    from foundry_router import training_lock
    monkeypatch.setattr(training_prep, "leave_out", lambda svc: 1 / 0)
    released = []
    monkeypatch.setattr(training_lock, "release", lambda who: released.append(who))
    out = training_prep._start(svc)
    assert "not built" in out["refused"] and released == ["prep"] and len(seen) == 2
    assert out["run"]["state"] == "error" and "not built" in out["run"]["error"]


def _call(store, project, sid, ts, client):
    store.put_events([Event(
        "foundry", f"capture:{sid}-{ts}", "model_call", project_id=project, timestamp=float(ts),
        session_id=sid, task_id="T-1", request_id=f"r-{sid}-{ts}", actor_role="assistant",
        actor_model="m", actual_model="m", actual_backend="b", requested_persona="P",
        capture_status="complete",
        facts={"status": "ok", "client_id": client, "role": "implementer",
               "messages": [SYS, {"role": "user", "content": f"Build {sid}."}],
               "content": f"Built {sid}.", "tool_calls": [], "tools": []})])


def test_the_dataset_leaves_out_their_projects_and_keys(tmp_path):
    from foundry_router import training_prep_worker as w
    st = TrainingStore(str(tmp_path / "s"), allow_in_repo=True)
    _call(st, "au", "A", 10, "coordinator")
    _call(st, "au", "B", 20, "sons-key")             # the son's key on another project
    _call(st, "sonsgame", "C", 30, "coordinator")    # the son's project
    base = tmp_path / "out" / "all-sessions"
    m = w.write_version(st, base, "all-sessions", 32768, "json", today="2026-12-15",
                        leave_out={"projects": ["sonsgame"], "clients": ["sons-key"]})
    text = (base / "2026-12-15" / "train.jsonl").read_text(encoding="utf-8")
    assert "Built A." in text and "Built B." not in text and "Built C." not in text
    assert m["left_out"] == {"projects": 1, "keys": 1, "calls": 2}     # v0.181.331: per call
    man = json.loads((base / "2026-12-15" / "manifest.json").read_text(encoding="utf-8"))
    assert man["projects"] == ["au"] and "sons-key" not in json.dumps(man)
    # nothing left out: everything, and no left_out key (the manifest as before)
    m2 = w.write_version(st, tmp_path / "o2", "all-sessions", 32768, "json", today="2026-12-15")
    assert "left_out" not in m2
    assert "Built C." in (tmp_path / "o2" / "2026-12-15" / "train.jsonl").read_text(encoding="utf-8")


def test_the_worker_reads_the_list_before_writing(tmp_path):
    from foundry_router import training_prep_worker as w
    bad = tmp_path / "lo.json"
    bad.write_text("[1]", encoding="utf-8")
    cap = tmp_path / "cap.sqlite"
    status = tmp_path / "status.json"
    rc = w.main(["--capture", str(cap), "--store", str(tmp_path / "st"), "--out",
                 str(tmp_path / "out"), "--status", str(status), "--leave-out", str(bad)])
    st = json.loads(status.read_text(encoding="utf-8"))
    assert rc == 1 and st["state"] == "error" and "leave-out list" in st["error"]
    assert not (tmp_path / "st").exists() and not (tmp_path / "out").exists()


# ------------------------------------------------------------------------------ D16 usage

def test_the_shared_status_is_ok_tight_or_unknown():
    def row(used, cut=100.0, stale=False, sub=True, enabled=True):
        return {"subscription": sub, "enabled": enabled, "cutoff_pct": cut,
                "windows": {"5h": {"used_pct": used, "stale": stale},
                            "weekly": {"used_pct": None, "stale": False}}}
    assert MU.shared_status({}) == "unknown"
    assert MU.shared_status({"c": row(None)}) == "unknown"
    assert MU.shared_status({"c": row(74.0)}) == "ok"
    assert MU.shared_status({"c": row(75.0)}) == "tight"
    assert MU.shared_status({"c": row(70.0, cut=95.0)}) == "ok"
    assert MU.shared_status({"c": row(72.0, cut=95.0)}) == "tight"
    assert MU.shared_status({"c": row(99.0, stale=True)}) == "unknown"
    assert MU.shared_status({"c": row(99.0, enabled=False), "g": row(10.0)}) == "ok"
    assert MU.shared_status({"l": row(99.0, sub=False)}) == "unknown"


def test_a_user_sees_only_their_own_usage(env, monkeypatch):           # noqa: F811
    svc = env["svc"]
    now = time.time()
    for project, client, i, o, ago in (("sonsgame", "coordinator", 100, 10, 60),
                                       ("animaluprising", "sons-key", 5, 1, 120),
                                       ("animaluprising", "coordinator", 9000, 900, 60),
                                       ("sonsgame", "coordinator", 7, 7, 3 * 86400)):
        svc.db.execute("INSERT INTO usage_events (ts, request_id, client_id, persona, backend, "
                       "model, status, project_id, input_tokens, output_tokens) VALUES "
                       "(?,?,?,?,?,?,?,?,?,?)", (now - ago, f"r{ago}{i}", client, "P",
                                                 "meridian", "claude-sonnet", "settled",
                                                 project, i, o))
    MU._SHARED.update(ts=0.0)
    MU._MINE.clear()

    async def usage(svc):
        return {"c": {"subscription": True, "enabled": True, "cutoff_pct": 100.0,
                      "windows": {"5h": {"used_pct": 91.0, "stale": False}}}}
    from foundry_router.ui import automation_routes
    monkeypatch.setattr(automation_routes, "live_usage", usage)
    assert TestClient(env["peer"], base_url="https://testserver").get(
        "/auth/me/usage").status_code in (401, 403)                     # no session
    c = _login(env)
    r = c.get("/auth/me/usage")
    assert r.status_code == 200, r.text
    u = r.json()
    assert u["shared"] == "tight" and "91" not in r.text and "meridian" not in r.text
    assert u["projects"] == ["sonsgame"] and "keys" not in u
    assert (u["day"]["calls"], u["day"]["input_tokens"]) == (2, 105)   # never AU's coordinator
    assert (u["week"]["calls"], u["week"]["input_tokens"]) == (3, 112)
    assert u["day"]["by_family"] == {"claude": {"calls": 2, "tokens": 116}}
    # the admin sees the same page for their own named projects and keys (none here)
    v = _login(env, "victor").get("/auth/me/usage").json()
    assert v["projects"] == [] and v["day"] is None


def test_an_empty_list_never_matches_the_unbound_calls(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    now = time.time()
    for project, client in (("", ""), ("", "someone"), ("x", "")):
        svc.db.execute("INSERT INTO usage_events (ts, request_id, client_id, backend, model, "
                       "status, project_id, input_tokens, output_tokens) VALUES "
                       "(?,?,?,?,?,?,?,?,?)", (now - 10, f"u{project}{client}", client, "b",
                                               "m", "settled", project, 50, 5))
    svc.db.execute("INSERT INTO request_log (ts, est_cost_usd, client_id, project_id) VALUES "
                   "(datetime('now'), 9.5, '', '')")
    from foundry_router import my_slots
    monkeypatch.setattr(my_slots, "_own_projects", lambda svc, u: [])
    f = MU._figures(svc, "son")                         # keys only
    assert f["day"]["calls"] == 0 and f["day"]["cost_usd"] == 0
    monkeypatch.setattr(my_slots, "_own_projects", lambda svc, u: ["sonsgame"])
    monkeypatch.setattr(MU, "_keys", lambda svc, u: [])
    f = MU._figures(svc, "son")                         # projects only
    assert f["day"]["calls"] == 0 and f["week"]["cost_usd"] == 0
    # a figure that cannot be read answers 503, never the error
    MU._MINE.clear()
    monkeypatch.setattr(MU, "_figures", lambda svc, u: 1 / 0)
    r = _login(env).get("/auth/me/usage")
    assert r.status_code == 503 and "ZeroDivision" not in r.text


def test_cliproxy_provider_windows_count():
    row = {"subscription": True, "enabled": True, "cutoff_pct": 95.0,
           "windows": {"5h": {"used_pct": 10.0}},
           "provider_windows": {"claude": {"5h": {"used_pct": 90.0}}}}
    assert MU.shared_status({"cli": row}) == "tight"


def test_the_page_and_route_list():
    acc = (ROOT / "foundry_router" / "ui" / "static" / "account.html").read_text(encoding="utf-8")
    assert 'id="h-usage"' in acc and 'call("/auth/me/usage")' in acc
    from foundry_router.route_classes import OWN
    assert "/auth/me/usage" in OWN
    users = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'data-f="training_include"' in users

