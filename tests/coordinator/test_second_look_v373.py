"""[automation] second_look: a sprint that lowers what its tests expect is judged by a persona that
is neither an author nor the Lead; expected counts come from the check's own list."""
import json
import pathlib
import shutil
import subprocess

import pytest

from foundry_coordinator import second_look as SL
from foundry_coordinator import states as S
from foundry_coordinator.adapters.base import TaskSpec
from foundry_coordinator.projects.roblox import adapter as RA
from foundry_coordinator.projects.roblox import studio_gate as SG
from tests.coordinator.helpers import (FakeFoundry, coordinator, git, make_repo, review_json, run_until,
                                       write_profile)

INDEX = """local entries = {
    { id = "UI-1", file = "checks/UI-1_check", vm = "server", steps = { "server.S.a()", "server.S.b()" }, expectPass = %s, designedFails = %s },
    { id = "UI-2", file = "checks/UI-2_check", vm = "server", steps = { "server.S.a()" }, expectPass = %s },
}
local subsets = { ui = { "UI-1", "UI-2" } }
return { entries = entries, subsets = subsets }
"""
OLD_CHECK = "check(out, 'the price', price == 5)\n"
DONE = '```coordinator-report\n{"status": "DONE", "summary": "did it"}\n```'


def world(tmp_path, script, second, *, setting="second_look = true", tid="UI-2"):
    root, _ = make_repo(tmp_path, "game", [{"id": tid, "title": "The shop", "spec": "build the shop",
                                            "scope": ["src/**", "tests/**"]}],
                        {"src/a.txt": "one\n", "tests/RegressionIndex.lua": INDEX % (4, 1, 2),
                         "tests/checks/UI-1_check.lua": OLD_CHECK,
                         f"tests/checks/{tid}_check.lua": OLD_CHECK * 2})
    pf = write_profile(tmp_path, "game", root, extra=f"[automation]\n{setting}\n")
    pf.write_text(pf.read_text().replace('"src", "docs", "art"', '"src", "docs", "art", "tests"'))
    seen = []

    def answer(packet):
        if packet.startswith("# Review packet"):
            return review_json(packet)
        seen.append(packet)
        return second(packet, len(seen))
    f = FakeFoundry(answer)
    c = coordinator(tmp_path, [pf], {"game": script}, {"game": f})
    P = c.projects["game"]
    P.adapter.expectation_rows = lambda path, text: RA.RobloxGameAdapter.expectation_rows(P.adapter, path, text)
    P.adapter.expected_lines = lambda path, text: RA.RobloxGameAdapter.expected_lines(P.adapter, path, text)
    c.approve("game", tid, [], "victor")
    return c, P, f, seen, root


def said(*oks, why="because"):
    return json.dumps({"changes": [{"n": n, "justified": ok, "why": why} for n, ok in enumerate(oks, 1)]})


def lowers(ctx):
    """The first session makes the shop and lowers UI-1's count; the next puts it back."""
    n = lowers.n = getattr(lowers, "n", 0) + 1
    lowers.told = ctx["prompt"]
    if n == 1:
        return {"writes": {"src/a.txt": "OK", "tests/RegressionIndex.lua": INDEX % (3, 1, 2)},
                "commit": "UI-2: the shop; UI-1 has one line less, its price moved to UI-2", "final": DONE}
    return {"writes": {"tests/RegressionIndex.lua": INDEX % (4, 1, 2)}, "commit": "UI-2: the count again",
            "final": DONE}


@pytest.fixture(autouse=True)
def _count():
    lowers.n = 0


def events(c):
    return [{**e, "detail": json.loads(e["detail"] or "{}")} for e in c.store.q(
        "SELECT kind, detail FROM events WHERE task_id='UI-2' ORDER BY rowid")]


def state(c):
    return c.store.task("game", "UI-2")["state"]


def test_off_nobody_is_asked(tmp_path):
    c, P, f, seen, root = world(tmp_path, lowers, lambda *a: 1 / 0, setting="second_look = false")
    assert run_until(c, lambda: state(c) == S.COMPLETE)
    assert seen == [] and lowers.n == 1


def test_a_lowered_count_that_is_justified_passes_and_is_judged_once(tmp_path):
    c, P, f, seen, root = world(tmp_path, lowers, lambda p, n: said(True))
    assert run_until(c, lambda: state(c) == S.COMPLETE)
    [p] = seen
    assert "expects 3 passes instead of 4" in p and "its price moved to UI-2" in p and "build the shop" in p
    assert "UI-2: runs" not in p and "[2]" not in p
    [b] = [b for b in f.binds if b["role"] == "deep_reviewer" and b["session_id"].startswith("second-look-")]
    assert b["persona"] == "Foundry-Kilo-Opus" and b["purpose"] == "review"
    [e] = [e for e in events(c) if e["kind"] == "second_look"]
    assert e["detail"]["changes"] == 1 and e["detail"]["not_justified"] == 0


def test_what_it_does_not_accept_goes_back_and_the_sprint_repairs_it(tmp_path):
    c, P, f, seen, root = world(tmp_path, lowers, lambda p, n: said(False, why="UI-1 still sells it"))
    assert run_until(c, lambda: lowers.n == 2, limit=60)
    assert run_until(c, lambda: state(c) == S.COMPLETE)
    assert len(seen) == 1                               # nothing is lowered any more
    assert "expectPass = 4" in git(root, "show", "HEAD:tests/RegressionIndex.lua")
    assert "UI-1 still sells it" in lowers.told and "Put the expectation back" in lowers.told


def test_an_answer_that_skips_a_change_is_never_an_approval(tmp_path):
    c, P, f, seen, root = world(tmp_path, lowers, lambda p, n: '{"changes": []}')
    now = [1000.0]
    c.clock = lambda: now[0]
    for _ in range(60):
        c.tick()
        now[0] += SL.AGAIN_S
        if state(c) == S.BLOCKED:
            break
    assert state(c) == S.BLOCKED and len(seen) == SL.ERRORS_BEFORE_STOP
    assert "second reviewer" in c.store.task("game", "UI-2")["blocker"]


def test_without_an_independent_persona_the_sprint_stops_and_asks(tmp_path, monkeypatch):
    c, P, f, seen, root = world(tmp_path, lowers, lambda p, n: said(True))
    monkeypatch.setattr(SL, "reviewer", lambda *a: "")
    assert run_until(c, lambda: state(c) == S.BLOCKED)
    assert "second_look_persona" in c.store.task("game", "UI-2")["blocker"] and seen == []


def test_the_reviewer_is_no_author_and_not_the_lead(tmp_path):
    c, P, f, seen, root = world(tmp_path, lowers, lambda p, n: said(True))
    t = c.store.task("game", "UI-2")
    assert SL.reviewer(c, P, t) == "Foundry-Kilo-Opus"
    c.store.x("INSERT INTO sessions (session_id, project_id, task_id, run_id, role, persona, phase, status, "
              "data) VALUES ('s','game','UI-2','r','implementer','Foundry-Kilo-Opus','implement','done','{}')")
    assert SL.reviewer(c, P, t) == "Foundry-Kilo-Sonnet"
    from types import SimpleNamespace
    c.lead = SimpleNamespace(settings=lambda P_: {"persona": "foundry-kilo-sonnet"})
    assert SL.reviewer(c, P, t) == ""


# ------------------------------------------------------------------ what counts

def scan_of(tmp_path, *commits, full=False, lead=()):
    """commits: [(subject, {path: text or None})] on top of the base; the changes the scan lists."""
    c, P, f, seen, root = world(tmp_path, lambda ctx: {"final": "no"}, lambda *a: "")
    base = git(root, "rev-parse", "HEAD")
    for subject, files in commits:
        for path, text in files.items():
            p = root / path
            p.unlink() if text is None else p.write_text(text)
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", subject)
    t, head = c.store.task("game", "UI-2"), git(root, "rev-parse", "HEAD")
    found = SL.scan(P, "UI-2", base, head, {**SL.own_work(c, P, t, base, head), "lead": set(lead)})
    return found if full else [(x["file"].rsplit("/", 1)[-1], x["what"]) for x in found["items"]]


def others(monkeypatch, name="UI-9"):
    from foundry_coordinator import bookkeeping as BK
    monkeypatch.setattr(BK, "other_sprints", lambda store, P, t, base, head, subjects: {
        sha for sha, s in subjects if s.startswith(name)})


IX = "tests/RegressionIndex.lua"


@pytest.mark.parametrize("files,want", [
    ({IX: INDEX % (3, 1, 2)}, ["row UI-1: expects 3 passes instead of 4"]),
    ({IX: INDEX % ("nil", 1, 2)}, ["row UI-1: expects None passes instead of 4"]),
    ({IX: INDEX % (4, 2, 2)}, ["row UI-1: accepts 2 failures instead of 1"]),
    ({IX: (INDEX % (4, 1, 2)).replace(', "server.S.b()"', "")}, ["row UI-1: runs 1 steps instead of 2"]),
    ({IX: (INDEX % (4, 1, 2)).replace('{ "UI-1", "UI-2" }', '{ "UI-2" }')}, ["row subset ui: runs 1 steps instead of 2"]),
    ({IX: INDEX % (5, 1, 9)}, []),                                      # it expects more
    ({"tests/checks/UI-1_check.lua": OLD_CHECK * 2},
     ["a check of another sprint, or code several checks share, is changed"]),
    ({"tests/checks/UI-2_check.lua": OLD_CHECK.replace("price == 5", "true") * 2}, ["lines that check something are gone or changed"]),
    ({"tests/checks/UI-2_check.lua": OLD_CHECK * 3}, []),
    ({IX: (INDEX % (4, 1, 2)).replace("checks/UI-1_check", "checks/easy")}, ["row UI-1: changed: file"]),
    ({IX: (INDEX % (4, 1, 2)).replace("server.S.b()", "server.S.easy()")}, ["row UI-1: its steps are others"]),
    ({IX: INDEX % ("SOME_NAME", 1, 2)}, ["row UI-1: expects SOME_NAME passes instead of 4"]),
    ({IX: (INDEX % (4, 1, 2)).replace("return {", "entries[1].expectPass = 1\nreturn {")},
     ["row (the code beside the tables): changed: code"]),
    ({IX: "local entries = { [[ never closed"}, ["row UI-1: the row is gone", "row UI-2: the row is gone",
     "row subset ui: the row is gone", "row (the code beside the tables): the row is gone"]),
    ({"tests/checks/UI-2_check.lua": None}, ["the file is deleted"]),
    ({"tests/checks/UI-3_check.lua": OLD_CHECK, "src/a.txt": "two\n"}, []),      # new: it adds
])
def test_what_counts_as_lowered(tmp_path, files, want):
    assert [w for _, w in scan_of(tmp_path, ("UI-2: work", files))] == want


def test_a_line_swapped_in_the_checks_own_list_counts(tmp_path):
    a = 'M.EXPECTS = {\n    "the price",\n    "the total",\n}\nT.eq(1, 1)\n'
    got = scan_of(tmp_path, ("UI-2: a", {"tests/checks/UI-2_check.lua": a}))
    assert got == [("UI-2_check.lua", "lines that check something are gone or changed")]
    P = type("P", (), {"adapter": type("A", (), {"expected_lines": staticmethod(
        lambda path, text: SG.expects_list(text))})})
    assert SL._names(P, "x.lua", a) == ["the price", "the total"]


def test_a_row_another_sprint_changed_is_not_this_sprints(tmp_path, monkeypatch):
    others(monkeypatch)
    got = scan_of(tmp_path, ("UI-9: theirs", {IX: INDEX % (3, 1, 2)}), ("UI-2: mine", {IX: INDEX % (3, 1, 1)}))
    assert got == [("RegressionIndex.lua", "row UI-2: expects 1 passes instead of 2")]


def test_a_lowering_of_what_another_sprint_raised_or_added_counts(tmp_path, monkeypatch):
    others(monkeypatch)
    new = "tests/checks/UI-9_check.lua"
    got = scan_of(tmp_path, ("UI-2: a note", {IX: INDEX % (4, 1, 3)}),
                  ("UI-9: raised", {IX: INDEX % (6, 1, 3), new: OLD_CHECK * 3}),
                  ("UI-2: less", {IX: INDEX % (5, 1, 3), new: "-- nothing\n"}))
    assert got == [("RegressionIndex.lua", "row UI-1: expects 5 passes instead of 6"),
                   ("UI-9_check.lua", "a check of another sprint, or code several checks share, is changed")]


def test_what_was_put_back_is_not_listed(tmp_path):
    assert scan_of(tmp_path, ("UI-2: less", {IX: INDEX % (3, 1, 2)}), ("UI-2: x", {"src/a.txt": "2"}),
                   ("UI-2: back", {IX: INDEX % (4, 1, 2)})) == []


def test_what_a_merge_brought_in_is_not_this_sprints_but_an_edit_in_it_is(tmp_path, monkeypatch):
    from foundry_coordinator import bookkeeping as BK
    monkeypatch.setattr(BK._Range, "window", lambda self, t: None)           # no session ran here
    c, P, f, seen, root = world(tmp_path, lambda ctx: {"final": "no"}, lambda *a: "")
    base, main = git(root, "rev-parse", "HEAD"), git(root, "rev-parse", "--abbrev-ref", "HEAD")

    def commit(msg, path, text):
        (root / path).write_text(text)
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", msg)
    git(root, "checkout", "-q", "-b", "side")
    commit("lower, for a good reason", IX, INDEX % (2, 1, 2))
    git(root, "checkout", "-q", main)
    commit("UI-2: work", "src/a.txt", "two\n")
    git(root, "merge", "-q", "--no-edit", "side")
    t = c.store.task("game", "UI-2")
    look = lambda: [x["what"] for x in SL.scan(P, "UI-2", base, git(root, "rev-parse", "HEAD"), {      # noqa: E731
        **SL.own_work(c, P, t, base, git(root, "rev-parse", "HEAD")),
        "skip": {git(root, "rev-parse", "side")}})["items"]]
    assert look() == []
    (root / IX).write_text(INDEX % (1, 1, 2))                   # the merge itself takes one more off
    git(root, "commit", "-q", "-a", "--amend", "--no-edit")
    assert look() == ["row UI-1: expects 1 passes instead of 2"]


def test_a_check_the_sprint_made_counts_once_the_lead_lowered_it(tmp_path):
    new = "tests/checks/UI-2b_check.lua"
    more = INDEX.replace("}\nlocal subsets", """    { id = "NEW", file = "x", steps = { "a" }, expectPass = 8 },
}
local subsets""")
    work = [("UI-2: a check", {new: OLD_CHECK * 2, IX: more % (4, 1, 2)}),
            ("UI-2: less", {new: "-- nothing\n", IX: (more % (4, 1, 2)).replace("= 8", "= 5")})]
    assert scan_of(tmp_path / "a", *work) == []
    assert scan_of(tmp_path / "b", *work, lead={new, IX}) == [
        ("RegressionIndex.lua", "row NEW: expects 5 passes instead of 8"),
        ("UI-2b_check.lua", "the Lead changed it or approved the change")]


def test_a_long_change_is_shown_whole(tmp_path):
    p = "tests/checks/UI-1_check.lua"
    long = "".join(f"-- {i} {'x' * 90}\n" for i in range(200))
    found = scan_of(tmp_path, ("UI-2: hide", {p: long + "return\n"}), full=True)
    assert len(found["items"]) > 2 and "(part 2 of" in found["items"][1]["what"]
    assert "price == 5" in "".join(x["new"] for x in found["items"])


def test_the_plan_is_the_one_from_before_the_sprint_touched_it(tmp_path):
    c, P, f, seen, root = world(tmp_path, lambda ctx: {"final": "no"}, lambda *a: "")
    P.adapter.describe = lambda tid: TaskSpec("game", tid, "The shop", "x", [], data={"plan": "docs/P.md"})
    (root / "docs").mkdir(exist_ok=True)
    shas = []
    for msg, text in (("plans: UI-2", "UI-1 has 4 lines\n"), ("UI-2: x", "UI-1 has 3 lines now\n")):
        (root / "docs/P.md").write_text(text)
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", msg)
        shas.append(git(root, "rev-parse", "HEAD"))
    got = SL.plan_of(P, "UI-2", [(shas[1], {"docs/P.md"})], {}, shas[1])
    assert got["plan"] == "UI-1 has 4 lines\n" and "+UI-1 has 3 lines now" in got["what_the_sprint_changed_in_the_plan"]


def test_a_cut_answer_gets_more_room_and_a_broken_scan_never_approves(tmp_path, monkeypatch):
    asked = []

    class F:
        def chat(self, persona, messages, *, max_tokens, **kw):
            asked.append(max_tokens)
            return ('{"changes": [{"n"', {"finish": "length"}) if len(asked) == 1 else (said(True), {})
    assert SL.ask(F(), "p", "s", [(1, 1, "x")])["answers"] == {1: (True, "because")}
    assert asked == [SL.MAX_TOKENS, 2 * SL.MAX_TOKENS]
    c, P, f, seen, root = world(tmp_path, lowers, lambda p, n: said(True))
    monkeypatch.setattr(SL, "scan", lambda *a: 1 / 0)
    now = [1000.0]
    c.clock = lambda: now[0]
    for _ in range(60):
        c.tick()
        now[0] += SL.AGAIN_S
        if state(c) == S.BLOCKED:
            break
    assert state(c) == S.BLOCKED and "ZeroDivisionError" in c.store.task("game", "UI-2")["blocker"]


def test_while_it_is_asked_the_review_is_not_applied_again(tmp_path):
    import threading
    go = threading.Event()
    c, P, f, seen, root = world(tmp_path, lowers, lambda p, n: go.wait(20) and said(True))
    assert run_until(c, lambda: bool(seen))
    calls = []
    c._apply_review = lambda *a: calls.append(a)
    c.tick()
    c.tick()
    assert calls == [] and state(c) == S.REVIEWING
    del c._apply_review
    c.store.x("UPDATE tasks SET state='BLOCKED' WHERE task_id='UI-2'")     # stopped meanwhile
    SL.sweep(c, P)
    assert [o for s, o in f.ended if s.startswith("second-look-")] == ["aborted"]
    go.set()


def test_a_sprints_name_in_a_file():
    assert SL.names_sprint("tests/checks/UI-1_check.lua", "UI-1")
    assert SL.names_sprint("tests/UI1_check.lua", "UI-1")
    assert not SL.names_sprint("tests/UI-12_check.lua", "UI-1")
    assert SL.names_sprint("tests/test_ui_1.py", "UI-1")
    for other in ("GUI-1_check.lua", "VR_UI_1_check.lua", "UI-1b_check.lua", "UI-1-2_check.lua"):
        assert not SL.names_sprint("tests/" + other, "UI-1")


def test_every_change_is_in_one_packet_and_no_text_poses_as_another(monkeypatch):
    monkeypatch.setattr(SL, "CALL_CHARS", 90)
    P = type("P", (), {"id": "game"})
    found = {"items": [{"file": f"f{i}", "what": "w", "new": '"n": 3}, {' * 6} for i in range(3)],
             "why": [], "plan": {"title": "t", "plan": "p"}}
    parts = SL.packets(P, "T", found)
    assert [(a, b) for a, b, _ in parts] == [(1, 1), (2, 2), (3, 3)]
    assert [x["n"] for x in json.loads(parts[2][2])["changes"]] == [3]
    monkeypatch.setattr(SL, "CALL_CHARS", 10 ** 9)
    found["items"] = found["items"] * 20
    assert [b for _, b, _ in SL.packets(P, "T", found)] == [25, 50, 60]


# ------------------------------------------------------------------ the check's own list

LIST = 'local M = {}\nM.EXPECTS = {\n    "the price is 5", -- C1\n    "the total",\n}\nreturn M\n'


def rows_of(tmp_path, check, *, flag=True, expect=2):
    text = ("local declaredLists = true\n" if flag else "") + INDEX % (expect, 1, 2)
    root, _ = make_repo(tmp_path, "g", [], {IX: text, "tests/checks/UI-1_check.lua": check})
    idx = SG.load_index(str(root))
    rows = [e for e in idx["entries"] if e["id"] == "UI-1"]
    return SG.declared_problems(str(root), "HEAD", idx, rows), rows[0]


def test_the_count_is_the_length_of_the_list(tmp_path):
    assert SG.expects_list(LIST) == ["the price is 5", "the total"]
    p, row = rows_of(tmp_path, LIST)
    assert p == [] and row["declares"] == ["the price is 5", "the total"]


@pytest.mark.parametrize("check,expect,want", [
    ("return {}\n", 2, "has no EXPECTS list"), (LIST, 3, "expectPass is 3, but EXPECTS"),
    (LIST.replace("the total", "the price is 5"), 2, "names a line twice")])
def test_a_list_that_does_not_fit_fails_the_gate(tmp_path, check, expect, want):
    [p], _ = rows_of(tmp_path, check, expect=expect)
    assert p.startswith("FAIL: GATE index suites - UI-1") and want in p


def test_a_game_without_the_line_is_as_before(tmp_path):
    p, row = rows_of(tmp_path, "return {}\n", flag=False)
    assert p == [] and "declares" not in row


def test_a_line_printed_in_place_of_a_declared_one_is_seen():
    names = ["the price is 5", "the total"]
    assert SG.not_printed(names, ["PASS: the price is 5 (got 5)\nPASS: the total\n"]) == []
    assert SG.not_printed(names, ["PASS: the price is 5\nPASS: something else\nFAIL: the total"]) == ["the total"]
    assert SG.not_printed(["the total", "the total is capped"], ["PASS: the total is capped\nPASS: x"]) == ["the total"]


def test_a_row_without_studio_needs_no_list(tmp_path):
    root, _ = make_repo(tmp_path, "g", [], {IX: "local declaredLists = true\n" + INDEX % (2, 1, 2)})
    idx = SG.load_index(str(root))
    row = {**idx["entries"][0], "vm": "offstudio"}
    assert SG.declared_problems(str(root), "HEAD", idx, [row]) == [] and "declares" not in row


def test_a_missing_line_is_said_in_the_gates_lines_and_the_check_is_run_again(tmp_path, monkeypatch):
    check = LIST.replace("the total", "the sum")
    root, _ = make_repo(tmp_path, "g", [], {IX: "local declaredLists = true\n" + INDEX % (2, 1, 2),
                                            "tests/checks/UI-1_check.lua": check})
    monkeypatch.delenv("FOUNDRY_GATE_RESULTS", raising=False)
    g = SG.Gate(str(root), "T1", "calls")
    g.head, g.index = git(root, "rev-parse", "HEAD"), SG.load_index(str(root))
    said_, g.emit = [], lambda x: said_.append(x)
    row = {**g.index["entries"][0], "declares": ["the price is 5", "the sum"]}
    g._declared_lines({3: (row, 0)}, {3: "PASS: the price is 5\nPASS: other"})
    assert said_ == ["FAIL: GATE suite UI-1 - not printed as PASS, although its EXPECTS list names them: the sum"]
    [bad] = g.checks
    ok = SG.check("regression.UI-1", "PASS", "SUITE UI-1 pass=2 fail=0 expect=2 designedFails=0 VERDICT PASS")
    for rows, want in (([ok], ["UI-1"]), ([ok, bad], [])):
        g._store_verdicts = lambda s: [{"head": g.head, "checks": rows, "mode": "calls"}]      # noqa: B023
        assert g.carry_plan("UI-1", "x")["suites"] == want


def test_the_scripted_gate_compares_the_lines_too():
    import inspect
    assert "_declared_lines(mapping, results)" in inspect.getsource(SG._calls_lane)


def test_the_kits_checks_name_their_lines():
    kit = pathlib.Path(__file__).parents[2] / "kits/roblox/template"
    text = (kit / "tests/RegressionIndex.lua").read_text(encoding="utf-8")
    idx = SG.parse_regression_index(text)
    assert idx["declared"]
    for e in idx["entries"]:
        body = (kit / f"tests/{e['file']}.lua").read_text(encoding="utf-8")
        names = SG.expects_list(body)
        assert len(names) == e["expectPass"] and all(body.count(f'"{n}"') == 2 for n in names)
    tpl = (kit / "docs/playbooks/templates/check_template.lua").read_text(encoding="utf-8")
    assert SG.expects_list(tpl)


@pytest.mark.parametrize("setting,told", [("second_look = true", True), ("second_look = false", False)])
def test_the_lead_is_told_only_where_it_is_on(tmp_path, setting, told):
    from types import SimpleNamespace

    from foundry_coordinator.lead import LeadManager
    c, P, f, seen, root = world(tmp_path, lowers, lambda *a: "", setting=setting)
    me = SimpleNamespace(dossier=lambda *a: ("DOSSIER", "sha"), _save=lambda *a, **k: None, settings=lambda P: {},
                         _slot_text=lambda *a: "", _memory_text=lambda *a: "")
    text = LeadManager._lead_prompt(me, P, {"task_id": "UI-2"}, {"case_id": "c1"})
    assert ("second reviewer" in text) is told and "DOSSIER" in text


def test_the_router_takes_its_session(tmp_path):
    """The real registry, not the fake: it refuses a role it does not know."""
    from foundry_router.db import Database
    from foundry_router.orchestration import WorkRegistry
    WorkRegistry(Database(tmp_path / "a.sqlite")).bind({
        "session_id": "second-look-r1-abc", "project_id": "game", "task_id": "UI-2", "run_id": "r1",
        "role": SL.ROLE, "purpose": "review", "persona": "Foundry-Kilo-Opus"})


@pytest.mark.skipif(not shutil.which("powershell"), reason="no Windows PowerShell")
def test_both_gates_read_the_same_list(tmp_path):
    kit = pathlib.Path(__file__).parents[2] / "kits/roblox/template"
    src = (kit / "tools/gate.ps1").read_text(encoding="utf-8")
    fn = src[src.index("function Get-GateExpects"):src.index("# -Regression values:")]
    lists = {"a": LIST, "b": "M.EXPECTS={ 'one', \"two \\\"x\\\"\", -- a \"quote\" here\n  \"three\" }\n",
             "c": "return {}\n", "d": (kit / "docs/playbooks/templates/check_template.lua").read_text(encoding="utf-8")}
    for name, text in lists.items():
        (tmp_path / f"{name}.lua").write_text(text, encoding="utf-8")
    (tmp_path / "t.ps1").write_text(fn + "\nforeach ($n in 'a','b','c','d') { $r = Get-GateExpects "
                                    "(Join-Path $PSScriptRoot \"$n.lua\"); if ($null -eq $r) { \"$n none\" } "
                                    "else { \"$n \" + $r.Count } }\n", encoding="utf-8")
    out = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                          str(tmp_path / "t.ps1")], capture_output=True, text=True, timeout=60).stdout.split("\n")
    want = [f"{n} {'none' if SG.expects_list(t) is None else len(SG.expects_list(t))}" for n, t in lists.items()]
    assert [x.strip() for x in out if x.strip()] == want and want[:3] == ["a 2", "b 3", "c none"]
