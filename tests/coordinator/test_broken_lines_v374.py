"""[automation] broken_lines: lines of a finished sprint broken in a scratch copy; does a fast test see it?"""
import shutil
import subprocess
import time
from types import SimpleNamespace as NS

import pytest

from foundry_coordinator import broken_lines as BL
from foundry_coordinator import quality as Q
from foundry_coordinator import states as S
from foundry_coordinator.automation import set_live
from foundry_coordinator.projects.roblox import broken_lines as RB
from tests.coordinator.helpers import coordinator, make_repo, run_until, write_profile
from tests.coordinator.test_replayset_v374 import script

CODE = '''-- a == b in a comment
local M = {} -- x < 1
M.SIZE = 5
type Box = { n: number, on: true }
function M.f(a, b)
    print(a == b)
    if a == b then
        return "a < b"
    end
    local s = [[
    x == y
    ]]
    return not a, `n == {a}`
end
return M
'''


def test_only_code_is_broken_and_the_likeliest_mistake_first():
    got = {n: now for n, _, now in RB.broken(CODE, range(1, 40))}
    assert got == {3: "M.SIZE = 6", 7: "    if a ~= b then", 13: "    return a, `n == {a}`"}
    assert RB.broken(CODE, [1, 2, 6, 8, 11, 99]) == []
    assert [x[2] for x in RB.broken("local ok = a and b < 3\n", [1])] == ["local ok = a and b >= 3"]
    assert RB.code_only('x = "a\\"--" .. y --[==[ z\n]] ]==] q') .replace("\0", "") == "x =  .. y \n q"


def _git(root, *a):
    r = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.hooksPath=", "-c", "user.name=t", "-c",
                        "user.email=t@t", *a], cwd=root, check=True, capture_output=True, text=True)
    return r.stdout.strip()


@pytest.mark.skipif(not shutil.which("lune"), reason="lune is not on PATH")
def test_a_kit_game_is_tried_in_a_copy(tmp_path):
    from tests.test_roblox_kit_template import render
    root = render(tmp_path / "g", "rojo", False)
    f = root / "src/server/Services/SampleService.lua"
    text = f.read_text(encoding="utf-8")
    f.write_text("return {}\n", encoding="utf-8", newline="\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "a")
    base = _git(root, "rev-parse", "HEAD")
    f.write_text(text, encoding="utf-8", newline="\n")
    (root / "src/shared/Lonely.lua").write_text("return function(a)\n\treturn a == 1\nend\n", encoding="utf-8", newline="\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "b")
    head = _git(root, "rev-parse", "HEAD")
    a = NS(p=NS(workspace=str(root), id="game"), cfg={}, state_dir=str(tmp_path / "st"), _lune_timeout=lambda: 300,
           _env_names=lambda n: ["KITTEST_" + n, "GAME_" + n])
    files = ["src/server/Services/SampleService.lua", "src/shared/Lonely.lua", "docs/x.md"]
    got = RB.try_lines(a, base, head, files, 4)
    assert got["why"] == "", got
    assert {(r["path"], r["outcome"]) for r in got["rows"] if r["line"] == 0} == {("src/shared/Lonely.lua", "unread")}
    tried = [r for r in got["rows"] if r["line"]]
    assert len(tried) == 4 and any(r["outcome"] == "noticed" for r in tried)
    lines = text.split("\n")
    assert all(lines[r["line"] - 1].strip() == r["was"] != r["now"] for r in tried)
    # a real mistake is tried before another number, and the game's folder is as it was
    assert not any(r["was"].startswith("SampleService.M") for r in tried)
    assert _git(root, "status", "--porcelain") == "" and not (tmp_path / "st" / "broken-lines").exists()
    assert RB.try_lines(a, base, head, ["docs/x.md"], 4)["why"].startswith("it changed no line")
    # a suite that is red before anything is broken says nothing about the tests
    (root / "tests/lune/specs/Red.spec.luau").write_text(
        'return function(T)\n    T.test("w", function()\n        T.eq(1, 2)\n    end)\nend\n', encoding="utf-8", newline="\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "c")
    got = RB.try_lines(a, base, _git(root, "rev-parse", "HEAD"), files, 4)
    assert got["rows"] == [] and "does not pass in the copy" in got["why"]


@pytest.fixture
def w(tmp_path):
    script.n = 0
    tasks = [{"id": t, "title": t, "spec": "Write src/a.txt.", "scope": ["src/**"]} for t in ("T1", "T2")]
    root, _ = make_repo(tmp_path, "game", tasks)
    pf = write_profile(tmp_path, "game", root, extra="[automation]\nquality_records = true\n")
    c = coordinator(tmp_path, [pf], {"game": script})
    P = c.projects["game"]
    seen = []

    def finish(tid):
        c.approve("game", tid, [], "victor")
        assert run_until(c, lambda: c.store.task("game", tid)["state"] == S.COMPLETE, 120)

    def ticks(until, n=300):
        for _ in range(n):
            c.__dict__.pop("_broken_lines_at", None)     # as if EVERY_S went by
            BL.tick(c, P)
            if until():
                return True
            time.sleep(0.01)
        return False
    return NS(c=c, P=P, seen=seen, finish=finish, ticks=ticks)


def _rows(w):
    BL.migrate(w.c.store)
    return [dict(r) for r in w.c.store.q("SELECT * FROM broken_lines ORDER BY task_id, n")]


def test_a_sprint_that_finished_with_the_switch_on_is_tried_once(w):
    say = {"rows": [{"path": "src/a.lua", "line": 3, "was": "a == b", "now": "a ~= b", "outcome": "missed"},
                    {"path": "src/a.lua", "line": 9, "was": "1", "now": "2", "outcome": "noticed"},
                    {"path": "src/ui.lua", "line": 0, "was": "", "now": "", "outcome": "unread"}], "why": ""}

    def fake(base, head, files, n):
        w.seen.append((base != head, files, n))
        return say
    w.P.adapter.try_broken_lines = fake
    w.finish("T1")                                       # before the switch: never tried
    BL.tick(w.c, w.P)
    assert not w.seen and Q.build(w.c.store, w.P)["on"]
    set_live(w.P, "broken_lines", 3)
    assert not w.ticks(lambda: w.seen, 5)
    w.finish("T2")
    assert w.ticks(lambda: len(_rows(w)) == 3)
    assert w.seen == [(True, ["src/a.txt"], 3)], (w.seen, _rows(w))
    assert not w.ticks(lambda: len(w.seen) > 1, 10)      # once
    m = BL.measure(w.c.store, w.P, ["T1", "T2"])
    assert (m["value"], m["of"]) == (50.0, 2) and {p["label"]: p["n"] for p in m["parts"]}["not noticed"] == 1
    assert BL.measure(w.c.store, w.P, ["T1"]) is None
    assert [(x["task"], x["line"]) for x in BL.missed(w.c.store, w.P)] == [("T2", 3)]
    st = Q.testers(w.c.store, w.P)
    assert st["broken_on"] and st["broken"][0]["now"] == "a ~= b"
    assert "broken_lines" in [x["key"] for x in Q.build(w.c.store, w.P)["measures"]]


def test_a_run_whose_project_is_switched_off_blocks_no_other(w, tmp_path):
    import threading
    go, old = threading.Event(), tmp_path / "old"
    w.P.adapter.state_dir = str(old)
    (old / "broken-lines" / "g").mkdir(parents=True)

    def fake(*a):
        go.wait(20)
        return {"rows": [], "why": "it changed no line of code that can be broken"}
    w.P.adapter.try_broken_lines = fake
    set_live(w.P, "broken_lines", 3)
    BL.tick(w.c, w.P)
    assert not (old / "broken-lines").exists()           # left by a restart
    w.finish("T1")
    assert w.ticks(lambda: w.c.__dict__.get("_broken_lines"))
    set_live(w.P, "broken_lines", 0)
    go.set()
    other = NS(id="other", adapter=NS(), profile=w.P.profile, ws=w.P.ws)
    for _ in range(200):
        BL.tick(w.c, other)                              # its own project may not tick any more
        if not w.c.__dict__["_broken_lines"]:
            break
        time.sleep(0.01)
    assert w.c.__dict__["_broken_lines"] is None and len(_rows(w)) == 1
    parts = {p["label"]: p["n"] for p in BL.measure(w.c.store, w.P, ["T1"])["parts"]}
    assert parts["sprints with nothing to break"] == 1 and parts["sprints it could not be tried on"] == 0


def test_a_run_that_never_ends_or_fails_now_and_then_is_not_noticed(monkeypatch, tmp_path):
    a = NS(p=NS(workspace="w", id="g"), cfg={"lune": "lune"}, state_dir=str(tmp_path), _lune_timeout=lambda: 9,
           _env_names=lambda n: [n])
    monkeypatch.setattr(RB.lune_cache, "_git", lambda *x: NS(returncode=0, stdout="return a == b\n" * 4))
    monkeypatch.setattr(RB, "changed_lines", lambda *x: [1, 2, 3, 4])

    def copy(ws, rev, at):
        (tmp_path / "broken-lines/g/src").mkdir(parents=True)
        (tmp_path / "broken-lines/g/src/a.lua").write_bytes(b"return a == b\n" * 4)
    monkeypatch.setattr(RB, "copy_inputs", copy)
    monkeypatch.setattr(RB, "reads", lambda cache, at: {"src/a.lua"})
    said, most = ["pass", "hang", "fail", "pass", "fail", "fail", "pass"], []
    monkeypatch.setattr(RB, "_suite", lambda lune, at, env, t: most.append(t) or said.pop(0))
    got = RB.try_lines(a, "x", "y", ["src/a.lua"], 4)
    assert [r["outcome"] for r in got["rows"]] == ["hang", "noticed", "missed"] and not said
    assert most == [900] * len(most)


def test_a_spec_that_is_gone_reads_nothing(tmp_path):
    (tmp_path / "c/specs").mkdir(parents=True)
    (tmp_path / "g/tests/lune/specs").mkdir(parents=True)
    (tmp_path / "g/tests/lune/specs/A.spec.luau").write_text("")
    for n in ("A", "Gone"):
        (tmp_path / f"c/specs/{n}.spec.luau.json").write_text('{"deps": {"f:src/%s.lua": "1"}}' % n)
    assert RB.reads(str(tmp_path / "c"), str(tmp_path / "g")) == {"src/A.lua"}


def test_a_try_that_fails_is_kept_as_such_and_waits_for_no_one(w):
    def fake(*a):
        raise RuntimeError("no lune here")
    w.P.adapter.try_broken_lines = fake
    set_live(w.P, "broken_lines", 99)
    assert BL.count(w.P) == BL.MOST
    BL.tick(w.c, w.P)
    w.finish("T1")
    w.c.bg_checks.running = lambda: [{"key": "x"}]       # a sprint's checks have the processor
    assert not w.ticks(lambda: _rows(w), 5)
    w.c.bg_checks.running = lambda: []
    assert w.ticks(lambda: _rows(w))
    [r] = _rows(w)
    assert r["outcome"] == "" and "no lune here" in r["why"]
    m = BL.measure(w.c.store, w.P, ["T1"])
    assert m["value"] is None and "no lune here" in m["parts"][-1]["label"] and m["parts"][-1]["n"] == 1
    # off: a later "on" starts afresh
    set_live(w.P, "broken_lines", 0)
    BL.tick(w.c, w.P)
    assert not w.c.store.meta("broken_lines_since:game")
