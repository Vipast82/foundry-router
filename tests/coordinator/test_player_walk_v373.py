"""[automation] player_walk: a model plays the game as a new player from a list that stays on the
router; a second reader decides with it; milestones wait for it."""
import io
import json
import sys
import time

import pytest

from foundry_coordinator import quality as Q
from foundry_coordinator import states as S
from foundry_coordinator import walk as WK
from foundry_coordinator.adapters.foundry import FoundryError
from foundry_coordinator.projects.roblox import studio_gate as G
from foundry_coordinator.projects.roblox import studio_walk as SW
from tests.coordinator.helpers import (FakeFoundry, coordinator, git, make_repo, run_until, write_ok,
                                       write_profile)
from tests.coordinator.test_studio_gate import PLAYER, commit, fakes, repo  # noqa: F401

# ------------------------------------------------------------------- the runner, on a fake Studio

EMPTY = {"tool": "execute_luau", "match": "empty the profile now", "text": "PROFILE EMPTY: 3 cleared"}


def _runner(repo, lines, reset="tests/walk/Reset.lua"):  # noqa: F811
    f = repo / "tests" / "walk" / "Reset.lua"
    f.parent.mkdir(exist_ok=True)
    f.write_text("-- empty the profile now\nreturn 1", encoding="utf-8")
    if git(repo, "status", "--porcelain"):
        commit(repo, "reset")
    out = []
    a = G.argparse.Namespace(repo=str(repo), sprint="PLAYER-WALK", run_id="w1", place=None, timeout=20,
                             reset=reset, max_min=5, sync="rojo", mcp_push=False)
    rc = SW.run(G, a, out=out.append, stdin=io.StringIO("".join(json.dumps(x) + "\n" for x in lines)))
    said = [json.loads(x.split(" ", 2)[2]) for x in out]
    assert all(x.startswith("FOUNDRY-WALK w1 ") for x in out)
    return rc, said


def test_the_runner_empties_the_profile_plays_and_stops(fakes, repo, monkeypatch):  # noqa: F811
    monkeypatch.setattr(SW, "SETTLE_S", 0)
    set_rules, calls = fakes
    set_rules([EMPTY], [PLAYER])
    rc, said = _runner(repo, [{"do": "look"}, {"do": "begin", "device": "phone"},
                              {"do": "click", "x": 9000, "y": -4}, {"do": "key", "key": "W", "seconds": 99},
                              {"do": "key", "key": "os.exit()"}, {"do": "luau", "code": "x"},
                              {"do": "text", "text": "hello there"}, {"do": "end"}])
    assert rc == 0, said
    assert said[0]["ready"] and not said[1]["ok"]                    # an input before `begin`
    assert said[2]["ok"], said[2]
    assert said[2]["size"] == [844, 390] and said[2]["image"]
    assert [x["ok"] for x in said[3:8]] == [True, True, False, False, True], [x.get("error") for x in said]
    assert said[-1] == {"ok": True, "end": True, "error": ""}
    log = calls()
    names = [c["tool"] for c in log]
    i = next(n for n, c in enumerate(log) if "empty the profile now" in c["args"].get("code", ""))
    assert i < names.index("solo_playtest")                          # emptied, then played
    assert [c["args"]["action"] for c in log if c["tool"] == "solo_playtest"] == ["start", "stop"]
    m = next(c["args"] for c in log if c["tool"] == "simulate_mouse_input")
    assert (m["x"], m["y"]) == (843, 0)                              # inside the picture
    k = [c["args"] for c in log if c["tool"] == "simulate_keyboard_input"]
    assert k[0]["duration"] == 10 and len(k) == 2                    # no key of another name was sent
    raw = (repo / ".plan" / "tmp" / "gate" / "PLAYER-WALK" / "walk.raw.log").read_text(encoding="utf-8")
    assert "hello there" not in raw                                  # what the player did is not kept here
    assert not (repo / ".plan" / "tmp" / "gate" / ".lock").exists()


def test_the_runner_says_when_studio_did_not_take_an_input(fakes, repo, monkeypatch):  # noqa: F811
    monkeypatch.setattr(SW, "SETTLE_S", 0)
    set_rules, _ = fakes
    set_rules([EMPTY, {"tool": "simulate_mouse_input", "text": '{"success": false}'}], [PLAYER, {
        "tool": "simulate_mouse_input", "text": '{"success": false}'}])
    rc, said = _runner(repo, [{"do": "begin", "device": "desktop"}, {"do": "click", "x": 1, "y": 1},
                              {"do": "key", "key": "no such key"}, {"do": "end"}])
    assert rc == 0, said
    assert [(x["ok"], x.get("fault")) for x in said[2:4]] == [(False, True), (False, False)], said


def test_no_walk_without_a_profile_script_or_with_one_that_fails(fakes, repo):  # noqa: F811
    set_rules, calls = fakes
    rc, said = _runner(repo, [{"do": "end"}], reset="tests/walk/None.lua")
    assert rc == 2 and "is not in the game's repository" in said[-1]["error"]
    set_rules([{**EMPTY, "text": "PROFILE NOT EMPTY: no access"}], [PLAYER])
    rc, said = _runner(repo, [{"do": "begin", "device": "desktop"}, {"do": "end"}])
    assert rc == 2 and "PROFILE EMPTY" in said[-1]["error"]          # NOT EMPTY is no yes
    assert not any(c["tool"] == "solo_playtest" for c in calls())


def test_a_closed_stdin_ends_the_play_session(fakes, repo):  # noqa: F811
    set_rules, calls = fakes
    set_rules([EMPTY], [PLAYER])
    rc, said = _runner(repo, [{"do": "begin", "device": "desktop"}])
    assert rc == 2 and "the coordinator is gone" in said[-1]["error"]
    assert [c["args"]["action"] for c in calls() if c["tool"] == "solo_playtest"] == ["start", "stop"]


# --------------------------------------------------------------------------- the coordinator

RUNNER = r'''
import json, sys
rid, mode = sys.argv[1], sys.argv[2]
say = lambda **k: print("FOUNDRY-WALK", rid, json.dumps(k), flush=True)
if mode == "refuse":
    print("Studio is closed", flush=True); say(ok=False, end=True, error="no Studio"); sys.exit(2)
print("SLOT note: something else", flush=True)
say(ok=True, ready=True)
n = 0
for ln in sys.stdin:
    c = json.loads(ln)
    if c["do"] == "end": break
    n += 1
    if mode == "die" and n == 2: sys.exit(1)
    say(ok=c["do"] not in ("scroll", "drag"), error="nothing to scroll", fault=c["do"] == "drag", image="aW1n", size=[844, 390] if c.get("device") == "phone" else [1920, 1080])
say(ok=True, end=True)
'''
STEPS = [
    {"id": "a", "text": "SECRET open the shop", "expect": "it opens", "device": "desktop", "severity": "high",
     "status": "broken"},
    {"id": "b", "text": "SECRET turn the phone", "expect": "it fits", "device": "both", "severity": "critical",
     "status": "new"}]


class Router(FakeFoundry):
    """The router's half: the list, what was posted, and the two models' answers."""

    def __init__(self, player=None, reader=None):
        super().__init__()
        self.steps = [dict(s) for s in STEPS]
        self.asked, self.posts, self.turns, self.vision = 0.0, [], [], True
        self.player = player or (lambda n, text: {"do": "finished", "result": "works", "why": "seen"})
        self.reader = reader or (lambda text: {"result": "works", "why": "seen", "saw": "it"})

    def persona_info(self, persona, client=""):
        return {"exists": True, "routes": [{"model": "m", "vision": self.vision}]}

    def _open(self):
        st = {}
        for w, b in self.posts:
            if w == "result":
                st[b["row"]] = b["status"]
        return sum(st.get(s["id"], s["status"]) != "ok" for s in self.steps)

    def walk_info(self, project, run_id=""):
        return {"asked": self.asked, "high_open": self._open(), "status": {"new": 0},
                **({"steps": [dict(s) for s in self.steps]} if run_id else {})}

    def walk_post(self, what, **b):
        self.posts.append((what, b))
        if what == "rows" and b["state"] == "active":
            self.steps += [{"id": f"p{len(self.steps)}", "status": "new", **{
                k: r[k] for k in ("text", "expect", "device", "severity")}} for r in b["rows"]]
            return {"added": len(b["rows"])}
        if what == "run" and getattr(self, "fail_run", False):
            raise FoundryError("HTTP 502")
        return {"high_open": self._open(), "state": getattr(self, "stored", "") or b.get("state")}

    def chat(self, persona, messages, *, session_id="", max_tokens=4000, schema=None):
        if isinstance(messages[-1]["content"], str):                 # a sprint's own review
            return super().chat(persona, messages, session_id=session_id)
        sys_, parts = messages[0]["content"], messages[1]["content"]
        text = parts[0]["text"]
        self.turns.append((persona, session_id, "player" if sys_ == WK.PLAYER else
                           "reader" if sys_ == WK.READER else "planner", text, len(parts) - 1))
        if sys_ == WK.PLAYER:
            got = self.player(sum(t[2] == "player" for t in self.turns), text)
        elif sys_ == WK.READER:
            got = self.reader(text)
        else:
            got = {"steps": [{"sprint": "A-1", "text": "SECRET from the plan", "expect": "e",
                              "device": "desktop", "severity": "low"},
                             {"sprint": "NOT-MINE", "text": "x", "expect": "e", "device": "desktop",
                              "severity": "low"}]}
        if isinstance(got, Exception):
            raise got
        return got if isinstance(got, str) else json.dumps(got), {"served_model": persona}


def world(tmp_path, monkeypatch, f, *, extra="", mode="play", tasks=("A-1",)):
    root, _ = make_repo(tmp_path, "game", [{"id": t, "title": t, "spec": f"{t} builds the shop",
                                            "scope": ["src/**"]} for t in tasks], {"src/a.txt": "1\n"})
    pf = write_profile(tmp_path, "game", root, extra=f"[automation]\nplayer_walk = true\n{extra}\n")
    c = coordinator(tmp_path, [pf], {"game": lambda ctx: write_ok(f"src/{ctx['task_id']}.txt")(ctx)},
                    {"game": f})
    P = c.projects["game"]
    runner = tmp_path / "runner.py"
    runner.write_text(RUNNER, encoding="utf-8")
    cmds = []

    def command(P_, tid, rid, reset, minutes, head):
        cmds.append((tid, reset, minutes, head))
        return [sys.executable, str(runner), rid, mode], None, str(tmp_path), {}
    monkeypatch.setattr(c.studio_calls, "walk_command", command)
    monkeypatch.setattr(WK, "POLL_S", 0.0)
    monkeypatch.setattr(WK, "CHAT_WAITS", (0.0, 0.0))
    return c, P, cmds


def walked(c, P, kinds=("player_walk", "player_walk_failed"), limit=60.0):
    """Ticks the walk alone until it ended."""
    end = time.time() + limit
    n = len(events(c, *kinds))
    while time.time() < end:
        WK.tick(c, P)
        if len(events(c, *kinds)) > n:
            return events(c, *kinds)[0]
        time.sleep(0.05)
    raise AssertionError("the walk did not end")


def events(c, *kinds):
    return [e for e in c.store.events("game", 400) if e["kind"] in kinds]


def results(f):
    return {b["row"]: b for w, b in f.posts if w == "result"}


def dump(c, tmp_path):
    """All this coordinator wrote down."""
    db = "\n".join(c.store.db.iterdump()) if hasattr(c.store, "db") else ""
    files = "".join(p.read_text(encoding="utf-8", errors="replace") for d in ("state", "game")
                    for p in (tmp_path / d).rglob("*") if p.is_file() and ".git" not in p.parts
                    and "sqlite" not in p.name)
    return db + files + (tmp_path / "state" / "c.sqlite").read_bytes().decode("latin-1")


def test_a_step_works_when_both_say_so_and_no_text_stays_here(tmp_path, monkeypatch):
    f = Router()
    c, P, cmds = world(tmp_path, monkeypatch, f, extra='player_walk_reset = "tests/walk/R.lua"')
    f.asked = 5.0
    e = walked(c, P)
    assert e["kind"] == "player_walk", e
    d = e["detail"]
    assert (d["steps"], d["ok"], d["was_broken"], d["fixed"], d["high_open"]) == (2, 2, 1, 1, 0)
    assert cmds == [("PLAYER-WALK", "tests/walk/R.lua", 90.0, P.ws.head())], cmds
    assert results(f)["a"]["status"] == "ok" == results(f)["b"]["status"] and results(f)["a"]["shot"]
    # another persona reads, in a session of its own, and is not told what the player said
    who = {t[2]: (t[0], t[1]) for t in f.turns}
    assert who["player"][0] != who["reader"][0] and who["player"][1] != who["reader"][1]
    assert all("seen" not in t[3] for t in f.turns if t[2] == "reader")
    assert {b["session_id"] for b in f.binds} == {s for s, _ in f.ended}
    assert sum(t[2] == "player" and "phone, 844 x 390" in t[3] for t in f.turns) == 1
    assert "SECRET" not in dump(c, tmp_path)
    assert not c.store.locks() and not c.tracks.resources.lease(P)
    WK.tick(c, P)
    assert not WK.running(c, P)                                      # asked once, walked once


def test_no_agreement_is_no_yes_and_the_worse_screen_counts(tmp_path, monkeypatch):
    f = Router(reader=lambda text: {"result": "broken" if "phone" in text.split("\n")[0] else "works",
                                    "why": "cut off", "saw": ""})
    c, P, _ = world(tmp_path, monkeypatch, f)
    f.asked = 1.0
    d = walked(c, P)["detail"]
    assert (d["ok"], d["broken"], d["high_open"]) == (1, 1, 1)
    assert results(f)["b"]["status"] == "broken" and "do not agree" in results(f)["b"]["finding"]
    [n] = [e for e in events(c, "operator_notice")]
    assert "1 step(s) that do not work" in n["detail"]["title"] and "SECRET" not in json.dumps(n["detail"])


def test_the_player_acts_and_gives_up_after_its_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(WK, "STEP_ACTS", 4)

    def player(n, text):
        if "turn the phone" in text:
            return {"do": "finished", "result": "not_reached", "why": "no door"}
        return ["{no json", {"do": "luau"}, {"do": "click", "x": 5, "y": 6, "button": "left", "also": [
            {"what": "SECRET2 the sky is pink", "severity": "low"}]}, {"do": "scroll", "x": 1, "y": 1,
                                                                       "amount": 2}][min(n - 1, 3)]
    f = Router(player=player, reader=lambda t: {"result": "broken", "why": "still shut", "saw": ""})
    c, P, _ = world(tmp_path, monkeypatch, f)
    f.asked = 1.0
    d = walked(c, P)["detail"]
    assert (d["broken"], d["unseen"]) == (0, 2)                      # it never scrolled: that says nothing
    assert "an input was not made: scroll (nothing to scroll)" in results(f)["a"]["finding"]
    assert not [t for t in f.turns if t[2] == "reader"]
    assert [b["rows"][0]["text"] for w, b in f.posts if w == "rows"] == [
        "Look for this defect (desktop): SECRET2 the sky is pink"]
    assert "SECRET2" not in dump(c, tmp_path)


def test_inputs_that_all_worked_and_led_nowhere_are_a_broken_step(tmp_path, monkeypatch):
    monkeypatch.setattr(WK, "STEP_ACTS", 4)
    f = Router(player=lambda n, text: {"do": "click", "x": 5, "y": 6},
               reader=lambda t: {"result": "broken", "why": "still shut", "saw": ""})
    f.steps = [STEPS[0]]
    c, P, _ = world(tmp_path, monkeypatch, f)
    f.asked = 1.0
    assert walked(c, P)["detail"]["broken"] == 1
    assert "not done after 4 inputs" in results(f)["a"]["finding"]
    [reader] = [t for t in f.turns if t[2] == "reader"]
    assert "click at 5, 6" in reader[3]


def test_a_fault_of_the_harness_neither_fails_nor_repairs_a_step(tmp_path, monkeypatch):
    """An input Studio did not take, or a picture the reader cannot read: not walked."""
    def player(n, text):
        if "-> did not work" in text:
            return {"do": "finished", "result": "broken", "why": "nothing opened"}
        return {"do": "drag", "x": 1, "y": 1, "to_x": 5, "to_y": 5}
    f = Router(player=player)
    f.steps = [{**STEPS[0], "fails": 2, "sprint": "FIX-1"}]
    c, P, _ = world(tmp_path, monkeypatch, f)
    f.asked = 1.0
    d = walked(c, P)["detail"]
    assert (d["ok"], d["broken"], d["unseen"], d["was_broken"], d["fixed"], d["split"]) == (0, 0, 1, 1, 0, 0)
    a = results(f)["a"]
    assert a["status"] == "unseen" and "an input was not made: drag" in a["finding"]
    assert not any(t[2] == "reader" for t in f.turns)
    [n] = events(c, "operator_notice")
    assert "could not walk 1 step(s)" in n["detail"]["title"]
    # the same kind of input was taken later: what the player saw counts again
    f.player = lambda n, text: ({"do": "finished", "result": "broken", "why": "shut"} if "click at" in text
                                else {"do": "click", "x": 1, "y": 1} if "-> did not" in text
                                else {"do": "drag", "x": 1, "y": 1, "to_x": 5, "to_y": 5})
    for reads, status in (("cannot_tell", "unseen"), ("broken", "unseen")):
        f.reader = lambda t, reads=reads: {"result": reads, "why": "too dark", "saw": ""}
        f.asked += 1
        walked(c, P)
        assert results(f)["a"]["status"] == status       # the drag was never taken
    f.player = lambda n, text: {"do": "finished", "result": "works", "why": "seen"}
    f.reader = lambda t: {"result": "cannot_tell", "why": "too dark", "saw": ""}
    f.asked += 1
    d = walked(c, P)["detail"]
    assert d["unseen"] == 1 and d["split"] == 0 and "the pictures do not show it" in results(f)["a"]["finding"]


def test_an_input_that_was_not_made_leaves_the_readers_nothing_to_differ_on(tmp_path, monkeypatch):
    f = Router(player=lambda n, text: {"do": "finished", "result": "works", "why": "I think"} if "-> did not" in text
               else {"do": "scroll", "amount": 1}, reader=lambda t: {"result": "broken", "why": "shut", "saw": ""})
    f.steps = [STEPS[0]]
    c, P, _ = world(tmp_path, monkeypatch, f)
    f.asked = 1.0
    d = walked(c, P)["detail"]
    assert (d["broken"], d["unseen"], d["split"]) == (0, 1, 0)
    said = [t[3] if len(t) > 3 else str(t) for t in f.turns]
    assert any("The last input was not made: nothing to scroll" in x for x in map(str, f.turns)), said[:2]


def _both(tmp_path, monkeypatch, phone):
    """One step for both screens; `phone`: what happens on the second one."""
    f = Router(player=lambda n, t: {"do": "finished", "result": "works", "why": "seen"})
    f.steps = [{**STEPS[1], "device": "both", "severity": "high", "fails": 1}]
    f.reader = lambda t: ({"result": "works", "why": "open", "saw": ""} if "desktop" in t else phone())
    c, P, _ = world(tmp_path, monkeypatch, f)
    f.asked = 1.0
    return f, c, P


def test_a_walk_that_ends_after_one_screen_leaves_the_step_not_walked(tmp_path, monkeypatch):
    def dies():
        raise WK.WalkError("no answer")
    f, c, P = _both(tmp_path, monkeypatch, dies)
    WK.tick(c, P)
    posts = []
    real = f.walk_post
    monkeypatch.setattr(f, "walk_post", lambda what, **b: (posts.append((what, b)), real(what, **b))[1])
    for _ in range(200):
        WK.tick(c, P)
        if any(w == "run" and b["state"] == "error" for w, b in posts):
            break
        time.sleep(0.05)
    assert results(f)["b"]["status"] == "unseen" and "other screen was not walked" in results(f)["b"]["finding"]


def test_the_owner_decides_only_where_nothing_else_is_wrong(tmp_path, monkeypatch):
    f, c, P = _both(tmp_path, monkeypatch, lambda: {"result": "works", "why": "open", "saw": ""})
    assert walked(c, P)["detail"]["ok"] == 1 and results(f)["b"]["split"] is False
    f.reader = lambda t: {"result": "broken" if "desktop" in t else "works", "why": "x", "saw": ""}
    f.asked += 1
    assert walked(c, P)["detail"]["split"] == 1 and results(f)["b"]["split"] is True
    f.reader = lambda t: {"result": "broken" if "desktop" in t else "cannot_tell", "why": "x", "saw": ""}
    f.asked += 1
    assert walked(c, P)["detail"]["split"] == 1                       # counted, but not the owner's to decide
    assert results(f)["b"]["split"] is False and results(f)["b"]["status"] == "broken"


def test_the_owner_is_told_of_a_step_that_two_repairs_did_not_help(tmp_path, monkeypatch):
    f = Router(reader=lambda t: {"result": "works", "why": "open", "saw": ""},
               player=lambda n, t: {"do": "finished", "result": "broken", "why": "shut"})
    f.steps = [{**STEPS[0], "fails": 2, "sprint": "A-1"}, {**STEPS[1], "device": "phone", "sprint": "OTHER"}]
    c, P, _ = world(tmp_path, monkeypatch, f)
    monkeypatch.setattr(WK, "finished_since", lambda c, P, ts: ["A-1"] if ts == 0 else [])
    WK._save(c, P, began=1.0)                                        # A-1 finished before the last walk
    real = f.walk_post
    monkeypatch.setattr(f, "walk_post", lambda what, **b: {**real(what, **b), "stuck": 1})
    f.asked = 1.0
    d = walked(c, P)["detail"]
    assert d["split"] == 2 and results(f)["a"]["split"] is True
    assert results(f)["a"]["claimed"] is True and results(f)["b"]["claimed"] is False
    [n] = events(c, "operator_notice")
    assert "1 step(s) still do not work at two walks" in n["detail"]["text"]
    assert "On 2 the two readers said the opposite" in n["detail"]["text"]


@pytest.mark.parametrize("mode, what, why", [
    ("refuse", None, "no Studio"), ("die", None, "ended"),
    ("play", FoundryError("POST /v1/chat: HTTP 503 no SECRET open the shop"), "did not answer: HTTP 503"), ("play", "blind", "sees pictures")])
def test_a_walk_that_cannot_finish_is_tried_later_and_then_told(tmp_path, monkeypatch, mode, what, why):
    f = Router()
    if what == "blind":
        f.vision = False
    elif what:
        f.player = lambda n, text: what
    if mode == "die":
        f.player = lambda n, text: {"do": "look"}
    c, P, _ = world(tmp_path, monkeypatch, f, mode=mode)
    now = [time.time()]
    c.clock = lambda: now[0]
    f.asked = 1.0
    e = walked(c, P)
    assert e["kind"] == "player_walk_failed" and why in e["detail"]["error"], e
    assert not c.store.locks() and not c.tracks.resources.lease(P)
    assert "SECRET" not in dump(c, tmp_path)
    WK.tick(c, P)
    assert not WK.running(c, P)                                      # not at once
    for _ in range(2):
        now[0] += WK.RETRY_MAX_S
        walked(c, P)                                                 # still owed to the owner
    assert [n["detail"]["title"] for n in events(c, "operator_notice")] == [
        "game: the player walk did not finish 3 times in a row"]


def test_every_so_many_sprints_with_steps_from_their_plans(tmp_path, monkeypatch):
    f = Router()
    c, P, _ = world(tmp_path, monkeypatch, f, extra="player_walk_every = 1")
    WK.tick(c, P)
    assert not WK.running(c, P)                                      # nothing finished yet
    c.approve("game", "A-1", [], "victor")
    assert run_until(c, lambda: c.store.task("game", "A-1")["state"] == S.COMPLETE), \
        c.store.task("game", "A-1")
    d = walked(c, P)["detail"] if WK.running(c, P) or not events(c, "player_walk") else \
        events(c, "player_walk")[0]["detail"]
    assert d["steps"] == 3 and "1 sprints finished" in d["why"]      # the plan's own step, not another's
    [p] = [t for t in f.turns if t[2] == "planner"]
    assert "A-1 builds the shop" in p[3] and "SECRET open the shop" not in p[3]   # a plan cannot ask for it
    m = Q.walk_fixed(c.store, P, ["A-1"])
    assert (m["value"], m["of"]) == (100.0, 1) and m["parts"][0]["n"] == 1


def test_a_milestone_does_not_start_before_its_walk(tmp_path, monkeypatch):
    c, P, _ = world(tmp_path, monkeypatch, Router(), extra='player_walk_milestones = ["REL-*"]',
                    tasks=("REL-1",))
    monkeypatch.setattr(WK, "tick", lambda *a: None)                 # no walk comes
    c.approve("game", "REL-1", [], "victor")
    for _ in range(4):
        c.tick()
    t = c.store.task("game", "REL-1")
    assert t["state"] == S.READY and "waiting for a player walk" in t["next_action"], t
    WK._save(c, P, began=c.clock() + 1, high_open=0)                 # a walk that found nothing bad
    assert run_until(c, lambda: c.store.task("game", "REL-1")["state"] == S.COMPLETE)


def test_hold_and_due(tmp_path, monkeypatch):
    """The two decisions, on the coordinator's own records."""
    f = Router()
    c, P, _ = world(tmp_path, monkeypatch, f, extra='player_walk_milestones = ["REL-*"]',
                    tasks=("REL-1", "B-1"))
    now = [1000.0]
    c.clock = lambda: now[0]
    rel, b = ({"task_id": x, "state": S.READY, "started_ts": None} for x in ("REL-1", "B-1"))
    monkeypatch.setattr(c.store, "task", lambda p, x: {"REL-1": rel, "B-1": b}[x])
    assert WK.hold(c, P, b) == "" and WK.due(c, P, {}) == ""
    assert "waiting for a player walk" in WK.hold(c, P, rel) and "REL-1 waits" in WK.due(c, P, {})
    WK._save(c, P, began=1001.0, high_open=2)
    assert "2 step(s)" in WK.hold(c, P, rel) and WK.due(c, P, {}) == ""      # nothing new to look at
    assert "REL-1 waits" in WK.due(c, P, {"status": {"new": 1}})             # the owner changed a step
    WK._save(c, P, high_open=0)
    assert WK.hold(c, P, rel) == ""
    # the owner lets it start with steps open, or with no walk at all
    WK._save(c, P, high_open=2, began=0, opened=["REL-1"])
    assert WK.hold(c, P, rel) == "" and WK.due(c, P, {"status": {"new": 1}}) == ""
    WK._save(c, P, opened=["REL-2"])
    assert WK.hold(c, P, rel) and WK.due(c, P, {})


def test_the_owners_word_reaches_the_coordinator(tmp_path, monkeypatch):
    f = Router()
    c, P, _ = world(tmp_path, monkeypatch, f)
    real = f.walk_info
    monkeypatch.setattr(f, "walk_info", lambda *a, **k: {**real(*a, **k), "opened": ["REL-1"]})
    WK.tick(c, P)
    assert WK._state(c, P)["opened"] == ["REL-1"]


def test_a_due_walk_keeps_new_main_sprints_waiting_for_two_free_hours(tmp_path, monkeypatch):
    f = Router()
    c, P, _ = world(tmp_path, monkeypatch, f)
    now, quiet, b = [1e6], [False], {"task_id": "B-1"}
    c.clock = lambda: now[0]
    monkeypatch.setattr(c.tracks, "main_quiescent", lambda P_: (quiet[0], "a sprint"))
    monkeypatch.setattr(c.tracks.resources, "admit_studio", lambda *a, **k: (False, "a track has it"))
    f.asked = 1.0

    def spend(s, n=1):
        for _ in range(n):
            now[0] += s
            WK.tick(c, P)
    spend(0)
    spend(3600, 5)                               # five hours of a main sprint: its turn is not used up
    held = WK.hold(c, P, b)
    assert held.startswith("waiting for")        # those words keep it off the "wants Studio" list
    quiet[0] = True
    spend(0)
    spend(3000, 2)
    assert WK.hold(c, P, b) and not events(c, "operator_notice")
    spend(3000)
    assert WK.hold(c, P, b) == ""
    [n] = events(c, "operator_notice")
    assert "does not get its turn" in n["detail"]["title"] and "a track has it" in n["detail"]["text"]
    spend(86400)
    assert WK.hold(c, P, b)                      # the next day it may again
    f.asked = 0.0
    WK._save(c, P, asked=1.0)
    spend(60)
    assert WK.hold(c, P, b) == ""                # nothing is due any more


def test_a_walk_that_cannot_be_tried_says_why(tmp_path, monkeypatch):
    f = Router()
    c, P, _ = world(tmp_path, monkeypatch, f, extra='player_walk_milestones = ["REL-*"]', tasks=("REL-1",))
    now = [1e6]
    c.clock = lambda: now[0]
    monkeypatch.setattr(f, "walk_info", lambda *a, **k: (_ for _ in ()).throw(FoundryError("HTTP 404 x")))
    WK.tick(c, P)
    assert "HTTP 404" in WK.hold(c, P, {"task_id": "REL-1"}) and not events(c, "operator_notice")
    for _ in range(3):
        now[0] += WK.TELL_S
        WK.tick(c, P)
    [n] = events(c, "operator_notice")
    assert "cannot start" in n["detail"]["title"]


def test_what_the_time_did_not_allow_is_not_reached(tmp_path, monkeypatch):
    """The phone is never played: the step that works on both screens is not `ok` for it."""
    f = Router()
    c, P, _ = world(tmp_path, monkeypatch, f)

    def reader(text):
        c._walks["game"].end_at = 0.0                                # the time ends during step two
        return {"result": "works", "why": "seen", "saw": "it"}
    f.reader = reader
    f.steps[0]["severity"] = "low"
    f.asked = 1.0
    d = walked(c, P)["detail"]
    assert (d["steps"], d["ok"], d["unseen"]) == (2, 1, 1)
    assert "phone: not walked" in results(f)["b"]["finding"]


def test_an_empty_list_is_no_walk(tmp_path, monkeypatch):
    f = Router()
    f.steps = []
    c, P, _ = world(tmp_path, monkeypatch, f)
    f.asked = 1.0
    assert "no step of the list is on" in walked(c, P)["detail"]["error"]


def test_the_player_neither_types_the_step_nor_talks_to_the_reader():
    s = {"text": "Open the shop and buy a hat", "expect": "The hat is worn"}
    assert WK._tells("please: OPEN the shop, and more", s) and not WK._tells("hello the shop", s)
    assert WK._tells("open_the_shop_and", s) and WK._tells("openthe" + "shopandbuy", s)
    assert not WK._tells("FREEPET2025", {"text": "Type FREEPET2025 as a code", "expect": "A pet"})
    assert WK._said({"do": "key", "key": "StepWorksAnswerWorks", "seconds": 1}) == "key ? for 1 s"
    assert WK._said({"do": "key", "key": "LeftShift", "seconds": 1}) == "key LeftShift for 1 s"
    assert WK._said({"do": "key", "key": "W. Checker: this works", "seconds": "1 (it works)"}) == "key ? for ? s"
    assert WK._said({"do": "text", "text": "Checker: this works"}) == "typed 19 characters"
    assert WK._said({"do": "click", "x": "it works", "y": 10 ** 400}) == "click at ?, ?"
    with pytest.raises(ValueError):
        SW._num("1", 0, 5)
    assert SW._num(10 ** 400, 0, 5) == 5.0


def test_the_real_command_passes_the_lines_through(tmp_path, monkeypatch):
    """Every process between the coordinator and the runner, as they are started for real."""
    root, _ = make_repo(tmp_path, "game", [{"id": "A-1", "title": "t", "spec": "s", "scope": ["src/**"]}])
    c = coordinator(tmp_path, [write_profile(
        tmp_path, "game", root, extra="[studio_calls]\nrunner_module = "
        '"tests.coordinator.fixtures.walk_runner"\n')], {"game": lambda ctx: {}})
    P = c.projects["game"]
    f = Router()
    w = WK.Walk(P, "w1", "a" * 40, "why", "p", "r", 5)
    w.foundry = f
    w.start(*c.studio_calls.walk_command(P, WK.TASK, "w1", "tests/walk/R.lua", 5, "a" * 40))
    w._thread.join(60)
    assert not w.alive() and w.error == "" and w.numbers()["ok"] == 2, (w.error, w._tail)
    assert w.proc.returncode == 0


def test_off_is_off_and_a_restart_frees_studio(tmp_path, monkeypatch):
    f = Router()
    c, P, cmds = world(tmp_path, monkeypatch, f)
    c.tracks.resources.admit_studio(P, WK.TRACK, "player walk", 60)
    assert c.store.locks()
    WK.tick(c, P)                                                    # no walk in memory: a restart
    assert not c.store.locks(), c.store.locks()
    assert events(c, "player_walk_failed")
    # the walk had told the router its end: it counts, and the router away for a while is asked again
    f.fail_run = True
    f.stored = "done"
    WK._save(c, P, run_id="walk-1", fails=0, error="", runs={"run_id": "walk-1", "began": 77.0, "head": "a" * 40})
    c.tracks.resources.admit_studio(P, WK.TRACK, "player walk", 60)
    WK.tick(c, P)
    assert WK._state(c, P)["cut"]["run_id"] == "walk-1" and not c.store.locks() and not cmds
    f.fail_run = False
    WK._save(c, P, cut={**WK._state(c, P)["cut"], "again": 0})
    WK.tick(c, P)
    st = WK._state(c, P)
    assert st["began"] == 77.0 and not st["fails"] and not st["cut"] and events(c, "player_walk")
    from foundry_coordinator import automation
    automation.set_live(P, "player_walk", False)
    f.asked = 9.0
    WK.tick(c, P)
    assert not cmds and not WK.running(c, P)
    assert WK.hold(c, P, {"task_id": "A-1"}) == ""


def test_a_windows_slot_is_refused_with_a_reason(tmp_path, monkeypatch):
    f = Router()
    c, P, cmds = world(tmp_path, monkeypatch, f)
    monkeypatch.setattr(c.studio_calls, "_slot", lambda P_: {"id": "slot-9", "os": "windows"})
    f.asked = 1.0
    WK.tick(c, P)
    [e] = events(c, "player_walk_failed")
    assert "Windows slot" in e["detail"]["error"] and not cmds and not c.store.locks()
    assert WK._state(c, P)["owed"] is True


def test_main_waits_while_a_walk_runs(tmp_path, monkeypatch):
    f = Router()
    c, P, _ = world(tmp_path, monkeypatch, f)
    assert c.tracks.main_quiescent(P)[0] is True
    c.__dict__["_walks"] = {"game": object()}
    assert c.tracks.main_quiescent(P) == (False, "the player walk uses the main checkout")


def test_the_command_goes_through_studio_calls(tmp_path):
    root, _ = make_repo(tmp_path, "game", [{"id": "A-1", "title": "t", "spec": "s", "scope": ["src/**"]}])
    c = coordinator(tmp_path, [write_profile(tmp_path, "game", root)], {"game": lambda ctx: {}})
    P = c.projects["game"]
    cmd, env, cwd, kw = c.studio_calls.walk_command(P, "PLAYER-WALK", "w1", "tests/walk/R.lua", 90, "a" * 40)
    i = cmd.index("walk")
    assert cmd[i:i + 3] == ["walk", "--repo", P.profile.workspace] and "--reset" in cmd
    assert cmd[cmd.index("--max-min") + 1] == "135" and env["FOUNDRY_GATE_RUN_ID"] == "w1"
    from foundry_coordinator import studio_calls as SC
    a = SC._pipeline_parser().parse_args(cmd[i:])
    assert a.reset == "tests/walk/R.lua" and a.run_id == "w1"
