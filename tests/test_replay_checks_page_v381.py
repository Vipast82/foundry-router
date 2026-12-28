"""The replay set's third question on the Quality page (docs/plans/CHECKS_FIRST_PLAN.md, part 1): the
router's view of it, the two actions of the page, and the page's own script in node."""
import json
import shutil
import subprocess

import pytest

from foundry_router.control_center import ControlError
from tests.test_control_board import PRELUDE
from tests.test_control_center import cc, login  # noqa: F401
from tests.test_control_quality import BLOCK, REPLAY, _beat, _js

LIST = {"lists": 60, "lines": 9.4, "added": 2.1, "tokens": 700000, "judge_tokens": 90000, "from_plan": 58, "judged": 40,
        "of": 20, "no_judge": 2, "labelled": 3, "need": 8, "enough": False, "named": 45.0, "margin": 12.5, "agree": 2,
        "secret": "x"}
SHOWN = {k: v for k, v in LIST.items() if k not in ("secret", "named", "margin", "agree")}
SAMPLE = {"left": 21, "junk": 1,
          "next": [{"case_id": "c1", "n": 0, "task_id": "T<1>", "checks": ["the shop <b>opens</b>", "x" * 900],
                    "faults": ["src/a.lua, line 3: charged <i>twice</i>", "f" * 5000], "named": True, "line": 1, "why": "LEAK",
                    "label": "yes"}, "x"],
          "done": [{"case_id": "c2", "n": 1, "task_id": "T2", "label": "no", "named": True, "line": 1,
                    "why": "check 1 <u>fails</u>", "check": "one <s>check</s>", "junk": 1},
                   {"case_id": "c3", "n": 0, "task_id": "T3", "label": "", "named": True, "why": "LEAK"}]}
RUN = {"run_id": "replay-7", "mode": "checks", "grader": "Rev", "times": 3, "state": "done", "note": "", "started": 1.0,
       "ended": 2.0, "cases": 30,
       "now_side": {"persona": "Imp", "rules": "full"},
       "new_side": {"persona": "Imp", "rules": "full", "checks": True, "reader": "Rev", "judge": "Deep<j>", "x": 1},
       "result": {"of": 30, "now": 40.0, "new": 60.0, "diff": 20.0, "margin": 9.5, "says": "better",
                  "errors": {"now": 0, "new": 0}, "tokens": {"now": 2_000_000, "new": 3_000_000},
                  "each": {"now": 22222, "new": 33333}, "models": {"now": ["m1"], "new": ["m1"]}, "answers": [180, 180],
                  "list": LIST},
       "sample": SAMPLE}
WITH = {**REPLAY, "modes": ["review", "build", "checks", "x" * 50], "runs": [RUN, *REPLAY["runs"]]}
ENOUGH = {**LIST, "labelled": 9, "agree": 8, "enough": True}


def test_the_view_holds_the_lists_and_hides_the_judge_until_the_labels(client, cc):  # noqa: F811
    login(client)
    _beat(client, {"proj": {**BLOCK["proj"], "replay": WITH}, "other": {"on": False}})
    rp = client.get("/control/api/quality").json()["quality"]["proj"]["replay"]
    r, old = rp["runs"]
    assert rp["modes"] == ["review", "build", "checks", "x" * 10]
    assert r["new_side"] == {"persona": "Imp", "rules": "full", "checks": True, "reader": "Rev", "judge": "Deep<j>"}
    assert r["now_side"] == {"persona": "Imp", "rules": "full"}
    # a coordinator that sent the judge's share without the labels: the router does not pass it on
    assert r["result"]["list"] == SHOWN
    assert r["result"]["each"] == {"now": 22222.0, "new": 33333.0}
    sm = r["sample"]
    assert sm["left"] == 21 and sorted(sm) == ["done", "left", "next"]
    assert sm["next"] == [{"case_id": "c1", "task_id": "T<1>", "n": 0.0, "checks": ["the shop <b>opens</b>", "x" * 400],
                           "faults": ["src/a.lua, line 3: charged <i>twice</i>", "f" * 4000]}]   # nothing of the judge
    assert sm["done"] == [{"case_id": "c2", "task_id": "T2", "n": 1.0, "label": "no", "named": True, "line": 1.0,
                           "why": "check 1 <u>fails</u>", "check": "one <s>check</s>"}]          # only a labelled one
    # the two older questions have no list and no sample
    assert "list" not in old["result"] and "sample" not in old and old["new_side"] == {"persona": "R2", "rules": ""}
    # with the labels the share comes
    _beat(client, {"proj": {**BLOCK["proj"], "replay": {**WITH, "runs": [{**RUN, "result": {**RUN["result"], "list": ENOUGH}}]}},
                   "other": {"on": False}})
    lst = client.get("/control/api/quality").json()["quality"]["proj"]["replay"]["runs"][0]["result"]["list"]
    assert (lst["named"], lst["margin"], lst["agree"], lst["enough"]) == (45.0, 12.5, 8.0, True)
    # a coordinator of before v0.181.381 names no modes: its two
    _beat(client, {"proj": {**BLOCK["proj"], "replay": REPLAY}, "other": {"on": False}})
    assert client.get("/control/api/quality").json()["quality"]["proj"]["replay"]["modes"] == ["review", "build"]


def test_the_page_starts_the_checks_and_sends_a_label(client, cc):  # noqa: F811
    login(client)
    _beat(client, BLOCK)
    n = [0]

    def act(**body):
        n[0] += 1
        a = cc.create_action("victor", [], {"kind": "replay", "project_id": "proj", "idempotency_key": f"q{n[0]}aaaaaaa", **body},
                             scopes=["admin"])
        [row] = cc.db.query("SELECT payload FROM cc_actions WHERE action_id=?", (a["action_id"],))
        return a, json.loads(row["payload"])
    a, sent = act(op="start", mode="checks", now={"persona": " Imp ", "rules": "short"},
                  new={"persona": "", "rules": "full", "judge": " Deep ", "junk": 1})
    assert sent == {"op": "start", "mode": "checks", "now": {"persona": "Imp", "rules": "short"},
                    "new": {"persona": "", "rules": "full", "judge": "Deep"}}
    assert "checks agreed before the build, built by Imp" in a["summary"]
    a, sent = act(op="start", mode="build", now={}, new={"judge": "Deep"})
    assert "judge" not in sent["new"]                                # only the checks have one
    a, sent = act(op="label", run_id="replay-7", case_id="c1", n=2, label="yes", junk=1)
    assert sent == {"op": "label", "run_id": "replay-7", "case_id": "c1", "n": 2, "label": "yes"}
    for bad in ({"n": 2, "label": "maybe"}, {"n": 2, "label": ""}, {"n": "2", "label": "yes"}, {"n": True, "label": "yes"}, {"n": -1, "label": "no"},
                {"label": "yes"}):
        with pytest.raises(ControlError, match="label must be"):
            act(op="label", run_id="replay-7", case_id="c1", **bad)
    with pytest.raises(ControlError) as e:
        cc.create_action("son", ["proj"], {"kind": "replay", "project_id": "proj", "op": "label", "run_id": "replay-7",
                                           "case_id": "c1", "n": 0, "label": "yes", "idempotency_key": "kuserbbbb"},
                         scopes=["operator"], role="user")
    assert e.value.status == 403


def node(tmp_path, body):
    f = tmp_path / "t.js"
    f.write_text(PRELUDE + _js() + "\n(async () => {\n" + body + "\n})().catch(e => { console.error(e); process.exit(1); });\n",
                 encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    return json.loads(r.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_checks_on_the_tab(tmp_path, client, cc):  # noqa: F811
    login(client)
    _beat(client, {"proj": {**BLOCK["proj"], "replay": WITH}, "other": {"on": False}})
    q = client.get("/control/api/quality").json()["quality"]             # what the page really gets
    out = node(tmp_path, "const q = " + json.dumps(q) + r""";
reply = {quality: q, source: "s", age_s: 1};
globalThis.personaNames = () => ["Imp", "Deep"];
let shown = null, sent = [], status = "applied";
globalThis.formModal = (title, fields, label, fn) => { shown = {title, fields, fn}; };
globalThis.toast = () => {}; globalThis.idem = () => "i"; globalThis.waitAction = async () => ({status});
await renderQuality(); const first = el.innerHTML;
// a refresh keeps the tab as it is until the new data is there
S.ql.data = null; const again = renderQuality(); const during = el.innerHTML;
await replayClick("rp-start", {dataset: {}}); const mid = shown.fields; await again;
await replayClick("rp-start", {dataset: {}}); const form = shown.fields;
api = async (path, opt) => { if (opt && opt.method === "POST") { sent.push(opt.body); return {action_id: "a"}; } return reply; };
const f = new Map([["mode", "checks"], ["now", " Imp "], ["now-rules", "short"], ["new", ""], ["judge", " Deep "]]);
await shown.fn(f);
await replayClick("rp-label", {dataset: {run: "replay-7", id: "c1", n: "0", to: "yes"}});
await new Promise(r => setTimeout(r, 20)); const after = el.innerHTML;
// an answer the coordinator refused is not shown as given
S.ql.rpSaid = {}; status = "rejected";
await replayClick("rp-label", {dataset: {run: "replay-7", id: "c1", n: "0", to: "no"}});
await new Promise(r => setTimeout(r, 20)); const refused = el.innerHTML;
// a coordinator of before v0.181.381 is not offered the checks
q.proj.replay.modes = ["review", "build"];
await replayClick("rp-start", {dataset: {}});
console.log(JSON.stringify({first, form, sent, after, refused, old: shown.fields, during, mid}));
""")
    h = out["first"]
    assert "Checks agreed before the build" in h and "Imp, full rules, with checks agreed first (read by Rev)" in h
    # the judge's share is not on the page before the labels
    assert "40 lists of 20 fault cases judged by Deep&lt;j&gt;. Its answer shows when you have labelled 8 lists below (3 done)" in h
    assert "Known fault named" not in h and "45%" not in h and "agreed with" not in h
    assert "2 lists got no answer of the judge" in h
    assert "A list has 9.4 checks; the reader added 2.1 of them. 58 of 60 were written from the plan file as it was before " \
           "the work, the others from the short spec" in h and "40% → 60%" in h
    assert "one build: 22.2k, with checks 33.3k; all lists 700k, the judge 90k" in h and ">5090k<" in h
    # what a model wrote is shown as text, and the judge's answer only beside a label
    assert "the shop &lt;b&gt;opens&lt;/b&gt;" in h and "charged &lt;i&gt;twice" in h and "T&lt;1&gt;" in h
    assert "<b>opens" not in h and "LEAK" not in h and "check 1 &lt;u&gt;fails&lt;/u&gt;" in h
    assert "check 1 fails: one &lt;s&gt;check&lt;/s&gt;" in h and 'pill warn">you: none fails' in h
    assert "Label the judge's answers of the comparison started " in h and " ago (1 done, 21 left)" in h
    assert h.count('data-act="rp-label"') == 2 and out["during"] == h and "Loading" not in out["during"]
    assert 'data-run="replay-7" data-id="c1" data-n="0" data-to="yes">A check fails' in h and 'data-to="">Take back' not in h
    assert '<details data-keep="rp-sample" data-run="replay-7" >' in h
    assert 'value="checks"' in out["form"] and 'name="judge"' in out["form"] and "two calls more" in out["form"]
    assert out["mid"] == out["form"]                             # the form opened while a refresh was under way
    assert "you label some of the judged lists yourself" in out["form"]
    start, yes, no = out["sent"]
    assert start == {"kind": "replay", "project_id": "proj", "idempotency_key": "i", "op": "start", "mode": "checks",
                     "now": {"persona": "Imp", "rules": "short"}, "new": {"persona": "", "rules": "full", "judge": "Deep"}}
    assert (yes["op"], yes["run_id"], yes["case_id"], yes["n"], yes["label"]) == ("label", "replay-7", "c1", 0, "yes")
    # the answer shows at once, the block stays open, and its buttons are gone
    a = out["after"]
    assert '<details data-keep="rp-sample" data-run="replay-7" open>' in a and "you: a check fails" in a and a.count('data-act="rp-label"') == 0
    assert "What the judge said comes with the next refresh" in a
    assert out["refused"].count('data-act="rp-label"') == 2 and "you: none fails</span><div" not in out["refused"]
    assert 'value="checks"' not in out["old"] and 'name="judge"' not in out["old"] and "two calls more" not in out["old"]
    assert 'value="build"' in out["old"]


def test_the_share_is_said_with_the_labels_and_never_while_it_runs(tmp_path):
    if not shutil.which("node"):
        pytest.skip("node not installed")
    enough = {**RUN, "result": {**RUN["result"], "list": ENOUGH}, "sample": {"left": 0, "next": [], "done": []}}
    going = {**RUN, "state": "running", "result": {**RUN["result"], "list": SHOWN}}
    del going["sample"]
    out = node(tmp_path, "console.log(JSON.stringify({a: rpList(" + json.dumps(enough) + "), b: rpList(" + json.dumps(
        {**RUN, "result": {**RUN["result"], "list": {"lists": 0}}}) + "), c: rpSample(" + json.dumps(going) + "), d: rpList("
        + json.dumps(going) + "), e: rpSample(" + json.dumps(enough) + "), f: rpList(" + json.dumps(
        {**RUN, "result": {**RUN["result"], "list": {**SHOWN, "judged": 0, "of": 0, "from_plan": 60, "no_judge": 0}}})
        + "), g: rpList(" + json.dumps({**RUN, "new_side": {**RUN["new_side"], "judge": "Rev"}})
        + "), h: rpList(" + json.dumps(RUN) + ")}));")                # a share that came without the labels is not shown
    assert "45%" not in out["h"] and "Its answer shows when you have labelled 8 lists below (3 done)" in out["h"]
    assert ("Known fault named by a check: 45% of 20 fault cases, give or take 12.5 (says Deep&lt;j&gt;, who agreed with 8 of "
            "your 9 labels)") in out["a"]
    assert out["b"] == '<div class="hint" style="margin:0">No agreed list yet</div>' and out["c"] == ""
    assert "you label some when the comparison has ended" in out["d"] and "45%" not in out["d"]
    assert "No list is left to label." in out["e"] and "<table" not in out["e"]
    assert "also read these lists" not in out["a"] + out["d"] and "also read these lists" in out["g"]
    assert "No fault case judged yet" in out["f"] and "60 of 60 were written from the plan file as it was before the work<" in out["f"]
    assert "got no answer" not in out["f"]
