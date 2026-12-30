"""v0.181.422: the worked example of a building session, on the router: the settings, the sprint's
page and its button, the Training page, past work that stays out, and the training exports."""

import itertools
import json
import shutil
import time
from pathlib import Path

import pytest

from foundry_automation import schema
from foundry_router import control_center as CCM
from foundry_router.control_center import ControlCenter
from foundry_training.worked_examples import HEAD, TAIL, find
from tests.test_checks_first_page import HDR, view
from tests.test_control_center import COORD, cc, ingest, login, task_obs  # noqa: F401
from tests.test_control_ui_behavior import _script, between, run_js
from tests.test_past_work_stays_v420 import SYS, TASK, call, front, router  # noqa: F401
from tests.test_training_exports_v372 import T, _session_lines, _world

STATIC = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
BLOCK = f"{HEAD}\nChosen by the coordinator: it fits.\n**T1: The shop** (approved 2026-01-02)\n```lua\nreturn 1\n```\n{TAIL}"
EXAMPLE = {"mode": "on", "card": "T1", "text": BLOCK, "rule": "file", "reason": "it changed `src/shop.lua`; score 1.20",
           "sessions": 2, "hidden": False,
           "near": [{"card": "T2", "score": 0.9, "shared": ["src/shop.lua"], "why": "its code is gone"},
                    {"card": "T3", "score": 0.5, "shared": []}]}


# ---- the settings -----------------------------------------------------------------------------------

def test_the_settings_are_on_the_page_and_off_as_delivered(client):
    d = schema.AUTOMATION_DEFAULTS
    assert (d["work_examples"], d["work_examples_personas"]) == ("off", [])
    fields = {f["key"]: f for f in client.get("/admin/api/automation/schema").json()["fields"]}
    assert fields["automation.work_examples"]["default"] == "off"
    assert list(schema.FIELDS_BY_KEY["automation.work_examples"].enum) == ["off", "record", "on"]
    assert fields["automation.work_examples_personas"]["default"] == []
    assert fields["training.export.worked_examples"]["default"] is True
    assert all(len(schema._AUTO_DESC[k]) > 40 for k in ("work_examples", "work_examples_personas"))


def test_they_are_saved_from_the_pages_own_endpoint(client):
    pid = "animaluprising"
    d = client.get(f"/admin/api/automation/projects/{pid}/draft").json()
    doc = d["doc"]
    auto = doc.setdefault("settings", {}).setdefault("automation", {})
    auto.update(work_examples="record", work_examples_personas=["Foundry-Kilo-Opus"])
    r = client.put(f"/admin/api/automation/projects/{pid}/draft", json={"doc": doc, "etag": d["etag"]}, headers=HDR)
    assert r.status_code == 200, r.text
    again = client.get(f"/admin/api/automation/projects/{pid}/draft").json()["doc"]
    assert again["settings"]["automation"]["work_examples"] == "record"
    ok = client.post(f"/admin/api/automation/projects/{pid}/validate", json={"doc": again}, headers=HDR).json()
    assert not [e for e in ok["errors"] if "work_examples" in json.dumps(e)]
    again["settings"]["automation"]["work_examples"] = "always"
    bad = client.post(f"/admin/api/automation/projects/{pid}/validate", json={"doc": again}, headers=HDR).json()
    assert bad["ok"] is False and any("work_examples" in json.dumps(e) for e in bad["errors"])


# ---- the sprint's page ------------------------------------------------------------------------------

def test_the_sprints_view_carries_the_example(client, cc):  # noqa: F811
    ingest(client, task_obs("IMPLEMENTING", work_example={**EXAMPLE, "secret": "x"}), headers=COORD)
    login(client)
    v = view(client)["work_example"]
    assert v == {**EXAMPLE, "near": [EXAMPLE["near"][0], {**EXAMPLE["near"][1], "why": ""}]}


@pytest.mark.parametrize("sent", ["on", ["on"], 5, {}, None])
def test_what_is_no_example_is_not_shown(sent):
    assert ControlCenter._example_view(sent) is None


def test_known_keys_only_and_each_bounded():
    v = ControlCenter._example_view({"mode": "m" * 99, "card": {"a": 1}, "text": "t" * 9999, "near": [
        {"card": "c" * 999, "score": "high", "shared": "f", "why": "w" * 999, "x": 1}] * 9 + ["y"],
        "sessions": -4, "hidden": "yes", "other": 1})
    assert len(v["mode"]) == 10 and len(v["text"]) == 4000 and v["sessions"] == 0 and v["hidden"] is False
    assert len(v["near"]) == 4 and v["near"][0]["score"] is None and v["near"][0]["shared"] == []
    assert len(v["near"][0]["card"]) == 160 and len(v["near"][0]["why"]) == 200 and "x" not in v["near"][0]
    assert "other" not in v
    for score in (float("nan"), float("inf"), True, 10 ** 9):
        assert ControlCenter._example_view({"near": [{"card": "T1", "score": score}]})["near"][0]["score"] is None


def _draw(tmp_path, record):
    s = _script()
    fn = between(s, "function exampleHtml(", "function sprintPill(") + between(s, "function sprintPill(", "\n") + "\n"
    return run_js(tmp_path, fn + f"console.log(JSON.stringify(exampleHtml({json.dumps(record)})));")


@node
def test_the_page_draws_it_and_escapes(tmp_path):
    html = _draw(tmp_path, EXAMPLE)
    assert "in the first prompt of 2 session(s)" in html and 'data-exhide="T1" data-exoff="1"' in html
    assert "Never show this one" in html and "passed over: its code is gone" in html and "return 1" in html
    html = _draw(tmp_path, {**EXAMPLE, "mode": "record", "hidden": True})
    assert "not shown to the sessions" in html and "May be shown again" in html and 'data-exoff=""' in html
    html = _draw(tmp_path, {**EXAMPLE, "card": "", "text": "", "near": [], "reason": "no earlier sprint is near enough"})
    assert "no example" in html and "no earlier sprint is near enough" in html and "data-exhide" not in html
    assert "Nothing recorded" in _draw(tmp_path, None)
    bad = '<img src=x onerror="alert(1)">'
    html = _draw(tmp_path, {**EXAMPLE, "card": bad, "text": bad, "reason": bad, "sessions": bad,
                            "near": [{"card": bad, "score": bad, "shared": [bad], "why": bad}]})
    assert "<img" not in html


@node
def test_the_section_has_its_place_also_in_a_saved_layout(tmp_path):
    s = _script()
    assert '...SECTIONS_V4, "builds", ...SECTIONS_V6, "context"' in s and "  example(s) {" in s
    assert 'example: "Worked example"' in s and "return exampleHtml(v.work_example);" in s
    assert 'kind: "example_hide", card: b.dataset.exhide' in s
    out = run_js(tmp_path, between(s, "const PREF_KEY", "function loadPrefs") + """
const old = {v: 4, sidebar: {order: ["identity", "checks", "lead", "builds", "context"], hidden: [], collapsed: []}};
const own = {v: 4, sidebar: {order: ["example", "identity", "checks", "builds"], hidden: [], collapsed: []}};
console.log(JSON.stringify([migratePrefs(old).sidebar.order, migratePrefs(own).sidebar.order, migratePrefs(null).sidebar.order]));
""")
    assert out[0].index("example") == out[0].index("builds") + 1 == out[2].index("example") - out[2].index("builds") + out[0].index("builds")
    assert out[1][0] == "example" and all(o.count("example") == 1 for o in out)


# ---- the button -------------------------------------------------------------------------------------

@node
def test_the_button_sends_its_request(tmp_path):
    """Through what the page itself calls after it drew the section."""
    s = _script()
    assert "(SECTION_WIRE[name] || (() => {}))(sec, s);" in s
    out = run_js(tmp_path, between(s, "function wireSprint(", "function wireDecisionForms(")
                 + between(s, "const SECTION_WIRE", "\n};") + "\n};\n" + """
const S = {}, sent = [], wireOpenButtons = () => {}, paneById = () => {}, openInPane = () => {};
let answer = {id: 1};
const submitAction = async (a, key) => { sent.push([a, key]); return answer; };
const b = {dataset: {exhide: "T1", exoff: "1"}, disabled: false};
const sec = {querySelectorAll: q => q === "[data-exhide]" ? [b] : []};
(async () => {
  SECTION_WIRE.example(sec, null);
  await b.onclick(); const after = b.disabled;
  answer = null; b.dataset.exoff = ""; await b.onclick();
  console.log(JSON.stringify({sent, after, again: b.disabled}));
})();
""")
    assert out["sent"] == [
        [{"kind": "example_hide", "card": "T1", "hidden": True, "expected": {}}, "example_hide:T1:1"],
        [{"kind": "example_hide", "card": "T1", "hidden": False, "expected": {}}, "example_hide:T1:"]]
    assert out["after"] is True and out["again"] is False            # it was not accepted: it can be pressed again


def _beat(client, features=("work_examples",), examples=None):
    body = {"source": {"id": "coordinator:ws", "kind": "coordinator", "version": "x", "capabilities": {"actions": []}},
            "contract": CCM.CONTRACT, "coordinator_version": "x", "features": list(features),
            "projects": ["game", "new"], "sent_ts": time.time(), "examples": examples or {}}
    assert client.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json=body).status_code == 200


_KEYS = itertools.count()              # (the clock of Windows gives the same nanosecond twice)


def _ask(cc, limited=False, **kw):  # noqa: F811
    return cc.create_action("a", ["game"] if limited else [], {"kind": "example_hide", "project_id": "game", "card": "T1", "hidden": True,
                                            "expected": {}, "idempotency_key": f"key-{next(_KEYS):08d}", **kw},
                            scopes=["operator"] if limited else None, role="user" if limited else "")


def test_never_show_this_one_is_an_admins(client, cc):  # noqa: F811
    with pytest.raises(CCM.ControlError) as e:
        _ask(cc)
    assert e.value.status == 409                                     # nobody runs who could do it
    _beat(client, features=())
    with pytest.raises(CCM.ControlError) as e:
        _ask(cc)
    assert "v0.181.422" in str(e.value)
    _beat(client)
    a = _ask(cc)
    assert "never show T1 as a worked example" in a["summary"]
    [r] = cc.db.query("SELECT kind, payload, project_id FROM cc_actions")
    assert (r["kind"], json.loads(r["payload"]), r["project_id"]) == ("example_hide", {"card": "T1", "hidden": True}, "game")
    assert "may be shown" in _ask(cc, hidden=False)["summary"]
    for bad in ({"card": ""}, {"hidden": "yes"}, {"card": None}):
        with pytest.raises(CCM.ControlError) as e:
            _ask(cc, **bad)
        assert e.value.status == 400
    with pytest.raises(CCM.ControlError) as e:
        _ask(cc, limited=True)
    assert e.value.status == 403


# ---- the Training page --------------------------------------------------------------------------------

@node
def test_the_training_page_says_how_they_stand(client, cc, tmp_path):  # noqa: F811
    from tests.test_session_grades_v421 import ESC, _grades, _js
    st = {"mode": "on", "finished": 9, "graded": 0, "cards": 0, "hidden": 0, "sessions": 0, "left": 0,
          "why": "no finished sprint is graded yet: grade them first <b>", "secret": "x"}
    _beat(client, features=("work_examples", "grade_work"), examples={"game": st, "new": "text"})
    g = _grades(client)
    assert g["game"]["examples"] == {k: v for k, v in st.items() if k != "secret"}
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    part = html[html.index("const GRADE_WORDS"):html.index("async function tabTraining(")]
    more = {"game": {**g["game"], "examples": {**st, "mode": "record", "cards": 1200, "hidden": 1, "sessions": 3, "why": ""}}}
    plain = {"game": {"here": {}, "online": True, "run": None}}
    out = _js(tmp_path, ESC + part + f"const w = t => 'at ' + t;\nconsole.log(JSON.stringify([gradesHtml({json.dumps({'game': g['game']})}, w), "
              f"gradesHtml({json.dumps(more)}, w), gradesHtml({json.dumps(plain)}, w)]));")
    assert "worked examples: <b>on</b>" in out[0] and "grade them first &lt;b&gt;" in out[0]
    assert "only recorded" in out[1] and "1 never shown" in out[1] and "3 sessions chosen for" in out[1]
    assert "worked examples" not in out[2]


def test_the_dataset_tick_is_saved_and_reaches_the_builder(app, client, monkeypatch):
    svc = app.state.services
    url = "/admin/api/training/capture"
    assert svc.config_store.config.training_capture.prep_worked_examples is True
    assert client.post(url, json={"prep_worked_examples": "no"}).status_code == 400
    assert client.post(url, json={"prep_worked_examples": False}).status_code == 200
    assert svc.config_store.config.training_capture.prep_worked_examples is False
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="prep-examples"' in html and 'prep_worked_examples: $("#prep-examples").checked' in html
    src = (STATIC.parents[1] / "training_prep.py").read_text(encoding="utf-8")
    assert 'cmd.append("--no-worked-examples")' in src


# ---- past work ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("api", ["ollama", "openai"])
def test_past_work_stays_out_of_a_session_that_has_a_card(router, api):  # noqa: F811
    svc, client = router
    talk = [SYS, {"role": "user", "content": TASK}]
    for sid, meta in (("with", {"work_card": "T1"}), ("without", {"track": "x"})):
        svc.work.bind({"session_id": sid, "project_id": "game", "task_id": "T2", "run_id": "r-" + sid,
                       "role": "implementer", "persona": "Work", "meta": meta})
    for sid in ("with", "without", ""):
        call(client, api, talk, session=sid)
        call(client, api, talk + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "go on"}], session=sid)
    got = [front(p) for p in svc.pool.asked]
    assert "WOLF" not in got[0] and got[0] == got[1]
    assert all("WOLF" in x for x in got[2:])


# ---- the exports ----------------------------------------------------------------------------------------

PROMPT = "Build the shop.\n\n## Skills\n- one"
AFTER = "\n\n(notes)"


@pytest.mark.parametrize("wrap", [lambda t: t, lambda t: [{"type": "text", "text": t}]])
def test_the_block_is_found_and_taken_out_to_the_byte(wrap):
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": wrap(f"{PROMPT}\n\n{BLOCK}\n{AFTER}")},
            {"role": "assistant", "content": f"I read {HEAD}"}]
    was = json.dumps(msgs)
    assert find(msgs) == (msgs, "T1")
    left, card = find(msgs, True)
    assert card == "T1" and left[1]["content"] == wrap(PROMPT + AFTER) and left[2] == msgs[2]
    assert json.dumps(msgs) == was                                  # what was captured stays
    assert find(left, True) == (left, "")


def test_a_closing_sessions_line_is_marked_and_taken_out():
    from foundry_training.worked_examples import CLOSING
    msgs = [{"role": "user", "content": f"Close the sprint.\n\n{CLOSING}`docs/T1_SUMMARY.md`.\n"}]
    assert find(msgs) == (msgs, "docs/T1_SUMMARY.md")
    assert find(msgs, True) == ([{"role": "user", "content": "Close the sprint."}], "docs/T1_SUMMARY.md")


@pytest.mark.parametrize("msgs", [[], [{"role": "user", "content": None}], [{"role": "user", "content": HEAD}],
                                  [{"role": "assistant", "content": BLOCK}], [{"role": "tool", "content": BLOCK}], ["x"]])
def test_what_is_no_example_is_left_alone(msgs):
    assert find(msgs, True) == (msgs, "")


@pytest.fixture
def with_card(monkeypatch):
    """The first question of every captured session of the made-up store holds the block."""
    from tests.training import helpers
    turns = helpers._kilo_turns

    def more(exp):
        user, *rest = turns(exp)
        return (f"{user}\n\n{BLOCK}\n", *rest)
    monkeypatch.setattr(helpers, "_kilo_turns", more)


def test_the_exports_mark_it_and_can_leave_its_text_out(tmp_path, with_card):
    from foundry_training import sessions
    from foundry_training.export import export
    p, _ = _world(tmp_path, "none", 0.0)
    p.store.cur.x("UPDATE episodes SET status='selected' WHERE kind='trajectory'")
    for keep in (True, False):
        out = sessions.export(p.store, [T.PID], name="x", out_dir=str(tmp_path / f"s{keep}"), validation_fraction=0.0,
                              log=lambda s: None, worked_examples=keep)
        metas = _session_lines(out)["train"]
        text = (Path(out["path"]) / "train.jsonl").read_text(encoding="utf-8")
        assert metas and {m["worked_example"] for m in metas} == {"T1"} and out["worked_examples_kept"] is keep
        assert (HEAD in text) is (TAIL in text) is keep
        cfg = p._cfg(T.PID)
        cfg.export["worked_examples"] = keep
        for kind, target in (("calls", "chatml-tools"), ("calls", "canonical"), ("sft", "chatml-tools"),
                             ("sft", "canonical"), ("preference", "dpo")):
            m = export(p.store, [T.PID], kind, target, {T.PID: cfg})
            lines = T._lines(m, p)
            assert lines and m["worked_examples_kept"] is keep, (kind, target, m["skipped"])
            assert {x["worked_example"] if "worked_example" in x else x["meta"]["worked_example"] for x in lines} == {"T1"}
            assert (HEAD in json.dumps(lines)) is keep


def test_an_export_without_any_example_says_so(tmp_path):
    from foundry_training import sessions
    p, _ = _world(tmp_path, "none", 0.0)
    out = sessions.export(p.store, [T.PID], name="x", out_dir=str(tmp_path / "s"), validation_fraction=0.0, log=lambda s: None)
    assert {m["worked_example"] for m in _session_lines(out)["train"]} == {""}
