"""v0.181.434 on the router: the fixed test tasks' settings, their part of the Quality tab for admins only, the buttons'
action, and the training data that leaves their sprints out."""

import json
import re
import shutil
import sqlite3
import subprocess
import time

import pytest

from foundry_automation import schema
from foundry_coordinator import fixed_tasks as FT
from foundry_router import client_auth as CA
from foundry_router.control_center import CONTRACT, ControlError
from foundry_training import fixed_sprints, sessions
from foundry_training.adapters import kilo
from foundry_training.export import export
from foundry_training.worked_examples import HEAD, TAIL, find
from tests.test_checks_first_page import HDR
from tests.test_control_board import PAGE, PRELUDE
from tests.test_budgets import ledgered  # noqa: F401
from tests.test_control_center import BRIDGE_A_KEY, COORD, cc, login  # noqa: F401
from tests.test_control_quality import _js
from tests.test_training_exports_v372 import T, _session_lines, _world

TWO = {"now": 1, "new": 2}
RUN = {"run_id": "fixed-1", "kind": "examples", "persona": "P<1>", "backend": "here", "model": "small", "times": 3, "minutes": 30,
       "attempts": 3, "tasks": 24, "state": "done", "note": "", "by_who": "x", "started": 5.0, "ended": 9.0, "junk": "j",
       "result": {"of": 24, "now": 40.0, "new": 65.0, "diff": 25.0, "margin": 12.5, "says": "gain", "text": "Clear gain: <b>x</b>",
                  "attempts": {"now": 2.1, "new": 1.5}, "minutes": {"now": 8, "new": 6}, "tokens": {"now": 50000, "new": 40000},
                  "interrupted": {"now": 3, "new": 4}, "void": {"now": 1, "new": 0}, "secret": "s",
                  "tasks": [{"key": "k1", "sprint": "S-<1>", "title": "a lamp", "now": 1, "new": 3, "now_of": 3, "new_of": 3}]}}
LIVE = {**RUN, "run_id": "fixed-2", "kind": "itself", "state": "running", "result": None, "live": {
    "done": 12, "of": 144, "wait": "S-9 holds the local model", "task": "", "attempt": 0, "pace": 7.5, "hours": 16.5,
    "interrupted": TWO, "void": TWO, "solved": 7}}
FIXED = {"on": True, "able": True, "persona": "Imp", "limits": {"count": 30, "times": 3, "minutes": 30, "attempts": 3},
         "cost": {"real": False, "each": 30, "tasks": 24, "junk": 1,
                  "times": [{"times": 3, "hours": 72.0}, {"times": 5, "hours": 120.0}]},
         "collecting": False, "left": 0, "note": "", "compare": "", "waits": "", "apart": ["S-1", "S-2"],
         "aside": [{"why": "it changes 9 files of code", "n": 12}], "runs": [RUN],
         "tasks": [{"key": "k1", "sprint": "S-<1>", "kind": "step", "title": "a <lamp>", "state": "on", "lines": 20, "tests": 2,
                    "text": "You work <here>", "junk": 1}, "x"]}


def _beat(client, fixed, features=("fixed_tasks",)):
    body = {"source": {"id": "coordinator:ws", "kind": "coordinator", "version": "0.181.429", "capabilities": {"actions": []}},
            "contract": CONTRACT, "coordinator_version": "0.181.429", "features": list(features), "projects": ["proj", "other"],
            "sent_ts": time.time(), "quality": {"proj": {"on": True}, "other": {"on": False}}, "fixed_tasks": fixed}
    assert client.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json=body).status_code == 200


def test_the_settings_are_on_the_page_off_as_delivered_and_saved_from_it(client):
    d = schema.AUTOMATION_DEFAULTS
    keys = {"fixed_tasks": False, "fixed_tasks_count": 30, "fixed_tasks_times": 3, "fixed_tasks_minutes": 30, "fixed_tasks_attempts": 3}
    assert {k: d[k] for k in keys} == keys and all(len(schema._AUTO_DESC[k]) > 40 for k in keys)
    fields = {f["key"]: f for f in client.get("/admin/api/automation/schema").json()["fields"]}
    assert fields["automation.fixed_tasks"]["type"] == "bool" and fields["automation.fixed_tasks_times"]["max"] == 10
    url = "/admin/api/automation/projects/game"
    got = client.get(f"{url}/draft").json()
    doc, want = got["doc"], {"fixed_tasks": True, "fixed_tasks_count": 24, "fixed_tasks_times": 5, "fixed_tasks_minutes": 45, "fixed_tasks_attempts": 2}
    doc.setdefault("settings", {}).setdefault("automation", {}).update(want)
    r = client.put(f"{url}/draft", json={"doc": doc, "etag": got["etag"]}, headers=HDR)
    assert r.status_code == 200, r.text
    again = client.get(f"{url}/draft").json()["doc"]
    assert {k: again["settings"]["automation"][k] for k in want} == want
    ok = client.post(f"{url}/validate", json={"doc": again}, headers=HDR).json()
    assert not [e for e in ok["errors"] if "fixed_tasks" in json.dumps(e)]
    again["settings"]["automation"]["fixed_tasks_times"] = "often"
    bad = client.post(f"{url}/validate", json={"doc": again}, headers=HDR).json()
    assert any("fixed_tasks_times" in json.dumps(e) for e in bad["errors"])


def test_an_admin_sees_them_cut_to_their_shape_and_nobody_else_does(client, cc):  # noqa: F811
    login(client)
    _beat(client, {"proj": FIXED, "other": {"on": False, "able": False}})
    q = client.get("/control/api/quality").json()["quality"]
    f = q["proj"]["fixed"]
    assert f["tasks"] == [{k: v for k, v in FIXED["tasks"][0].items() if k != "junk"}] and "apart" not in f
    assert "junk" not in f["runs"][0] and "secret" not in f["runs"][0]["result"] and f["runs"][0]["result"]["new"] == 65.0
    assert q["other"]["fixed"]["on"] is False
    assert f["cost"] == {k: v for k, v in FIXED["cost"].items() if k != "junk"}
    # a user's session, and one that is limited to a project, get nothing of it, in no place
    for got in (cc.quality_view([], admin=False), cc.quality_view(["proj"], admin=True), cc.public_sources(["proj"])):
        assert "You work" not in json.dumps(got) and '"fixed"' not in json.dumps(got) and '"fixed_tasks":' not in json.dumps(got)
    _beat(client, {"proj": {**FIXED, "runs": [LIVE]}})
    [r] = client.get("/control/api/quality").json()["quality"]["proj"]["fixed"]["runs"]
    assert "result" not in r and "solved" not in json.dumps(r) and r["live"]["done"] == 12
    # one coordinator's odd block never breaks the page
    _beat(client, {"proj": {"on": True, "tasks": 7, "runs": {"a": 1}, "limits": []}, "other": "x"})
    q = client.get("/control/api/quality").json()["quality"]
    assert q["proj"]["fixed"]["cost"] == {"real": False, "each": None, "tasks": None, "times": []}
    assert q["proj"]["fixed"]["tasks"] == [] == q["proj"]["fixed"]["runs"] and q["other"]["fixed"]["on"] is False
    client.cookies.clear()
    assert client.get("/control/api/quality").status_code == 401


def test_a_users_coordinator_speaks_for_its_own_projects_only(client, cc, monkeypatch):  # noqa: F811
    """Its block names no sprint of another project for the training data and shows nothing on the admin's page."""
    from foundry_router import project_limits
    login(client)
    _beat(client, {"proj": FIXED, "other": {"on": False, "able": True, "apart": ["O-1"]}})
    false = {"on": True, "able": True, "apart": ["FALSE-1"], "tasks": [{"key": "f", "title": "false"}]}
    with monkeypatch.context() as m:
        m.setattr(project_limits, "owner_limited", lambda svc, cur=None: True)
        r = client.post("/v1/foundry/telemetry/heartbeat", headers={"Authorization": f"Bearer {BRIDGE_A_KEY}"}, json={
            "source": {"id": "coordinator:son", "kind": "coordinator", "version": "0.181.429", "capabilities": {"actions": []}},
            "contract": CONTRACT, "features": ["fixed_tasks"], "projects": ["proj"], "sent_ts": time.time(),
            "fixed_tasks": {"other": false, "proj": {"on": True, "able": True, "apart": ["OWN-1"]}}})
    assert r.status_code == 200, r.text
    assert cc.test_sprints() == {"proj": ["OWN-1", "S-1", "S-2"], "other": ["O-1"]}
    assert "false" not in json.dumps(client.get("/control/api/quality").json()["quality"]["other"]["fixed"]["tasks"])


def test_the_actions_are_an_admins_and_need_a_coordinator_that_can(client, cc):  # noqa: F811
    login(client)
    n = [0]

    def act(**body):
        n[0] += 1
        return cc.create_action("owner", [], {"kind": "fixed_tasks", "project_id": "proj", "idempotency_key": f"k{n[0]}aaaaaaa", **body},
                                scopes=["admin"])
    _beat(client, {}, features=())
    with pytest.raises(ControlError, match="does not run, or is older"):
        act(op="collect")
    _beat(client, {"proj": FIXED})
    a = act(op="start", what="itself", persona=" New ", junk=1)
    [row] = cc.db.query("SELECT payload FROM cc_actions WHERE action_id=?", (a["action_id"],))
    assert json.loads(row["payload"]) == {"op": "start", "what": "itself", "persona": "New"}
    assert act(op="task", key="k1", state="off")["status"] == act(op="pause")["status"] == "accepted"
    for body in ({"op": "drop"}, {"op": "start", "what": "all"}, {"op": "task", "key": "", "state": "on"}, {"op": "task", "key": "a", "state": "out"}):
        with pytest.raises(ControlError):
            act(**body)
    with pytest.raises(ControlError) as e:
        cc.create_action("son", ["proj"], {"kind": "fixed_tasks", "project_id": "proj", "op": "collect",
                                           "idempotency_key": "kuseraaaa"}, scopes=["operator"], role="user")
    assert e.value.status == 403


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_tab(tmp_path, client, cc):  # noqa: F811
    login(client)
    shapes = {}
    real = {"real": True, "each": 7.5, "tasks": 24, "times": [{"times": 3, "hours": 18.0}, {"times": 5, "hours": 30.0}]}
    for name, f in (("done", FIXED), ("real", {**FIXED, "cost": real}), ("live", {**FIXED, "runs": [LIVE]}), ("off", {"on": False, "able": True}), ("other", {"on": True, "able": False})):
        _beat(client, {"proj": f})
        shapes[name] = client.get("/control/api/quality").json()["quality"]["proj"]
    shapes["user"] = {"on": True}
    body = "const all = " + json.dumps(shapes) + r""";
globalThis.personaNames = () => ["R<1>"];
let shown = null, sent = [];
globalThis.formModal = (title, fields, label, fn) => { shown = {title, fields, fn}; };
globalThis.toast = () => {}; globalThis.idem = () => "i"; globalThis.confirm = () => true;
globalThis.waitAction = async () => ({status: "applied"});
const out = {};
for (const k of Object.keys(all)) { reply = {quality: {proj: all[k]}, source: "s", age_s: 1}; S.ql.data = null; await renderQuality(); out[k] = el.innerHTML; }
reply = {quality: {proj: all.done}, source: "s", age_s: 1}; S.ql.data = null; await renderQuality();
await fixedClick("ft-start", {dataset: {}}); out.form = shown.fields;
const real = api; api = async (p, o) => { if (o && o.body) sent.push(o.body); return o && o.body ? {action_id: "a"} : real(p, o); };
await shown.fn(new Map([["what", "itself"], ["persona", " X "]]));
await fixedClick("ft-task", {dataset: {id: "k1", to: "off"}});
await fixedClick("ft-stop", {dataset: {}});
out.sent = sent;
console.log(JSON.stringify(out));
"""
    f = tmp_path / "t.js"
    f.write_text(PRELUDE + _js() + "\n(async () => {\n" + body +
                 "\n})().catch(e => { console.error(e); process.exit(1); });\n", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    h = out["done"]
    assert 'pill ok">clear gain' in h and "40% → 65%" in h and "it counts above 12.5" in h and "P&lt;1&gt;" in h and "P<1>" not in h
    assert "Interrupted and made again: 3 / 4; void: 1 / 0" in h and "You work &lt;here&gt;" in h and "S-&lt;1&gt;" in h
    assert "1 of 30 tasks" in h and 'data-act="ft-start"' in h and "it changes 9 files of code" in h
    h = out["live"]
    assert "runs: 12 of 144 tries" in h and "Waits: S-9 holds the local model" in h and "about 16.5 hours" in h and "%" not in h.split("Fixed test tasks")[1]
    assert 'data-act="ft-pause"' in h and 'data-act="ft-stop"' in h and "ft-start" not in h
    assert "Turn on <code>fixed_tasks</code>" in out["off"] and "ft-collect" not in out["off"]
    assert "no fixed test tasks yet" in out["other"] and "Fixed test tasks" not in out["user"]
    for h in (out["done"], out["form"]):
        assert "3 tries for each side: at most 72 hours" in h and "5 tries for each side: at most 120 hours" in h and "an estimate" in h
    assert "about 18 hours" in out["real"] and "about 30 hours" in out["real"] and "7.5 minutes a try as measured" in out["real"]
    assert "cannot read a whole commit" in out["form"]
    assert "6 tries of at most 30 minutes" in out["form"] and "R&lt;1&gt;" in out["form"]
    assert [{k: v for k, v in s.items() if k not in ("idempotency_key", "kind", "project_id")} for s in out["sent"]] == [
        {"op": "start", "what": "itself", "persona": "X"}, {"op": "task", "key": "k1", "state": "off"}, {"op": "stop"}]
    assert re.search(r'a\.startsWith\("ft-"\)\) fixedClick', PAGE.read_text(encoding="utf-8"))


# ---- training data --------------------------------------------------------------------------------

def test_the_exports_leave_the_tasks_sprints_out(tmp_path):
    p, _ = _world(tmp_path, "none", 0.0)
    cfg = {T.PID: p._cfg(T.PID)}

    def all_kinds(n):
        got = [sum(len(v) for v in _session_lines(sessions.export(p.store, [T.PID], name="s", out_dir=str(tmp_path / f"s{n}"),
                                                                  validation_fraction=0.0, log=lambda s: None)).values())]
        return got + [export(p.store, [T.PID], k, t, cfg)["examples"] for k, t in (("sft", "chatml-tools"), ("calls", "chatml-tools"),
                                                                                   ("preference", "dpo"))]
    before = all_kinds(1)
    assert before[0] and before[2] and before[3], before
    task = p.store.norm.q("SELECT DISTINCT task_id FROM events WHERE event_type='model_call' AND task_id IS NOT NULL")
    fixed_sprints.keep(p.store, {T.PID: ["NO-SUCH"], "elsewhere": [t["task_id"] for t in task]})
    assert all_kinds(2) == before
    fixed_sprints.keep(p.store, {T.PID: [t["task_id"] for t in task]})
    assert all_kinds(3) == [0, 0, 0, 0]
    fixed_sprints.keep(p.store, None)                                  # nobody spoke of it: it stays
    fixed_sprints.keep(p.store, {"elsewhere": []})
    assert fixed_sprints.of(p.store, T.PID)


def test_the_download_of_captured_calls_leaves_them_out_too(ledgered, client):  # noqa: F811
    from tests.test_training_capture import COORD as KEY, _bind, _chat, _setup
    _setup(ledgered, projects=["game"])
    _bind(client, "s1", "game")
    _chat(client, "s1")

    def lines(**q):
        return client.get("/admin/api/training/capture/download", params=q).text.splitlines()
    [row] = [json.loads(x) for x in lines(format="raw")]
    assert row["work_task_id"] and len(lines()) == 1

    def tell(project):
        r = client.post("/v1/foundry/telemetry/heartbeat", headers=KEY, json={
            "source": {"id": "coordinator:ws", "kind": "coordinator", "version": "0.181.429", "capabilities": {"actions": []}},
            "contract": CONTRACT, "features": ["fixed_tasks"], "projects": ["game"], "sent_ts": time.time(),
            "fixed_tasks": {project: {"on": True, "able": True, "apart": [row["work_task_id"]]}}})
        assert r.status_code == 200, r.text
    tell("elsewhere")                                                  # the same name in another project
    assert len(lines()) == 1
    tell("game")
    assert lines() == [] == lines(format="raw")


def test_an_example_that_shows_a_tasks_sprint_is_cut_out_of_other_prompts():
    block = f"{HEAD}\nChosen.\n**S-1: The shop** (approved 2026-01-01)\nx\n{TAIL}\n"
    ms = [{"role": "user", "content": f"Build it.\n\n{block}"}]
    assert find(ms, frozenset({"S-1"})) == ([{"role": "user", "content": "Build it."}], "S-1")
    assert find(ms, frozenset({"S-2"})) == (ms, "S-1") == find(ms, frozenset()) == find(ms)


def test_a_try_is_no_training_and_its_machine_tells_the_sprints(tmp_path):
    made = {"info": {"metadata": {"coordinator": {"project": "p", "task": "FIXED-TASK-1", "fixed_task": True}}}}
    assert fixed_sprints.MARK == FT.TASK == CA.PRIVATE_TRY
    for info in ({"title": "FIXED-TASK-ab: fixed test task"}, {"directory": "C:/x/fixed-tasks/FIXED-TASK-ab"},
                 {"metadata": {"coordinator": {"project": "p", "task": "FIXED-TASK-ab"}}}):
        assert kilo.project_of({"info": {"metadata": {"coordinator": {"project": "p"}}, **info}}, [])[0] == ""
    assert kilo.project_of(made, [])[0] == "" and kilo.project_of({"info": {"metadata": {"coordinator": {"project": "p"}}}}, [])[0] == "p"
    db = tmp_path / "c.sqlite"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE tasks (project_id, task_id)")
    c.execute("INSERT INTO tasks VALUES ('p', 'S-1')")
    c.commit()
    assert fixed_sprints.from_coordinator(str(db)) == {"p": frozenset()}
    c.execute("CREATE TABLE fixed_tasks (project_id, sprint, state)")
    c.executemany("INSERT INTO fixed_tasks VALUES ('p', ?, ?)", [("S-1", "on"), ("S-2", "off"), ("S-3", "out")])
    c.commit()
    c.close()
    assert fixed_sprints.from_coordinator(str(db)) == {"p": {"S-1", "S-2"}}


def test_the_routers_dataset_hears_of_them_from_the_heartbeat(client, cc, tmp_path):  # noqa: F811
    from foundry_router import training_prep_worker as W
    _beat(client, {"proj": FIXED, "other": {"on": False, "able": True}})
    assert cc.test_sprints() == {"proj": ["S-1", "S-2"]}
    p, _ = _world(tmp_path, "none", 0.0)
    task = [t["task_id"] for t in p.store.norm.q("SELECT DISTINCT task_id FROM events WHERE event_type='model_call' AND task_id IS NOT NULL")]
    m = W.write_version(p.store, tmp_path / "base", "all", 32768, leave_out={"tests": {T.PID: task}})
    assert not sum(m["examples"].values()) and m["skipped"]["test_sprint"] >= 1


def test_the_list_goes_to_the_worker(client, cc, tmp_path, monkeypatch):  # noqa: F811
    from foundry_router import training_prep as TP
    svc = client.app.state.services
    _beat(client, {"proj": FIXED})
    seen = {}

    class Run:
        pid, returncode, stdin = 1, None, None

        def __init__(self, cmd, **k):
            seen.update(json.loads(open(cmd[cmd.index("--leave-out") + 1], encoding="utf-8").read()))

        def poll(self):
            return None
    monkeypatch.setattr(TP.subprocess, "Popen", Run)
    monkeypatch.setattr(TP, "_tell_secrets", lambda *a: None)
    monkeypatch.setitem(TP._proc, "p", None)
    TP._start(svc)
    assert seen["tests"] == {"proj": ["S-1", "S-2"]}
