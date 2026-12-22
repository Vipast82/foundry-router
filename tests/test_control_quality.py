"""The Quality tab: GET /control/api/quality and the page's own script in node."""

import json
import re
import shutil
import subprocess
import time

import pytest

from foundry_router.control_center import CONTRACT
from tests.test_control_board import PAGE, PRELUDE
from tests.test_control_center import COORD, cc, login  # noqa: F401

ROW = {"key": "findings_fixed", "label": "Findings <b>x</b>", "unit": "%", "better": "higher",
       "value": 80.0, "of": 25, "before": 64.5, "before_of": 20,
       "parts": [{"label": "the code changed", "n": 20}]}
BLOCK = {"proj": {"on": True, "sprints": 25, "sprints_before": 25, "measures": [
    ROW, {**ROW, "key": "s", "label": "Sessions", "better": "lower", "value": 9.0, "before": 7.0},
    {"key": "bad", "label": "bad", "error": "KeyError"}],
    "flips": [{"row": "S<9>", "file": "tests/checks/a.lua", "owner": "T1", "times": 2, "passes": 3,
               "last_ts": 1.0, "state": "open", "why": "", "tasks": ["T1", "T2"], "secret": "x"}],
    "models": [{"role": "reviewer", "model": "claude-<i>", "sessions": 3, "counted": 2, "calls": 9,
                "input": 1500, "output": 20, "reasoning": 0, "cache_read": 2500000,
                "cache_write": 0}]},
         "other": {"on": False}}


def _beat(client, block):
    body = {"source": {"id": "coordinator:ws", "kind": "coordinator", "version": "0.181.373",
                       "capabilities": {"actions": []}},
            "contract": CONTRACT, "coordinator_version": "0.181.373", "features": ["replay_set"],
            "projects": ["proj", "other"], "sent_ts": time.time(), "quality": block}
    assert client.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json=body).status_code == 200


def test_the_view_is_the_heartbeats_block_cut_to_its_shape(client, cc):  # noqa: F811
    login(client)
    assert client.get("/control/api/quality").json()["quality"] == {}
    _beat(client, {**BLOCK, "proj": {**BLOCK["proj"], "secret": "x", "measures": [
        *BLOCK["proj"]["measures"], "no table", {"key": "k" * 500, "value": "text", "of": True}]}})
    v = client.get("/control/api/quality").json()
    q = v["quality"]["proj"]
    assert v["source"] == "coordinator:ws" and "secret" not in q and v["quality"]["other"]["on"] is False
    assert q["measures"][0]["value"] == 80.0 and q["measures"][0]["parts"][0]["n"] == 20
    assert len(q["measures"]) == 4 and len(q["measures"][3]["key"]) <= 60
    assert q["measures"][3]["value"] is None and q["measures"][3]["of"] is None
    assert q["models"][0]["cache_read"] == 2500000
    assert q["flips"] == [{k: v for k, v in BLOCK["proj"]["flips"][0].items() if k != "secret"}]
    assert set(client.get("/control/api/quality?project=proj").json()["quality"]) == {"proj"}
    # what is no list is left out: one coordinator's odd block never breaks the page of all
    _beat(client, {"proj": {"on": True, "measures": {"a": 1}, "models": 7},
                   "other": {"on": True, "measures": [{"key": "k", "parts": {"b": 2}}]}})
    q = client.get("/control/api/quality").json()["quality"]
    assert q["proj"]["measures"] == [] == q["proj"]["models"] and q["other"]["measures"][0]["parts"] == []
    client.cookies.clear()
    assert client.get("/control/api/quality").status_code == 401


def test_a_session_limited_to_projects_sees_only_theirs(client, cc):  # noqa: F811
    login(client)
    _beat(client, BLOCK)
    assert set(cc.quality_view(["other"])["quality"]) == {"other"}
    [s] = [x for x in cc.public_sources(["other"]) if x["kind"] == "coordinator"]
    assert set(s["detail"]["quality"]) == {"other"}


def _js() -> str:
    script = re.findall(r"<script(?![^>]*src)[^>]*>(.*?)</script>", PAGE.read_text(encoding="utf-8"),
                        re.S)[0]
    i = script.index("S.ql = {data: null")
    return script[i:script.index("/* =====", i)]


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_tab_shows_the_measures_escaped(tmp_path):
    body = ("reply = " + json.dumps({"quality": BLOCK, "source": "coordinator:ws", "age_s": 4}) + r""";
await renderQuality(); const first = el.innerHTML;
S.ql.project = "other"; await renderQuality(); const off = el.innerHTML;
reply = {quality: {}}; S.ql.data = null; await renderQuality();
console.log(JSON.stringify({first, off, none: el.innerHTML}));
""")
    f = tmp_path / "t.js"
    f.write_text(PRELUDE + _js() + "\n(async () => {\n" + body + "\n})().catch(e => { "
                 "console.error(e); process.exit(1); });\n", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    h = out["first"]
    assert "Findings &lt;b&gt;x&lt;/b&gt;" in h and "claude-&lt;i&gt;" in h
    assert "<b>80</b>%" in h and "<b>64.5</b>%" in h and "20 the code changed" in h
    assert h.count('pill ok">better') == 1 and h.count('pill warn">worse') == 1
    assert "S&lt;9&gt;" in h and "seen in T1, T2" in h and "passed 3 runs since" in h
    assert "not read: KeyError" in h and "2.5M" in h and "2k" in h and "25 / 20" in h
    assert "quality_records" in out["off"] and "No coordinator has reported" in out["none"]


def test_the_page_has_the_tab_wired():
    html = PAGE.read_text(encoding="utf-8")
    assert 'id="tab-quality"' in html and 'id="v-quality"' in html
    assert 'if (S.view === "quality") return renderQuality();' in html
    assert 'v === "quality" || v === "walk" || v === "pictures" || v === "orders"' in html                  # no draft bar on it


SIDE = {"persona": "R<1>", "rules": ""}
REPLAY = {"on": True, "collecting": 0, "left_out": 1, "times": 3, "rules": ["full", "short"], "secret": "x",
          "personas": {"reviewer": "Rev", "implementer": "Imp"},
          "cases": [{"case_id": "c1", "task_id": "T<1>", "sha": "a" * 40, "kind": "fault", "title": "Shop", "chars": 70000,
                     "state": "on", "faults": ["src/a.lua: charged <b>twice</b>"], "packet": "x"},
                    {"case_id": "c2", "task_id": "T2", "sha": "b" * 40, "kind": "clean", "title": "", "chars": 9000,
                     "state": "off", "faults": []}],
          "runs": [{"run_id": "r1", "mode": "review", "now_side": SIDE, "new_side": {"persona": "R2"}, "grader": "Rev",
                    "times": 3, "state": "done", "note": "", "started": 1.0, "ended": 2.0, "cases": 30, "result": {
                        "of": 30, "now": 60.0, "new": 80.0, "diff": 20.0, "margin": 9.5, "says": "better",
                        "fault": {"of": 20, "now": 50.0, "new": 75.0}, "clean": {"of": 10, "now": 80.0, "new": 90.0},
                        "errors": {"now": 1, "new": 0}, "tokens": {"now": 1500, "new": 1500},
                        "models": {"now": ["m1"], "new": ["m2"]}, "answers": [180, 180]}}]}


def test_the_replay_set_is_part_of_the_view(client, cc):  # noqa: F811
    login(client)
    _beat(client, {"proj": {**BLOCK["proj"], "replay": REPLAY}, "other": {"on": False, "replay": ["no", "table"]}})
    q = client.get("/control/api/quality").json()["quality"]
    r = q["proj"]["replay"]
    assert "secret" not in r and "packet" not in r["cases"][0] and r["cases"][0]["sha"] == "a" * 12
    assert r["runs"][0]["result"]["says"] == "better" and r["runs"][0]["result"]["fault"]["new"] == 75.0
    assert r["personas"]["reviewer"] == "Rev" and q["other"]["replay"]["on"] is False
    assert q["other"]["replay"]["cases"] == [] == q["other"]["replay"]["runs"]


def test_an_admin_starts_a_comparison_and_a_user_does_not(client, cc):  # noqa: F811
    from foundry_router.control_center import ControlError
    login(client)
    n = [0]

    def act(**body):
        n[0] += 1
        return cc.create_action("victor", [], {"kind": "replay", "project_id": "proj", "idempotency_key": f"k{n[0]}aaaaaaa", **body},
                                scopes=["admin"])
    with pytest.raises(ControlError, match="does not run, or is older"):
        act(op="collect")
    _beat(client, BLOCK)
    a = act(op="start", mode="review", now={"persona": "", "junk": 1}, new={"persona": " New "})
    assert a["status"] == "accepted" and "as now against New" in a["summary"]
    [row] = cc.db.query("SELECT payload FROM cc_actions WHERE action_id=?", (a["action_id"],))
    assert json.loads(row["payload"]) == {"op": "start", "mode": "review", "now": {"persona": "", "rules": "full"},
                                          "new": {"persona": "New", "rules": "full"}}
    assert act(op="case", case_id="c1", state="off")["status"] == "accepted"
    for body in ({"op": "drop"}, {"op": "start", "mode": "review", "now": {}, "new": "x"}):
        with pytest.raises(ControlError):
            act(**body)
    with pytest.raises(ControlError) as e:
        cc.create_action("son", ["proj"], {"kind": "replay", "project_id": "proj", "op": "collect",
                                           "idempotency_key": "kuseraaaa"}, scopes=["operator"], role="user")
    assert e.value.status == 403


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_replay_set_on_the_tab(tmp_path):
    body = ("const q = " + json.dumps({"proj": {**BLOCK["proj"], "replay": REPLAY}, "other": {"on": False, "replay": {"on": False}}}) + r""";
reply = {quality: q, source: "s", age_s: 1};
globalThis.personaNames = () => ["R<1>", "R2"];
let shown = null, sent = [];
globalThis.formModal = (title, fields, label, fn) => { shown = {title, fields, fn}; };
globalThis.toast = () => {}; globalThis.idem = () => "i"; globalThis.waitAction = async () => ({status: "applied"});
await renderQuality(); const first = el.innerHTML;
await replayClick("rp-start", {dataset: {}}); const form = shown.fields;
S.ql.project = "other"; await renderQuality(); const off = el.innerHTML;
console.log(JSON.stringify({first, form, off}));
""")
    f = tmp_path / "t.js"
    f.write_text(PRELUDE + _js() + "\n(async () => {\n" + body + "\n})().catch(e => { console.error(e); process.exit(1); });\n",
                 encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    h = out["first"]
    assert "R&lt;1&gt;" in h and "T&lt;1&gt;" in h and "charged &lt;b&gt;twice" in h and "R<1>" not in h
    assert "1 cases with a known fault, 0 clean" in h and 'pill ok">better' in h and "60% → 80%" in h
    assert "Difference 20 points; it counts above 9.5" in h and "1 answer(s) failed" in h and ">3k<" in h
    assert 'data-act="rp-start" >' in h and 'data-to="on">Take back' in h
    assert "1 cases, 3 times each: 6 model calls" in out["form"] and 'value="build"' in out["form"]
    assert "Turn on <code>replay_set</code>" in out["off"] and "rp-start" not in out["off"]


TESTERS = {"broken_on": True, "broken": [{"task": "T<1>", "path": "src/a.lua", "line": 7, "was": "if a == b then", "now": "if a ~= b then",
                                          "ts": 5.0, "junk": 1}, "x"],
           "labels": {"want": 100, "asked": 100, "answered": 60, "models": [
               {"model": "vm<i>", "persona": "Eye", "passed": 30, "passed_wrong": 6, "faulted": 30, "faulted_wrong": 2, "x": 1}, 3]}}


def test_what_is_known_of_the_testers_is_part_of_the_view(client, cc):  # noqa: F811
    login(client)
    _beat(client, {"proj": {**BLOCK["proj"], **TESTERS}, "other": {"on": False, "broken": "x", "labels": []}})
    q = client.get("/control/api/quality").json()["quality"]
    # one project's odd block never takes the tab away from the others
    _beat(client, {"proj": {**BLOCK["proj"], **TESTERS}, "bad": {"on": True, "replay": {
        "rules": 5, "cases": [{"faults": {"a": 1}}], "runs": [{"result": {"answers": 7, "models": {"now": {"x": 1}}}}]}}})
    got = client.get("/control/api/quality")
    assert got.status_code == 200 and got.json()["quality"]["bad"]["replay"]["rules"] == []
    [b] = q["proj"]["broken"]
    assert b == {"task": "T<1>", "path": "src/a.lua", "line": 7, "was": "if a == b then", "now": "if a ~= b then", "ts": 5.0}
    [m] = q["proj"]["labels"]["models"]
    assert (m["passed_wrong"], q["proj"]["broken_on"], q["proj"]["labels"]["answered"]) == (6, True, 60) and "x" not in m
    assert q["other"]["broken"] == [] and q["other"]["labels"] == {"want": 0, "asked": 0, "answered": 0, "models": []}


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_testers_on_the_tab(tmp_path):
    f = tmp_path / "t.js"
    f.write_text(PRELUDE + _js() + "\nconsole.log(JSON.stringify([tsSection(" + json.dumps(TESTERS) + "), tsSection({}), tsSection("
                 + json.dumps({"broken_on": True, "labels": {"want": 100}}) + ")]));", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    on, off, new = json.loads(r.stdout.strip().splitlines()[-1])
    assert "T&lt;1&gt;" in on and "src/a.lua:7" in on and "vm&lt;i&gt;" in on and "6 of 30" in on and "2 of 30" in on
    assert "60 of 100 pictures labelled" in on
    assert "Turn on <code>broken_lines</code>" in off and "Set <code>picture_labels</code>" in off
    assert "No broken line has gone unnoticed" in new and "No judged picture to label yet" in new
