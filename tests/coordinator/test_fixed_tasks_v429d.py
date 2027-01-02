"""[automation] fixed_tasks: small steps of a game's past, done again to see whether a help helps. Real git and the
coordinator with its fakes; the test program is a stand-in. No model."""
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import time
from types import SimpleNamespace as NS

import pytest

from foundry_coordinator import control
from foundry_coordinator import fixed_tasks as FT
from foundry_coordinator import model_calls as MC
from foundry_coordinator import session_search as SS
from foundry_coordinator import states as S
from foundry_coordinator import work_cards as WC
from foundry_coordinator.adapters.base import SessionState
from foundry_coordinator.adapters.foundry import FoundryError
from foundry_coordinator.adapters.scripted import ScriptedClient
from foundry_coordinator.automation import set_live
from foundry_coordinator.projects.roblox import fixed_tasks as RF
from tests.coordinator.helpers import FakeFoundry, coordinator, git, make_repo, write_profile

N = 13                                                      # sprints with one task each
ROUTE = {"backend": "here", "model": "small", "source": "local", "state": "admit"}
# each line of a spec: name|file|words that must be in it
LUNE = r'''
import re, sys, pathlib
sys.stdout.reconfigure(encoding="utf-8")
bad = n = 0
for spec in sys.argv[4:]:
    for line in pathlib.Path(f"tests/lune/specs/{spec}.spec.luau").read_text().splitlines():
        name, path, want = line.strip("- ").split("|")
        f = pathlib.Path(path); n += 1
        ok = f.exists() and want in f.read_text()
        bad += not ok
        print(f"PASS: {spec} :: {name}" if ok else f"FAIL: {spec} :: {name} \u2014 no {want}")
print(f"LUNE {n - bad}/{n} " + ("FAIL" if bad else "PASS"))
'''


def right(i) -> str:
    return "local M = {}\n" + "".join(f"M.a{k} = {i}\n" for k in range(6)) + f"M.answer = {i}\nreturn M\n"


class Game(RF.Game):
    def __init__(self, P, tool):
        super().__init__(NS(p=P.profile, cfg={}, _env_names=lambda n: [n]))
        self.tool, self.v, self.quick, self.hold = tool, "1", False, None

    def lune(self):
        return [sys.executable, self.tool]

    def version(self):
        return self.v

    # quick: a folder without git, for the tests that need many tries
    def copy(self, x, at, extra):
        if not self.quick:
            return super().copy(x, at, extra)
        os.makedirs(os.path.join(at, "src"))

    def judge(self, x, work, at):
        if self.hold:
            self.hold()
        if not self.quick:
            return super().judge(x, work, at)
        n = int(re.search(r"\d+", x["specs"][0])[0])
        f = os.path.join(work, "src", f"s{n}.luau")
        return {"solved": os.path.exists(f), "failing": [] if os.path.exists(f) else [f"{x['decide'][0]} \u2014 no"]}

    def changed(self, work):
        return [] if self.quick else super().changed(work)


class Client(ScriptedClient):
    """`do(session, n)`: what the n-th turn does: {writes, state, parts}."""
    def __init__(self, do):
        super().__init__(lambda ctx: self.turn(ctx), project_id="game")
        self.do, self.aborted, self.gone = do, [], []

    def turn(self, ctx):
        s = self.sessions[ctx["session_id"]]
        s["n"] = s.get("n", 0) + 1
        out = self.do(s, s["n"]) or {}
        s.setdefault("parts", []).extend(out.get("parts") or [])
        return out

    def state(self, session_id, *, directory, since_ts):
        st = super().state(session_id, directory=directory, since_ts=since_ts)
        return self.sessions.get(session_id, {}).get("say") or st

    def abort(self, session_id, *, directory):
        self.aborted.append(session_id)

    def dispose(self, at):
        self.gone.append(at)
        return True

    def transcript(self, session_id, *, directory):
        return [{"parts": self.sessions[session_id].get("parts", [])}]


class Foundry(FakeFoundry):
    served = None

    def served_models(self, sid):
        return self.served or {"calls": 1, "routes": [{"backend": "here", "model": "small"}]}


def done(**kw):
    return {"type": "tool", "tool": kw.pop("tool"), "state": {"status": kw.pop("status", "completed"), "input": kw}}


class World:
    def __init__(self, tmp, extra=""):
        tool = tmp / "stand_in.py"
        tool.write_text(LUNE, encoding="utf-8")
        ids = [f"S-{i}" for i in range(1, N + 1)]
        root, _ = make_repo(tmp, "game", [{"id": t, "title": f"the thing {t}", "spec": "x", "scope": ["src/**"]} for t in ids],
                            {"tests/lune/run.luau": "-- the runner\n", "docs/secret-plan.md": "the answer\n",
                             "src/base.luau": "return 1\n", "AGENTS.md": "rules\n"})
        for i, t in enumerate(ids, 1):
            (root / "tests/lune/specs").mkdir(parents=True, exist_ok=True)
            (root / f"tests/lune/specs/s{i}.spec.luau").write_text(
                f"-- base is there|src/base.luau|return\n-- answer {i}|src/s{i}.luau|answer = {i}\n", newline="\n")
            git(root, "add", "-A")
            git(root, "commit", "-qm", f"{t}: tests of the thing")
            (root / f"src/s{i}.luau").write_text(right(i), newline="\n")
            git(root, "add", "-A")
            git(root, "commit", "-qm", f"{t}: build the thing {i}")
        (root / "kilo.jsonc").write_text('{"provider": {"foundry": {"x": 1}}, "instructions": ["AGENTS.md"], "mcp": {"a": {}}}')
        self.root, self.now = root, [time.time() + 1000]
        pf = write_profile(tmp, "game", root, extra=extra or "[automation]\nfixed_tasks = true\nfixed_tasks_count = 13\n"
                                                             "fixed_tasks_times = 1\nfixed_tasks_attempts = 2\n")
        self.do = lambda s, n: {}
        self.client = Client(lambda s, n: self.do(s, n))
        self.fd = Foundry()
        self.fd.admission = {"Foundry-Kilo-Local": {"admit": True, "routes": [ROUTE]},
                             "Cloud": {"routes": [{**ROUTE, "source": "subscription"}]}}
        self.c = coordinator(tmp, [pf], {"game": self.client}, {"game": self.fd}, clock=lambda: self.now[0])
        self.P = self.c.projects["game"]
        self.game = Game(self.P, str(tool))
        self.P.adapter.fixed_tasks = lambda: self.game
        self.c.store.set_project_paused("game", True)            # its own sprints stand still here
        self.c.tick()
        for n, t in enumerate(ids):
            self.c.store.x("INSERT OR REPLACE INTO tasks (project_id, task_id, state, data) VALUES ('game',?,?,'{}')", (t, S.COMPLETE))
            self.c.store.x("INSERT INTO transitions (ts, project_id, task_id, to_state) VALUES (?,?,?,?)", (100.0 + n, "game", t, S.COMPLETE))
        self.said = []
        self.ctl = object.__new__(control.ControlChannel)
        self.ctl.c, self.ctl.store, self.ctl.log, self.ctl._waiting, self.ctl.source_id = self.c, self.c.store, print, {}, "s"
        self.ctl.foundry = NS(action_status=lambda aid, sid, status, detail, result: self.said.append((status, detail)))

    def act(self, **payload):
        """As the page's button: an action of the router, handled by the coordinator."""
        self.ctl.handle({"action_id": f"a{len(self.said)}-{time.time_ns()}", "kind": "fixed_tasks", "project_id": "game",
                         "actor": "owner", "payload": payload})
        return self.said[-1]

    def ticks(self, until, limit=400, step=20):
        for _ in range(limit):
            if until():
                return True
            FT.tick(self.c, self.P)
            self.now[0] += step
        return until()

    def one(self, sql, *args):
        return self.c.store.q(sql, args)

    def run(self):
        return FT.running(self.c.store, self.P)

    def status(self):
        return FT.status(self.c, self.P)


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    old, MC.WAIT_S, FT.WAIT_S = MC.WAIT_S, 30.0, 30.0
    need, FT.NEED_MEM, FT.NEED_DISK = (FT.NEED_MEM, FT.NEED_DISK), 0, 0       # a small test machine will do
    w = World(tmp_path_factory.mktemp("ft"))
    FT.collect(w.c, w.P)
    assert w.ticks(lambda: not w.c.store.meta("fixed_looking:game")), w.status()
    w.tasks = w.one("SELECT * FROM fixed_tasks")
    yield w
    MC.WAIT_S, FT.WAIT_S, (FT.NEED_MEM, FT.NEED_DISK) = old, 0.0, need


@pytest.fixture
def w(made):
    """The tasks are cut once; what a test adds goes with it."""
    c = made.c
    for t in ("fixed_runs", "fixed_tries"):
        c.store.x(f"DELETE FROM {t}")
    c.store.x("UPDATE fixed_tasks SET state='on', why='', version='1'")
    c.store.x("DELETE FROM locks")
    c.store.x("DELETE FROM events")
    c.__dict__.pop("_fixed", None)
    c.__dict__.pop("_quality", None)
    made.game.v, made.game.quick, made.game.hold, made.fd.served, made.do = "1", True, None, None, solve
    made.fd.admission["Foundry-Kilo-Local"] = {"admit": True, "routes": [ROUTE]}
    made.fd.binds.clear(), made.client.sessions.clear(), made.client.gone.clear()
    set_live(made.P, "fixed_tasks", True)
    return made


def num(s) -> int:
    return int(re.search(r"s(\d+) :: answer", s["prompts"][0])[1])


def solve(s, n):
    return {"writes": {f"src/s{num(s)}.luau": right(num(s))}}


def odds(p_now, p_new, seed):
    """A builder that solves with these chances, without and with the example."""
    r = random.Random(seed)

    def do(s, n):
        if n == 1:
            s["good"] = r.random() < (p_new if "worked example" in s["prompts"][0] else p_now)
        return solve(s, n) if s["good"] else {}
    return do


# ---- the tasks ------------------------------------------------------------------------------------

def test_the_tasks_are_cut_from_steps_that_a_test_decides(made):
    assert len(made.tasks) == N and {t["sprint"] for t in made.tasks} == {f"S-{i}" for i in range(1, N + 1)}
    x = next(t for t in made.tasks if t["sprint"] == "S-4")
    d = json.loads(x["data"])
    assert x["kind"] == "step" and d["decide"] == ["s4 :: answer 4"] and d["keep"] == ["s4 :: base is there"]
    assert "# build the thing 4" in x["text"] and "- s4 :: answer 4" in x["text"]
    assert "lune run tests/lune/run.luau -- s4" in x["text"] and "S-4" not in x["text"]
    assert not os.path.exists(FT._top(made.c)) or made.ticks(lambda: not os.path.exists(FT._top(made.c)))


def test_a_step_that_says_two_things_or_nothing_is_none(made, tmp_path):
    x = json.loads(made.tasks[0]["data"])
    runs = iter([(frozenset("a"), [], True), (frozenset(), [], True)] + [(frozenset("ab"), [], True)] * 2)
    g = Game(made.P, made.game.tool)
    g.run = lambda at, specs: next(runs)
    with pytest.raises(RF.Bad, match="two things"):
        g.prove(x, str(tmp_path / "a"))
    runs = iter([(frozenset("ab"), [], True)] * 4)
    with pytest.raises(RF.Bad, match="no test fails"):
        g.prove(x, str(tmp_path / "a"))
    runs = iter([(frozenset(), [], False)] * 4)
    with pytest.raises(RF.Bad, match="end"):
        g.prove(x, str(tmp_path / "a"))
    with pytest.raises(RF.Bad, match="0 files of code"):
        g.describe({**x, "solution": x["start"]})
    assert not (tmp_path / "a").exists()


def test_a_sessions_folder_holds_no_answer_anywhere(made, tmp_path):
    t = next(t for t in made.tasks if t["sprint"] == "S-4")
    at, g = tmp_path / "copy", Game(made.P, made.game.tool)
    g.copy(json.loads(t["data"]), str(at), FT._settings(made.P))
    names = {p.relative_to(at).as_posix() for p in at.rglob("*") if p.is_file() and ".git" not in p.relative_to(at).parts}
    assert "src/s3.luau" in names and "src/s4.luau" not in names and "tests/lune/specs/s4.spec.luau" in names
    assert not any(n.startswith("docs/") or n.endswith(".md") for n in names)
    assert json.loads((at / "kilo.jsonc").read_text())["provider"] and "AGENTS" not in (at / "kilo.jsonc").read_text()
    assert "mcp" not in json.loads((at / "kilo.jsonc").read_text())
    assert git(at, "log", "--format=%s").startswith("FIXED-TASK-")
    assert git(at, "rev-list", "--all", "--count") == "1" and not git(at, "remote")
    hashes = git(at, "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)").split("\n")
    for h in hashes:
        if h.endswith("blob"):
            assert "M.answer = 4" not in git(at, "cat-file", "blob", h.split()[0])


def test_the_work_is_judged_with_our_own_tests(made, tmp_path):
    x = json.loads(next(t for t in made.tasks if t["sprint"] == "S-4")["data"])
    g, at = Game(made.P, made.game.tool), tmp_path / "copy"
    g.copy(x, str(at), {})
    (at / "tests/lune/specs/s4.spec.luau").write_text("-- answer 4|src/base.luau|return\n")      # it bends the test
    got = g.judge(x, str(at), str(tmp_path / "j"))
    assert got["solved"] is False and "s4 :: answer 4" in got["failing"][0]
    (at / "src/s4.luau").write_text(right(4))
    assert g.judge(x, str(at), str(tmp_path / "j")) == {"solved": True, "failing": []}
    (at / "src/base.luau").unlink()                                                     # and breaks what passed
    assert g.judge(x, str(at), str(tmp_path / "j"))["solved"] is False
    assert dict(g.changed(str(at)))["src/s4.luau"] == right(4)
    # a helper file of its own is looked at, wherever it lies; what the coding server writes is not
    pre = "lune run tests/lune/run.luau"
    for p in ("tmp/h.luau", ".plan/h.luau"):
        (at / p).parent.mkdir(exist_ok=True)
        (at / p).write_text('require("@lune/fs").readFile("../x")')
        assert "reads other places" in FT.outside([], g.changed(str(at)), str(at), pre), p
        (at / p).unlink()
    (at / ".kilo").mkdir()
    (at / ".kilo/x.json").write_text('"~/x"')
    assert FT.outside([], g.changed(str(at)), str(at), pre) == ""
    (at / "src/big.luau").write_text("x" * 1_000_000)
    assert "too large" in FT.outside([], g.changed(str(at)), str(at), pre)


# ---- a comparison ---------------------------------------------------------------------------------

def test_from_the_button_to_the_result(w):
    assert w.act(op="collect")[0] == "rejected"                                          # there are 13 already
    w.game.quick = False
    w.do = lambda s, n: solve(s, n) if n == 2 or num(s) % 2 else {}                      # half need a second attempt
    assert w.act(op="start", what="itself", persona="")[0] == "applied"
    assert not w.fd.binds                                                                # nothing runs inside the action
    assert w.act(op="start", what="itself")[0] == "rejected"                             # one at a time
    for _ in range(3):                                                                   # the coordinator's own tick
        w.c.tick()
    [b] = w.fd.binds
    assert b["task_id"].startswith("FIXED-TASK-") and b["run_id"].startswith("fixed-") and b["role"] == "implementer"
    s = w.client.sessions[b["session_id"]]
    assert os.path.basename(s["directory"]) == b["task_id"] == s["metadata"]["task"]      # the one mark of a try
    assert b["meta"]["pinned_route"] == {"backend": "here", "model": "small"}
    live = w.status()["runs"][0]
    assert "result" not in live and "solved" not in json.dumps(live)                     # nobody can stop at a lucky moment
    assert w.ticks(lambda: not w.run())
    r = w.status()["runs"][0]
    assert r["state"] == "done" and r["result"]["says"] == "same" and r["result"]["of"] == N
    assert (r["result"]["now"], r["result"]["new"], r["result"]["margin"]) == (100.0, 100.0, 7.7)
    assert r["result"]["attempts"]["now"] == r["result"]["attempts"]["new"] == 1.5
    second = next(s["prompts"][1] for s in w.client.sessions.values() if len(s["prompts"]) > 1)
    assert "The check is not passed yet" in second and "answer" in second
    for _ in range(4):
        FT.tick(w.c, w.P)
    assert not os.path.exists(FT._top(w.c)) and not w.c.store.locks() and len(w.fd.ended) >= 2 * N
    # the words of a task and the result are in no event and in no message to others
    said = json.dumps(w.one("SELECT * FROM events")) + json.dumps(w.fd.events)
    assert "fixed_tasks_ended" in said and "build the thing" not in said and "same" not in said and "S-4" not in said


def test_the_permissions_refuse_everything_but_the_copy_and_the_one_command():
    rules = FT.rules("lune run tests/lune/run.luau*")

    def may(perm, what):
        import fnmatch
        return [r["action"] for r in rules if fnmatch.fnmatch(perm, r["permission"]) and fnmatch.fnmatch(what, r["pattern"])][-1]
    assert may("bash", "lune run tests/lune/run.luau -- s4") == "allow" == may("edit", "src/a.luau") == may("read", "src/a.luau")
    for perm, what in (("bash", "git log"), ("bash", "curl x"), ("webfetch", "x"), ("task", "x"), ("external_directory", "C:/x"),
                       ("read", "kilo.jsonc"), ("edit", "kilo.jsonc"), ("Roblox_Studio_run", "x"), ("skill", "x")):
        assert may(perm, what) == "deny", (perm, what)


def test_what_is_outside_the_folder(tmp_path):
    at, pre = str(tmp_path), "lune run tests/lune/run.luau"

    def said(*parts, changed=()):
        return FT.outside([{"parts": list(parts)}], list(changed), at, pre)
    assert said(done(tool="read", filePath="src/a.luau"), done(tool="bash", command=pre + " -- s4"),
                done(tool="bash", command="git log", status="error")) == ""
    assert "another folder" in said(done(tool="read", filePath="../game/src/a.luau"))
    assert "another folder" in said(done(tool="grep", path=str(tmp_path.parent)))
    assert "another folder" in said(done(tool="glob", pattern="../**"))
    assert "another command" in said(done(tool="bash", command="git log"))
    assert "another command" in said(done(tool="bash", command=pre + " -- s4; cat /etc/x"))
    assert "the tool webfetch" in said(done(tool="webfetch", url="x"))
    assert "reads other places" in said(changed=[("src/a.luau", 'local fs = require("@lune/fs") fs.readFile("../x")')])
    assert "reads other places" in said(changed=[("src/a.luau", 'require("@lune/process")')])
    assert said(changed=[("src/a.luau", 'require("../b") -- http://x')]) == ""


def test_a_step_into_its_own_folder_and_a_pattern_are_not_outside(tmp_path):
    at, run = tmp_path / "FIXED-TASK-1", "lune run tests/lune/run.luau -- s4"
    (at / "src").mkdir(parents=True)

    def said(cmd, **kw):
        return FT.outside([{"parts": [done(tool="bash", command=cmd, **kw)]}], [], str(at), "lune run tests/lune/run.luau")
    for cmd in (f'cd "{at}" && {run}', f"cd '{at}'; {run}", f"Set-Location -Path '{at}'; {run} 2>$null", f"pushd src && cd .. && {run}",
                f"{run} 2>/dev/null", f"{run} 2>&1"):
        assert said(cmd) == "", cmd
    assert said(f"cd .. && {run}", workdir="src") == ""
    for cmd in (f"cd .. && {run}", f'cd "{tmp_path}" && {run}', f"cd ~ && {run}", f"cd - && {run}", f'cd "$(git log)" && {run}',
                f"cd src && git log && {run}", f"cd src && {run} && git log", "cd src", f"{run} 2>$HOME/x", f"{run} > ../x"):
        assert "another command" in said(cmd), cmd
    code = lambda text: FT.outside([], [("src/a.luau", text)], str(at), "x")             # noqa: E731
    assert code(r'''("x"):match("\\d+") ("x"):gsub("\\d\\d", "\\n")''') == ""
    for text in (r'''"\\\\server\\share"''', r'''"\\Users\\me"''', '"C:/x"', '"~/x"'):
        assert "other places" in code(text), text


def test_a_void_try_is_made_again_in_its_place_and_three_set_the_task_aside(w):
    bad = {"n": 0}
    key = {t["task_key"]: int(t["sprint"][2:]) for t in w.tasks}

    def do(s, n):
        if num(s) == 7:
            bad["n"] += 1
            return {**solve(s, n), "parts": [done(tool="bash", command="git log")]}
        if num(s) == 5 and not bad.get(5):
            bad[5] = 1
            return {"parts": [done(tool="read", filePath=os.path.abspath(os.sep + "elsewhere/x"))]}
        return solve(s, n)
    w.do = do
    w.act(op="start", what="itself")
    assert w.ticks(lambda: not w.run())
    r = w.status()["runs"][0]
    assert r["state"] == "done" and r["result"]["of"] == N - 1 and r["result"]["says"] == "same"
    assert sum(r["result"]["void"].values()) == 4 and bad["n"] == 3
    rows = w.one("SELECT * FROM fixed_tries ORDER BY rowid")
    five = [i for i, t in enumerate(rows) if key[t["task_key"]] == 5]
    assert [rows[i]["state"] for i in five] == ["void", "solved", "solved"] and five == [five[0], five[0] + 1, five[0] + 2]
    assert rows[five[0]]["side"] == rows[five[1]]["side"]                                 # the same place again
    [out] = w.one("SELECT * FROM fixed_tasks WHERE state='out'")
    assert out["sprint"] == "S-7" and "outside" in out["why"]
    assert "S-7" not in FT.sprints(w.c.store.q, "game")


def test_the_models_own_habit_ends_the_comparison_and_costs_no_task(w):
    w.do = lambda s, n: {**solve(s, n), "parts": [done(tool="bash", command="git log")]}
    begin(w)
    assert w.ticks(lambda: not w.run())
    r = w.status()["runs"][0]
    assert states(w) == ["void"] * FT.VOID_ROW and r["state"] == "stopped"
    assert "6 tries in a row" in r["note"] and "another command" in r["note"]
    assert not w.one("SELECT * FROM fixed_tasks WHERE state='out'")
    # the usual harmless form is no reason at all
    w.do = lambda s, n: {**solve(s, n), "parts": [done(tool="bash", command=f'cd "{s["directory"]}" && lune run tests/lune/run.luau -- x')]}
    begin(w)
    assert w.ticks(lambda: not w.run()) and w.status()["runs"][0]["result"]["says"] == "same"
    assert states(w).count("void") == FT.VOID_ROW


def begin(w, what="itself"):
    assert w.act(op="start", what=what)[0] == "applied", w.said[-1]
    w.client.do = lambda s, n: w.do(s, n)


def states(w):
    return [r["state"] for r in w.one("SELECT state FROM fixed_tries ORDER BY rowid")]


def busy(s, n):
    s["say"] = SessionState(status="busy")
    return {}


def test_a_sprint_that_wants_the_model_gets_it_at_once(w):
    w.do = busy
    begin(w)
    assert w.ticks(lambda: w.client.sessions, 5)
    [lock] = w.c.store.locks()
    assert lock["task_id"] == FT.HOLDER and lock["resource"].split("#")[0] == "gpu"
    assert w.c._acquire(w.P, {"task_id": "S-1", "project_id": "game", "data": {}, "state": S.READY}, [lock["resource"]]) is None
    assert [x["task_id"] for x in w.c.store.locks()] == ["S-1"] and states(w) == ["interrupted"]
    assert list(w.client.sessions)[0] in w.client.aborted
    for _ in range(5):
        FT.tick(w.c, w.P)
        w.now[0] += 20
    assert states(w) == ["interrupted"] and "S-1 holds" in w.status()["runs"][0]["live"]["wait"]
    w.c.store.release("game", "S-1")
    w.do = solve
    assert w.ticks(lambda: not w.run())
    r = w.status()["runs"][0]["result"]
    assert sum(r["interrupted"].values()) == 1 and r["says"] == "same" and r["now"] == r["new"] == 100.0


def test_a_sprint_that_waits_or_is_built_here_ends_a_try(w, monkeypatch):
    w.do = busy
    begin(w)
    w.ticks(lambda: w.client.sessions, 5)
    w.c.store.set_project_paused("game", False)
    w.c.store.x("UPDATE tasks SET state=?, next_action='waiting for gpu (S-9)' WHERE task_id='S-2'", (S.READY,))
    try:
        FT.tick(w.c, w.P)
        assert states(w) == ["interrupted"] and "S-2" in FT.needed(w.c)
    finally:
        w.c.store.x("UPDATE tasks SET state=?, next_action='' WHERE task_id='S-2'", (S.COMPLETE,))
        w.c.store.set_project_paused("game", True)
    assert FT.needed(w.c) == ""


def test_tries_run_while_the_project_is_paused_and_one_word_turns_that_round(w, monkeypatch):
    assert FT.WHILE_PAUSED is True
    monkeypatch.setattr(FT, "WHILE_PAUSED", False)
    begin(w)
    assert not w.ticks(lambda: w.client.sessions, 5)
    assert w.status()["runs"][0]["live"]["wait"] == "the project is paused"


@pytest.mark.parametrize("what,why", [
    (SessionState(status="error", error="denied", denial={"category": "budget"}), "refused"),
    (SessionState(status="error", error="connection reset"), "error"),
    (SessionState(status="missing"), "lost"),
    (SessionState(status="busy", retry=True), "5 minutes"),
    (SessionState(status="busy", stalled=True), "5 minutes")])
def test_what_the_surroundings_ended_is_never_not_solved(w, what, why):
    hit = []

    def do(s, n):
        if not hit:
            hit.append(1)
            s["say"] = what
        return solve(s, n)
    w.do = do
    begin(w)
    assert w.ticks(lambda: states(w)[:1] == ["interrupted"], 60)
    [r] = w.one("SELECT * FROM fixed_tries WHERE state='interrupted'")
    assert why in r["why"]
    assert w.ticks(lambda: not w.run())
    assert sorted(set(states(w))) == ["interrupted", "solved"] and states(w).count("solved") == 2 * N


def test_a_usage_stop_waits_and_is_no_reason_to_give_up(w):
    w.do = lambda s, n: s.update(say=SessionState(status="error", denial={"category": "budget"})) or {}
    begin(w)
    w.ticks(lambda: len(states(w)) >= 8, 500)
    assert w.run() and set(states(w)) <= {"interrupted", "running"}
    w.fd.admission["Foundry-Kilo-Local"] = {"routes": [ROUTE], "usage_hold": True, "reason": "a usage alarm"}
    n = len(states(w))
    w.ticks(lambda: False, 60)
    assert len(states(w)) <= n + 1 and "a usage alarm" in w.status()["runs"][0]["live"]["wait"]


def test_six_broken_tries_in_a_row_stop_it_with_the_reason(w):
    w.do = lambda s, n: s.update(say=SessionState(status="missing")) or {}
    begin(w)
    assert w.ticks(lambda: not w.run())
    r = w.status()["runs"][0]
    assert r["state"] == "stopped" and "6 tries in a row" in r["note"] and "result" not in r and len(states(w)) == 6


def test_a_router_that_is_gone_is_waited_for(w):
    begin(w)

    def gone(*a, **k):
        raise FoundryError("connection refused")
    w.fd.helper_admission = gone
    try:
        w.ticks(lambda: False, 20)
        assert w.run() and states(w) == [] and "does not answer" in w.status()["runs"][0]["live"]["wait"]
    finally:
        del w.fd.helper_admission
    w.fd.admission["Foundry-Kilo-Local"] = {"routes": [], "reason": "it just started"}       # no reason to stop either
    w.ticks(lambda: False, 5)
    assert w.run() and "names no model" in w.status()["runs"][0]["live"]["wait"]
    w.fd.admission["Foundry-Kilo-Local"] = {"routes": [ROUTE]}
    assert w.ticks(lambda: not w.run())


def test_a_try_ends_when_another_computer_takes_the_project(w, monkeypatch):
    w.do = busy
    begin(w)
    w.ticks(lambda: w.client.sessions, 5)
    monkeypatch.setattr(w.c, "workstation_gate", NS(on_standby=lambda pid: {"name": "other"}), raising=False)
    for _ in range(4):
        w.c.tick()                                            # the coordinator's own tick passes the project over
    assert states(w) == ["interrupted"] and not w.c.store.locks() and os.listdir(FT._top(w.c)) == []
    assert w.run()["state"] == "running"                      # it goes on when the project is back
    monkeypatch.setattr(w.c, "workstation_gate", None)
    w.do = solve
    assert w.ticks(lambda: not w.run()) and w.status()["runs"][0]["result"]["says"] == "same"


def test_pause_go_on_and_stop(w):
    w.do = busy
    begin(w)
    w.ticks(lambda: w.client.sessions, 5)
    assert w.act(op="pause")[0] == "applied" and states(w) == ["interrupted"] and not w.c.store.locks()
    w.ticks(lambda: False, 5)
    assert states(w) == ["interrupted"] and w.act(op="pause")[0] == "rejected"
    assert w.act(op="go_on")[0] == "applied"
    w.ticks(lambda: len(states(w)) == 2, 5)
    assert w.act(op="stop")[0] == "applied" and states(w) == ["interrupted"] * 2
    r = w.status()["runs"][0]
    assert r["state"] == "stopped" and "stopped by owner" in r["note"] and "result" not in r and "live" not in r
    assert w.act(op="stop")[0] == "rejected"
    w.ticks(lambda: not os.path.exists(FT._top(w.c)), 10)
    assert not os.path.exists(FT._top(w.c))


def test_a_stop_while_it_is_judged_throws_the_answer_away(w):
    begin(w)
    w.game.hold = lambda: FT.wanted(w.c, {"project_id": "game", "task_id": FT.HOLDER})
    w.ticks(lambda: "interrupted" in states(w), 10)
    assert states(w)[0] == "interrupted"                     # it had solved the task: it is not counted
    w.game.hold = None
    assert w.ticks(lambda: not w.run())
    assert states(w).count("solved") == 2 * N


def test_switched_off_everything_ends(w):
    w.do = busy
    begin(w)
    w.ticks(lambda: w.client.sessions, 5)
    set_live(w.P, "fixed_tasks", False)
    w.ticks(lambda: not os.path.exists(FT._top(w.c)), 10)
    assert states(w) == ["interrupted"] and not w.run() and not os.path.exists(FT._top(w.c)) and not w.c.store.locks()
    assert w.act(op="start", what="itself")[0] == "rejected"
    assert w.status() == {"on": False, "able": True, "apart": sorted(f"S-{i}" for i in range(1, N + 1))}


def test_after_a_restart_the_try_starts_again(w):
    w.do = busy
    begin(w)
    w.ticks(lambda: w.client.sessions, 5)
    sid = list(w.client.sessions)[0]
    assert os.listdir(FT._top(w.c))
    w.c.__dict__.pop("_fixed")                                # a new process knows nothing
    w.do = solve
    FT.tick(w.c, w.P)
    assert states(w)[0] == "interrupted" and sid in w.client.aborted
    assert w.ticks(lambda: not w.run())
    assert w.status()["runs"][0]["result"]["says"] == "same" and states(w).count("interrupted") == 1


def test_a_turn_that_takes_too_long_counts_as_not_solved(w):
    w.do = lambda s, n: busy(s, n) if num(s) == 3 else solve(s, n)
    begin(w)
    assert w.ticks(lambda: not w.run(), 2000)
    r = w.status()["runs"][0]["result"]
    assert next(t for t in r["tasks"] if t["sprint"] == "S-3")["now"] == 0 and r["now"] == round(100 * (N - 1) / N, 1)
    assert "used up" in w.one("SELECT why FROM fixed_tries WHERE state='failed'")[0]["why"]


def test_an_answer_from_another_model_stops_it(w):
    w.fd.served = {"calls": 2, "routes": [{"backend": "here", "model": "small"}, {"backend": "cloud", "model": "big"}]}
    begin(w)
    assert w.ticks(lambda: not w.run())
    r = w.status()["runs"][0]
    assert states(w) == ["void"] and r["state"] == "stopped" and "cloud/big" in r["note"]


def test_questions_are_answered_and_asks_refused(w):
    seen = []

    def do(s, n):
        if n == 1 and not seen:
            seen.append(1)
            return {"question": {"kind": "permission", "text": "may I"}}
        return solve(s, n)
    w.do = do
    begin(w)
    assert w.ticks(lambda: w.client.answers, 10)
    assert list(w.client.answers.values())[0][0] == "reject"
    assert w.ticks(lambda: not w.run()) and "void" not in states(w)


# ---- what may be compared -------------------------------------------------------------------------

def fill(w, kind, got, times=3):
    """A finished comparison with these answers: {task number: (solved now, solved new)}."""
    rid, asked = f"fixed-{kind}-{time.time_ns()}", FT._texts(w.c.store, "game")
    keys = {int(t["sprint"][2:]): t["task_key"] for t in w.tasks}
    lim = FT.limits(w.P)
    w.c.store.x("INSERT INTO fixed_runs (run_id, project_id, kind, persona, backend, model, times, minutes, attempts, tasks, asked, "
                "examples, state, note, by_who, started, ended) VALUES (?,?,?,?,?,?,?,?,?,?,?,'{}','done','','x',?,1)",
                (rid, "game", kind, "Foundry-Kilo-Local", "here", "small", times, lim["minutes"], lim["attempts"],
                 json.dumps([keys[i] for i in got]), json.dumps(asked), w.now[0]))
    w.now[0] += 1
    for i, pair in got.items():
        for side, solved in zip(FT.SIDES, pair):
            for n in range(times):
                w.c.store.x("INSERT INTO fixed_tries (try_id, run_id, project_id, task_key, side, n, state, attempts, tokens, worked, "
                            "started, ended) VALUES (?,?,?,?,?,?,?,1,1000,60,0,60)",
                            (f"t{time.time_ns()}-{side}-{n}", rid, "game", keys[i], side, n, "solved" if n < solved else "failed"))
    return rid


# others than admins read the answer of an action: no word of how a comparison came out
KEPT = "this cannot be compared now; Quality, Fixed test tasks says why"


def test_first_the_model_against_itself(w):
    st, why = w.act(op="start", what="examples")
    assert st == "rejected" and "first compare the model with itself" in why
    fill(w, "itself", {i: ((1, 2) if i % 2 else (2, 1)) for i in range(1, N + 1)})
    route = FT._route(w.P, "Foundry-Kilo-Local")
    assert FT.may_compare(w.c.store, w.P, "Foundry-Kilo-Local", route)[0] == ""
    st, why = w.act(op="start", what="itself")
    assert (st, why) == ("rejected", KEPT) and "came out equal already" in w.status()["note"]
    set_live(w.P, "fixed_tasks_times", 4)                     # more tries would see more than that one did
    assert "first compare" in FT.may_compare(w.c.store, w.P, "Foundry-Kilo-Local", route)[0]
    set_live(w.P, "fixed_tasks_times", 2)
    assert FT.may_compare(w.c.store, w.P, "Foundry-Kilo-Local", route)[0] == ""
    set_live(w.P, "fixed_tasks_times", 1)
    # another limit, another text or another task: it is asked again
    set_live(w.P, "fixed_tasks_minutes", 31)
    assert "first compare" in FT.may_compare(w.c.store, w.P, "Foundry-Kilo-Local", route)[0]
    set_live(w.P, "fixed_tasks_minutes", 30)
    w.c.store.x("UPDATE fixed_tasks SET state='off' WHERE sprint='S-1'")
    assert "first compare" in FT.may_compare(w.c.store, w.P, "Foundry-Kilo-Local", route)[0]
    w.c.store.x("UPDATE fixed_tasks SET state='out' WHERE sprint='S-1'")                  # set aside by rule: no matter
    assert FT.may_compare(w.c.store, w.P, "Foundry-Kilo-Local", route)[0] == ""
    w.c.store.x("UPDATE fixed_tasks SET state='out' WHERE sprint='S-2'")
    assert "too few tasks" in FT.may_compare(w.c.store, w.P, "Foundry-Kilo-Local", route)[0]


def test_tasks_that_tell_nothing_are_left_out(w):
    fill(w, "itself", {i: (3, 3) if i < 3 else (1, 2) if i % 2 else (2, 1) for i in range(1, N + 1)})
    why, good = FT.may_compare(w.c.store, w.P, "Foundry-Kilo-Local", FT._route(w.P, "Foundry-Kilo-Local"))
    assert len(good) == N - 2 and "11 of 13 were solved sometimes" in why


def test_a_model_that_differs_from_itself_proves_nothing_and_is_asked_twice_at_most(w):
    fill(w, "itself", {i: (0, 2) for i in range(1, N + 1)})
    assert w.status()["runs"][0]["result"]["says"] == "differs"
    assert w.act(op="start", what="examples")[1] == KEPT and "more than chance" in w.status()["note"]
    fill(w, "itself", {i: (0, 2) for i in range(1, N + 1)})
    assert w.act(op="start", what="itself")[1] == KEPT and "which is all" in w.status()["note"]


def test_only_the_local_model_and_enough_tasks(w):
    assert "not served by the local model" in w.act(op="start", what="itself", persona="Cloud")[1]
    w.c.store.x("UPDATE fixed_tasks SET state='off' WHERE sprint IN ('S-1','S-2')")
    assert "11 tasks; at least 12" in w.act(op="start", what="itself")[1]
    key = next(t["task_key"] for t in w.tasks if t["sprint"] == "S-1")
    assert w.act(op="task", key=key, state="on")[0] == "applied" and w.act(op="task", key="x", state="on")[0] == "rejected"
    assert w.act(op="start", what="itself")[0] == "applied"
    w.fd.admission["Foundry-Kilo-Local"] = {"routes": [{**ROUTE, "model": "other"}]}
    w.ticks(lambda: not w.run(), 10)
    assert "another model now" in w.status()["runs"][0]["note"] and not w.fd.binds


def test_another_test_program_proves_the_tasks_again(w):
    w.game.v = "2"
    w.game.prove = lambda x, at: {"decide": ["other"], "keep": []} if x["sprint"] == "S-9" else \
        {k: x[k] for k in ("decide", "keep")}
    try:
        begin(w)
        assert w.ticks(lambda: not w.run())
    finally:
        del w.game.prove
    r = w.status()["runs"][0]
    assert r["state"] == "done" and r["result"]["of"] == N - 1
    assert {t["version"] for t in w.one("SELECT version FROM fixed_tasks WHERE state='on'")} == {"2"}
    assert "other tests decide" in w.one("SELECT why FROM fixed_tasks WHERE state='out'")[0]["why"]


def test_a_bad_moment_is_no_verdict_on_a_task(w):
    w.game.v = "2"
    fail = {"n": 2}

    def prove(x, at):
        if fail["n"]:
            fail["n"] -= 1
            raise OSError("no space left") if fail["n"] else RF.Unended("the tests did not come to their end in the copy")
        return {k: x[k] for k in ("decide", "keep")}
    w.game.prove = prove
    try:
        begin(w)
        assert w.ticks(lambda: fail["n"] == 1, 5)
        x = w.status()["runs"][0]["live"]["wait"]
        assert "OSError" in x and "tried again" in x
        assert w.ticks(lambda: not w.run()) and w.status()["runs"][0]["result"]["of"] == N
        w.c.store.x("UPDATE fixed_tasks SET version='1'")
        w.c.store.x("DELETE FROM fixed_runs")
        fail["n"] = 99                                            # it does not pass: it ends, and no task is lost
        begin(w)
        assert w.ticks(lambda: not w.run(), 100)
    finally:
        del w.game.prove
    r = w.status()["runs"][0]
    assert r["state"] == "stopped" and "All tasks stay" in r["note"] and fail["n"] == 99 - FT.STOP_BAD
    assert not w.one("SELECT * FROM fixed_tasks WHERE state='out'")


def test_an_example_is_told_without_the_commits_a_try_cannot_read():
    p = {"file": "src/a.luau", "from": 1, "to": 2, "lines": ["local a = 1", "return a"], "finding": None, "commit": "abcdef1234567890",
         "before": [], "small": None}
    c = {"task": "OLD-1", "title": "The shop", "goal": "sell lamps", "done": 1.0, "kind": "code", "anchor": "abcdef1234567890",
         "code": {"src/a.luau": 3}, "files": [], "files_total": 0, "tests": ["tests/x.luau"], "names": [], "checks": ["lune"], "recipe": [],
         "corrections": [{"weight": "major", "file": "src/a.luau", "text": "wrong price", "by": "1234567890abcdef"}]}
    text = WC.render(c, p, "it changed the same file", 1.0, [("OLD-2", "fedcba9876543210")])
    assert "git show" in text and "put right in `1234" in text and "fedcba" in text       # the real sprints' text
    got = FT._here(text)
    assert not re.search(r"git |[0-9a-f]{12}", got) and "wrong price\n" in got and "return a" in got
    assert got.startswith(WC.HEAD) and got.endswith(WC.TAIL)


def card(task, **kw):
    return {"task": task, "title": f"the thing {task}", "done_ts": 1.0, **kw}


def test_examples_are_those_of_that_day_and_never_a_test_tasks_own(w, monkeypatch):
    fill(w, "itself", {i: ((1, 2) if i % 2 else (2, 1)) for i in range(1, N + 1)})
    asked = []

    def choose(cards, work, git_, base, **kw):
        asked.append((work, [c["task"] for c in cards], base, kw))
        return {"text": "" if work["task"] == "S-3" else f"## A worked example from this project\nas in {cards[0]['task']}\n"
                                                         "To read all of it: `git show abcdef123456`\n(end)"}
    monkeypatch.setattr(WC, "cards", lambda q, pid: [card("OLD-1"), card("S-5")])
    monkeypatch.setattr(WC, "todo", lambda q, pid: [("OLD-2", 1.0, 1.0), ("S-6", 1.0, 1.0)])
    monkeypatch.setattr(WC, "grades_of", lambda *a: [])
    monkeypatch.setattr(WC, "facts", lambda q, g, pid, task, *a: card(task))
    monkeypatch.setattr(WC, "choose", choose)
    w.do = odds(0.0, 1.0, 1)
    begin(w, "examples")
    assert w.ticks(lambda: not w.run())
    assert len(asked) == N, asked
    assert all(a[1] == ["OLD-1", "OLD-2"] for a in asked), asked[0]
    d = {t["sprint"]: json.loads(t["data"]) for t in w.tasks}
    assert all(a[2] == d[a[0]["task"]]["start"] and a[3] == {"before": d[a[0]["task"]]["at"]} for a in asked)
    r = w.status()["runs"][0]
    assert r["tasks"] == N - 1 and r["result"]["says"] == "gain" and (r["result"]["now"], r["result"]["new"]) == (0.0, 100.0)
    ex = [("as in OLD-1" in s["prompts"][0]) for s in w.client.sessions.values()]
    assert ex.count(True) == ex.count(False) == N - 1
    assert not any("git show" in p for s in w.client.sessions.values() for p in s["prompts"])
    order = [(t["task_key"], t["side"]) for t in w.one("SELECT * FROM fixed_tries WHERE run_id=? ORDER BY rowid", r["run_id"])]
    assert [a[1] for a in order[:4]] == ["now", "new", "new", "now"] and order[0][0] == order[1][0]


# ---- the verdict ----------------------------------------------------------------------------------

def verdict(w, got, times=3, kind="examples"):
    rid = fill(w, kind, got, times)
    return FT.result(w.c.store, FT._run(w.one("SELECT * FROM fixed_runs WHERE run_id=?", rid)[0]))


def test_known_numbers(w):
    r = verdict(w, {i: (1, 3) if i <= 6 else (1, 1) for i in range(1, N + 1)})
    # d = 2/3 six times, 0 seven times: mean 4/13, sd 0.3455, 2 standard errors 0.1917
    assert (r["now"], r["new"], r["diff"], r["margin"], r["says"]) == (33.3, 64.1, 30.8, 19.2, "gain")
    r = verdict(w, {i: (2, 3) if i == 1 else (2, 2) for i in range(1, N + 1)})
    assert r["says"] == "none" and r["diff"] == 2.6 and r["margin"] == 7.7 and "under about 11 points" in r["text"]
    r = verdict(w, {i: (3, 0) for i in range(1, N + 1)})
    assert r["says"] == "loss" and r["diff"] == -100.0
    r = verdict(w, {i: (3, 0) for i in range(1, 9)})
    assert r["says"] == "few" and r["of"] == 8
    assert r["tokens"] == {"now": 1000.0, "new": 1000.0} and r["minutes"]["now"] == 1.0


def test_the_check_says_what_it_could_have_shown(w):
    r = verdict(w, {i: ((1, 2) if i % 2 else (2, 1)) for i in range(1, N + 1)}, kind="itself")
    assert r["says"] == "same" and f"about {round(1.42 * r['margin'])} points or more" in r["text"] and r["margin"] > 15
    assert "trusted" not in r["text"]


def test_a_comparison_made_again_says_so(w):
    flat, up = {i: (2, 2) for i in range(1, N + 1)}, {i: (0, 2) for i in range(1, N + 1)}
    assert "comparisons" not in verdict(w, flat)["text"]
    verdict(w, flat)
    r = verdict(w, up)
    assert r["says"] == "gain" and "one of 3 comparisons with the same conditions" in r["text"]
    assert "the others said: no clear gain, no clear gain" in r["text"]
    assert all("one of 3" in x["result"]["text"] for x in w.status()["runs"])             # the earlier ones say it too
    # other limits are other conditions, and the check of the model itself is no such comparison
    set_live(w.P, "fixed_tasks_minutes", 31)
    assert "comparisons" not in verdict(w, up)["text"]
    set_live(w.P, "fixed_tasks_minutes", 30)
    assert "comparisons" not in verdict(w, flat, kind="itself")["text"]


def test_how_long_it_takes_is_said_before_and_measured_after(w):
    assert w.status()["cost"] == {"real": False, "each": 30, "tasks": N,
                                  "times": [{"times": 3, "hours": 39.0}, {"times": 5, "hours": 65.0}]}
    fill(w, "itself", {i: (1, 1) for i in range(1, 4)}, times=2)                          # 12 tries of one minute
    got = w.status()["cost"]
    assert got["real"] is True and got["each"] == 1.0 and [x["hours"] for x in got["times"]] == [1.3, 2.2]
    set_live(w.P, "fixed_tasks_minutes", 60)                                              # never tried with this limit
    assert w.status()["cost"]["times"][0]["hours"] == 78.0
    set_live(w.P, "fixed_tasks_minutes", 30)


def test_sides_that_did_not_run_alike_are_said(w):
    rid = fill(w, "examples", {i: (2, 2) for i in range(1, N + 1)})

    def more(state, side, n):
        for k in range(n):
            w.c.store.x("INSERT INTO fixed_tries (try_id, run_id, project_id, task_key, side, n, state) VALUES (?,?,'game','x',?,0,?)",
                        (f"{state}{side}{k}", rid, side, state))
    look = lambda: FT.result(w.c.store, FT._run(w.one("SELECT * FROM fixed_runs WHERE run_id=?", rid)[0]))   # noqa: E731
    more("interrupted", "new", 4)
    assert "Careful" not in look()["text"]                                                # 4 and 0: chance
    more("void", "now", 6)
    r = look()
    assert r["void"] == {"now": 6, "new": 0} and "void tries (6 and 0)" in r["text"] and "interrupted tries (" not in r["text"]


def test_known_odds_come_out_as_they_are():
    """Two equal sides are called different by luck in about 6 of 100 cases, and a help of 30 points is seen."""
    class Store:
        def q(self, sql, args):
            return self.rows
    st, r = Store(), random.Random(5)
    run = {"run_id": "r", "kind": "examples", "tasks": [f"t{i}" for i in range(24)]}

    def says(gain):
        st.rows = []
        for t in run["tasks"]:
            p = r.uniform(0.2, 0.7)
            for side, chance in (("now", p), ("new", min(1, p + gain))):
                st.rows += [{"task_key": t, "side": side, "state": "solved" if r.random() < chance else "failed", "attempts": 1,
                             "tokens": 1, "worked": 1} for _ in range(3)]
        return FT.result(st, run, alone=True)["says"]
    same = [says(0) for _ in range(400)]
    assert 0.90 < same.count("none") / 400 < 0.98
    assert [says(0.3) for _ in range(200)].count("gain") > 180


# ---- who else sees the tasks ----------------------------------------------------------------------

def test_the_tasks_sprints_are_no_example_and_are_not_found(w, monkeypatch):
    q = w.c.store.q
    assert FT.sprints(q, "game") == {f"S-{i}" for i in range(1, N + 1)} and FT.sprints(q, "other") == frozenset()
    for t in ("S-4", "OLD-1"):
        WC.keep(w.c.store, "game", t, 1.0, {**card(t), "goal": "lamps", "done": 1.0})

    class Notes:
        def __init__(self, *a):
            self.all = [{"entry_id": f, "file": f, "heading": "", "text": f"lamps of {f}", "tags": "", "ord": 0}
                        for f in ("sprints/S-4.md", "sprints/OLD-1.md", "KNOWN_ISSUES.md")]
            self.hay, self.total, self._df = [], 3, {}
        rows = lambda self, parts, most=9: self.all                                      # noqa: E731
        rare = lambda self, x: 1.0                                                       # noqa: E731
    monkeypatch.setattr(SS.choice, "table_for", Notes)
    monkeypatch.setattr(SS.choice, "Plain", Notes)
    monkeypatch.setattr(SS, "_has", lambda q_, t: True)
    monkeypatch.setattr(SS._Both, "rare", lambda self, x: 1.0)
    monkeypatch.setattr(SS.dates, "of", lambda *a: {})
    monkeypatch.setattr(SS, "_card_text", lambda c: c["task"])
    monkeypatch.setattr(SS.choice, "alike", lambda a, b: False)
    monkeypatch.setattr(SS, "HITS", 9)

    def found():
        return {x[3].get("task") or x[3]["file"] for x in SS._look(q, "game", "lamps", [])}
    set_live(w.P, "fixed_tasks", False)                                                   # for good, also while it is off
    assert [c["task"] for c in WC.cards(q, "game")] == ["OLD-1"]
    assert found() == {"OLD-1", "sprints/OLD-1.md", "KNOWN_ISSUES.md"}
    monkeypatch.setattr(FT, "APART", False)
    assert FT.sprints(q, "game") == frozenset()
    assert found() == {"OLD-1", "S-4", "sprints/S-4.md", "sprints/OLD-1.md", "KNOWN_ISSUES.md"}


def test_the_router_keeps_nothing_of_a_try():
    from foundry_router import client_auth as CA
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE r (work_task_id, role, run_id)")
    for row, hidden in ((("FIXED-TASK-ab", "implementer", "fixed-ab"), True), (("PLAYER-WALK", "visual_reviewer", "walk-1"), True),
                        (("FIXED-TASK-ab", "implementer", "run-1"), False), (("FIXED-TASK-ab", "reviewer", "fixed-1"), False),
                        (("S-1", "implementer", "fixed-1"), False), ((None, None, None), False)):
        assert CA.private(dict(zip(("work_task_id", "role", "run_id"), row))) is hidden
        db.execute("DELETE FROM r")
        db.execute("INSERT INTO r VALUES (?,?,?)", row)
        assert bool(db.execute(f"SELECT 1 FROM r WHERE {CA.PRIVATE_SQL}").fetchone()) is hidden


# ---- switched off ---------------------------------------------------------------------------------

def test_as_delivered_nothing_is_there(tmp_path):
    root, _ = make_repo(tmp_path, "game", [])
    pf = write_profile(tmp_path, "game", root)
    c = coordinator(tmp_path, [pf], {"game": ScriptedClient(lambda ctx: {}, "game")})
    P = c.projects["game"]
    asked, real = [], c.store.q
    c.tick()
    c.store.q = lambda sql, args=(): asked.append(sql) or real(sql, args)
    for _ in range(3):
        FT.tick(c, P)
    assert asked == [] and not os.path.exists(FT._top(c))
    assert FT.status(c, P) == {"on": False, "able": False} == FT.status(c, P) and len(asked) == 1
    assert not [r for r in real("SELECT name FROM sqlite_master WHERE name LIKE 'fixed%'")]
    held = {"project_id": "game", "task_id": "S-1"}
    assert FT.wanted(c, held) is False and FT.wanted(c, None) is False


@pytest.mark.skipif(not shutil.which("lune"), reason="lune is not on PATH")
def test_a_kit_game_with_the_real_test_program(tmp_path):
    from tests.test_roblox_kit_template import render
    root = render(tmp_path / "g", "rojo", False)
    f = root / "src/server/Services/SampleService.lua"
    text = f.read_text(encoding="utf-8")
    f.write_text("return {}\n", encoding="utf-8", newline="\n")
    for a in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "a"]):
        git(root, *a)
    base = git(root, "rev-parse", "HEAD")
    f.write_text(text, encoding="utf-8", newline="\n")
    git(root, "commit", "-qam", "b")
    ad = NS(p=NS(workspace=str(root)), cfg={}, _env_names=lambda n: [n])
    g = RF.Game(ad)
    specs = [RF.SPEC.match(p.relative_to(root).as_posix())[1] for p in (root / "tests/lune/specs").rglob("*.luau")
             if "ample" in p.name]
    x = {"start": base, "solution": git(root, "rev-parse", "HEAD"), "src": ["src/server/Services/SampleService.lua"], "tests": [], "specs": specs}
    got = g.prove(x, str(tmp_path / "p"))
    assert got["decide"]
    x.update(got)
    at = tmp_path / "copy"
    g.copy(x, str(at), {})
    assert g.judge(x, str(at), str(tmp_path / "j"))["solved"] is False
    (at / "src/server/Services/SampleService.lua").write_text(text, encoding="utf-8", newline="\n")
    assert g.judge(x, str(at), str(tmp_path / "j"))["solved"] is True
