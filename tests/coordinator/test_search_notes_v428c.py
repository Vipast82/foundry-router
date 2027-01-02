"""v0.181.428: notes chosen by words and files (memory/choice.py), the sessions' own search over worked
examples and notes (session_search.py, session_search_config.py) and the list of notes to look at
(memory/care.py). Made-up games in real git repositories; the search runs as the process Kilo starts."""

import json
import os
import subprocess
import sys
import time

import pytest

from foundry_automation import jsonc
from foundry_client.client_requests import RequestQueue
from foundry_coordinator import cli
from foundry_coordinator import session_search as SS
from foundry_coordinator import session_search_config as SC
from foundry_coordinator import kilo_config as KC
from foundry_coordinator import work_cards as WC
from foundry_coordinator.control import ControlChannel
from foundry_coordinator.memory import care, choice
from foundry_coordinator.memory import dates as D
from tests.coordinator.helpers import coordinator, git, make_repo, run_until, write_ok, write_profile
from tests.coordinator.test_memory import MemFoundry, _mem

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
KILO = """{
  // written by hand
  "model": "foundry/x",
  "agent": {
    "code": {"model": "x", "permission": {"*": "allow", "bash": {"*": "ask"}}},
    "reviewer": {"permission": {"*": "deny"}},
    "helper": {"mode": "subagent"} // has none
  },
  "mcp": {
    "git": {"enabled": true},
  }
}
"""
RULES = '\n[role_rules.implementer]\nagent = "code"\n[role_rules.reviewer]\nagent = "reviewer"\n'
TASKS = [{"id": "T1", "title": "The lamp shop opens", "spec": "Sell lamps.", "scope": ["src/shop/lamp.lua", "src/index.lua"]},
         {"id": "T2", "title": "Birds fly over the river", "spec": "Birds cross the river.", "scope": ["src/index.lua"]}]


def notes_of(root, n=60):
    """A file many notes name, one note that is about each task's own matter."""
    _mem(root, "KNOWN_ISSUES.md", "# Known issues\n\n## Known issues\n\n" + "".join(
        f"- Entry {i} of src/index.lua moved the count to {100 + i}; sprint S{i} did it for its thing{i}.\n" for i in range(n))
        + "- The lamp glass is drawn twice when the shop opens: clear the old lamps first.\n"
        + "- Birds lose their shadow over the river because the water plane hides it.\n")
    _mem(root, "DECISIONS.md", "# Decisions\n\n## One\n\n- Money is always a whole number.\n")


@pytest.fixture()
def world(tmp_path, monkeypatch):
    def make(automation="", rules=RULES, kilo=KILO, tasks=TASKS):
        root, _ = make_repo(tmp_path, "game", tasks)
        notes_of(root)
        if kilo is not None:
            (root / "kilo.jsonc").write_text(kilo, encoding="utf-8", newline="\n")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "notes")
        pf = write_profile(tmp_path, "game", root, extra=f"[automation]\n{automation}\n" + rules)
        w = type("W", (), {})()
        w.seen = []

        def run(ctx):
            w.seen.append((ctx["task_id"], ctx["prompt"]))
            return write_ok("src/shop/lamp.lua")(ctx)
        w.root, w.pf, w.state = root, pf, tmp_path / "state"
        w.c = coordinator(tmp_path, [pf], {"game": run}, store_path=w.state / "coordinator.sqlite")
        w.P = w.c.projects["game"]
        w.kilo = lambda: (root / "kilo.jsonc").read_text(encoding="utf-8")
        return w
    return make


def ready(w):
    """The dates are read in a thread."""
    w.c.memory.tick(w.P)
    th = w.c.memory.dates.live.get("game")
    if th:
        th.join(60)
    return D.of(w.c.store.q, "game")


def turn(w, on):
    """The setting as a deployed revision changes it."""
    from foundry_coordinator.automation import set_live
    set_live(w.P, "session_search", on)
    w.c.__dict__.get("_session_search", {"at": {}})["at"].clear()
    SC.tick(w.c, w.P)


def client(w, busy=False, clock=time.time):
    """Foundry Client's own queue of requests, with a server that can be restarted at once or not yet."""
    class Proc:
        restarts, pending_restart, pending_reason, restart_result, state = 0, False, "", "", "running"
        spec = type("S", (), {"label": "Kilo"})()

    class Mgr:
        cfg = {"client": {"state_dir": str(w.state)}, "components": {"kilo": {"enabled": True}}}

        def __init__(self):
            self.procs, self.clock = {"kilo": Proc()}, clock

        def restart(self, comp, force=False):
            self.procs[comp].pending_restart, self.procs[comp].pending_reason = busy, "1 session runs"
            if not busy:
                self.procs[comp].restarts += 1
            return {"result": "waiting" if busy else ""}

        def cancel_restart(self, comp):
            self.procs[comp].pending_restart = False

        def _event(self, *a):
            pass
    return RequestQueue(Mgr())


def again(w):
    """The next look, a minute later."""
    w.c._session_search["at"].clear()
    SC.tick(w.c, w.P)
    return SC.status(w.c, w.P)


def placed(w, on=True):
    """Switched, and the agent server reloaded."""
    turn(w, on)
    client(w).poll()
    return again(w)


# ---- the choice of notes --------------------------------------------------------------------------

def test_words_and_files_find_the_note_about_the_task(world):
    w = world()
    ready(w)
    spec = w.P.adapter.describe("T2")
    old = w.c.memory.slice(w.P, spec, budget_tokens=400)
    new = w.c.memory.slice(w.P, spec, budget_tokens=400, how="words_files")
    assert "lose their shadow" not in old["text"] and "lose their shadow" in new["text"]
    assert new["tokens"] <= 400 and old["tokens"] <= 400
    # what a session always gets comes first, as before
    assert [e["text"] for e in new["entries"]][0] == [e["text"] for e in old["entries"]][0] == "- Money is always a whole number."


def test_of_equals_the_newer_note_wins_with_and_without_dates(world):
    w = world()
    want = choice.Want(words={"zebra": 1.0})
    w.c.memory.add(w.P, "CONVENTIONS.md", "Zoo", "A zebra eats grass in the morning hours.", "t")
    w.c.memory.add(w.P, "CONVENTIONS.md", "Zoo", "A zebra drinks water at night instead, always.", "t")
    w.c.memory.reindex(w.P)
    t = choice.table_for(w.c.store.q, "game")
    a, b = [e["entry_id"] for e in w.c.memory.entries(w.P, "CONVENTIONS.md") if "zebra" in e["text"]]
    first = lambda dates: choice.choose(t, want, dates, room=500)[0][1]["entry_id"]       # noqa: E731
    assert first({}) == b                          # no dates yet: the later one in the file
    assert first({a: 200.0, b: 100.0}) == a and first({a: 100.0, b: 200.0}) == b


def test_a_note_said_twice_takes_one_place_and_a_resolved_one_stands_behind(world):
    w = world()
    _mem(w.root, "CONVENTIONS.md", "# C\n\n## Zoo\n\n- The zebra needs a gate of four metres in the north wall.\n"
                                   "- The zebra needs a gate of four metres in the south wall.\n"
                                   "- Every zebra has a name tag.\n\n## Resolved\n\n- A zebra once ate the lunch of our guard.\n")
    w.c.memory.reindex(w.P)
    got = [e["text"] for _, e in choice.choose(choice.table_for(w.c.store.q, "game"), choice.Want(words={"zebra": 1.0}),
                                               {}, room=500)]
    assert sum("four metres" in x for x in got) == 1 and got[-1] == "- A zebra once ate the lunch of our guard."


def test_a_comment_is_no_note_and_a_full_room_is_never_passed(world):
    w = world()
    _mem(w.root, "CONVENTIONS.md", "# C\n\n## Zoo\n\n<!-- zebra import -->\n\n" + "".join(
        f"- A zebra {x} {x}food {x}house {x}water {x}road {i}.\n" for i, x in enumerate(
            "lion tiger bear wolf fox owl crow mouse snake goose".split())))
    w.c.memory.reindex(w.P)
    t = choice.table_for(w.c.store.q, "game")
    for room in (0, 20, 60, 90):
        got = choice.choose(t, choice.Want(words={"zebra": 1.0}), {}, room=room, cost=lambda e: 30)
        assert len(got) == (0 if room < 30 else room // 30) and not any("import" in e["text"] for _, e in got)


def test_without_a_full_text_table_the_same_notes_are_found(world):
    w = world()
    w.c.memory.reindex(w.P)
    spec = w.P.adapter.describe("T2")
    a = w.c.memory.slice(w.P, spec, budget_tokens=400, how="words_files")
    w.c.memory.index.fts = False
    b = w.c.memory.slice(w.P, spec, budget_tokens=400, how="words_files")
    assert "lose their shadow" in a["text"] and "lose their shadow" in b["text"]


def test_a_session_keeps_its_first_choice_and_gets_only_what_is_new(world):
    w = world('memory_choice = "words_files"')
    ready(w)
    spec = w.P.adapter.describe("T2")
    one = w.c.memory.prompt_block(w.P, "T2", "s1", spec=spec)
    assert "lose their shadow" in one
    w.c.memory.add(w.P, "KNOWN_ISSUES.md", "Known issues", "Birds over the river must fly higher than the bridge.", "t")
    w.c.memory.add(w.P, "sprints/T2.md", "State", "The birds have wings now.", "t")
    w.c.memory.reindex(w.P)
    two = w.c.memory.prompt_block(w.P, "T2", "s1", spec=spec)
    old = [x for x in one.split("\n") if x.startswith("- ")]
    assert set(old) <= set(two.split("\n")) and "wings now" in two and "higher than the bridge" not in two
    row = w.c.store.q("SELECT entries, prompts FROM memory_slices WHERE session_id='s1'")[0]
    why = {e["why"] for e in json.loads(row["entries"]) if e["why"].startswith("match")}
    assert row["prompts"] == 2 and "match 0" not in why
    # another session of the sprint chooses afresh
    assert "higher than the bridge" in w.c.memory.prompt_block(w.P, "T2", "s2", spec=spec)
    # a switch back does not reach a session that has begun, and one begun before keeps the old choice
    from foundry_coordinator.automation import set_live
    set_live(w.P, "memory_choice", "files")
    assert w.c.memory.prompt_block(w.P, "T2", "s1", spec=spec) == two
    was = w.c.memory.prompt_block(w.P, "T2", "s3", spec=spec)
    set_live(w.P, "memory_choice", "words_files")
    assert w.c.memory.prompt_block(w.P, "T2", "s3", spec=spec) == was


@pytest.mark.parametrize("how", ["", 'memory_choice = "files"\nsession_search = false'])
def test_as_delivered_nothing_is_different(world, how):
    """The row, the prompt, the snapshot, the config and the session's rules are those of before."""
    from foundry_coordinator.memory import slices
    w = world(how)
    before = w.kilo()
    assert run_until(w.c, lambda: w.seen, 20) or not w.seen
    w.c.approve("game", "T1", [], "victor")
    assert run_until(w.c, lambda: w.seen, 40)
    spec = w.P.adapter.describe("T1")
    want = slices.select(w.c.memory.entries(w.P), spec, "", 3000, 8)["entries"]
    assert slices.render(want, "T1").strip() in w.seen[0][1]
    row = json.loads(w.c.store.q("SELECT entries FROM memory_slices")[0]["entries"])
    assert all(set(e) == {"file", "heading", "hash", "why"} for e in row)
    snap = w.c.memory.snapshot(w.P)
    assert "care" not in snap and "search_tool" not in snap
    assert w.kilo() == before and not (w.root / "src").joinpath("x").exists()
    assert not any("foundry-past" in json.dumps(w.c._session_rules(w.P, spec, p, r)) for p, r in (
        ("implement", "implementer"), ("review", "reviewer")))
    assert not w.c.store.q("SELECT 1 FROM sqlite_master WHERE name='memory_dates'")


def test_the_running_coordinator_sends_the_new_choice(world):
    w = world('memory_choice = "words_files"')
    w.c.approve("game", "T1", [], "victor")
    assert run_until(w.c, lambda: w.seen, 40)
    assert "drawn twice when the shop opens" in w.seen[0][1] and w.seen[0][1].count("## Project memory") == 1


def test_dates_come_from_git_once_and_later_notes_get_their_own(world, monkeypatch):
    w = world('memory_choice = "words_files"')
    from tests.coordinator.helpers import GIT_ENV
    env = {"GIT_COMMITTER_DATE": "2026-02-03T04:05:06Z", "GIT_AUTHOR_DATE": "2026-02-03T04:05:06Z"}
    for k, v in env.items():
        monkeypatch.setitem(GIT_ENV, k, v)
    _mem(w.root, "CONVENTIONS.md", "# C\n\n## Zoo\n\n- Zebras sleep.\n")
    git(w.root, "add", "-A")
    git(w.root, "commit", "-qm", "zoo")
    got = ready(w)
    ids = {e["text"]: e["entry_id"] for e in w.c.memory.entries(w.P)}
    assert got[ids["- Zebras sleep."]] == 1770091506 and set(ids.values()) == set(got)
    calls = []
    monkeypatch.setattr(D.Dates, "_fill", lambda *a: calls.append(a))
    _mem(w.root, "CONVENTIONS.md", "# C\n\n## Zoo\n\n- Zebras sleep.\n- Zebras wake.\n")
    again = ready(w)
    new = next(e["entry_id"] for e in w.c.memory.entries(w.P) if "wake" in e["text"])
    assert abs(again[new] - time.time()) < 60 and again[ids["- Zebras sleep."]] == 1770091506 and not calls


def test_a_note_the_coordinator_writes_gets_its_day_and_is_the_newest(world):
    w = world('memory_choice = "words_files"')
    _mem(w.root, "CONVENTIONS.md", "# C\n\n## Zoo\n\n- A zebra eats grass in the morning hours.\n")
    git(w.root, "add", "-A")
    git(w.root, "commit", "-qm", "zoo")
    ready(w)
    w.c.memory.tick(w.P)
    w.c.memory.add(w.P, "CONVENTIONS.md", "Zoo", "A zebra drinks water at night instead, always.", "t")
    new = next(e["entry_id"] for e in w.c.memory.entries(w.P) if "drinks" in e["text"])
    first = lambda: choice.choose(choice.table_for(w.c.store.q, "game"), choice.Want(words={"zebra": 1.0}),      # noqa: E731
                                  D.of(w.c.store.q, "game"), (), 300)[0][1]["text"]
    assert new not in D.of(w.c.store.q, "game") and "drinks" in first()          # before the next look too
    w.c.memory.tick(w.P)
    assert abs(D.of(w.c.store.q, "game")[new] - time.time()) < 60 and "drinks" in first()
    assert "date not known" not in hit(w, "zebra drinks")


def test_dates_that_cannot_be_read_hold_up_nothing(world, monkeypatch):
    w = world('memory_choice = "words_files"')
    monkeypatch.setattr(D, "LOG", ("no-such-command",))
    assert ready(w) == {} and "game" not in w.c.memory.dates.ready
    assert "lose their shadow" in w.c.memory.slice(w.P, w.P.adapter.describe("T2"))["text"]


# ---- the config -----------------------------------------------------------------------------------

def test_switched_on_everybody_is_denied_and_off_the_old_text_is_back(world):
    w = world()
    before = w.kilo()
    turn(w, True)
    d = jsonc.parse(w.kilo())
    assert d["mcp"]["foundry-past"]["command"][-4:] == ["--project", "game", "--workspace", w.P.profile.workspace]
    assert d["permission"] == {SC.DENY: "deny"}
    for name in ("code", "reviewer", "helper"):
        assert list(d["agent"][name]["permission"].items())[-1] == (SC.DENY, "deny"), name      # the last rule that fits counts
    assert d["agent"]["code"]["permission"]["bash"] == {"*": "ask"} and "// written by hand" in w.kilo()
    assert SC.status(w.c, w.P)["on"] is False and "waits for a quiet moment" in w.c.memory.snapshot(w.P)["search_tool"]["why"]
    client(w).poll()
    assert again(w)["on"] is True and w.c.memory.snapshot(w.P)["search_tool"] == {"on": True, "why": ""}
    text = w.kilo()
    turn(w, True)
    assert w.kilo() == text                       # once written it stays
    turn(w, False)
    assert w.kilo() == before and SC.status(w.c, w.P)["on"] is False
    assert "it is taken out; it waits" in w.c.memory.snapshot(w.P)["search_tool"]["why"]
    client(w).poll()
    again(w)
    assert "search_tool" not in w.c.memory.snapshot(w.P)
    assert not w.c._session_rules(w.P, w.P.adapter.describe("T1"), "review", "reviewer")[-1]["permission"].startswith("foundry-past")
    os.remove(w.root / "kilo.jsonc")
    turn(w, False)                                # nothing left to do: the file is not asked for


def test_only_a_new_building_session_may_call_it(world):
    w = world()
    spec = w.P.adapter.describe("T1")
    was = {(p, r): w.c._session_rules(w.P, spec, p, r) for p, r in (
        ("implement", "implementer"), ("closeout", "implementer"), ("checks", "implementer"), ("review", "reviewer"),
        ("plan", "planner"))}
    from foundry_coordinator import checks_first
    placed(w)
    allow = [{"permission": "foundry-past_find", "pattern": "*", "action": "allow"}]
    deny = [{"permission": "foundry-past_*", "pattern": "*", "action": "deny"}]
    for (p, r), old in was.items():
        now = w.c._session_rules(w.P, spec, p, r)
        assert now == old + (allow if r == "implementer" and p != checks_first.PHASE else deny), (p, r)
    w.P.profile.__dict__["lane_host"] = "slot-1"       # a lane on another computer
    assert w.c._session_rules(w.P, spec, "implement", "implementer")[-1:] == deny


@pytest.mark.parametrize("bad, why", [
    ('{"agent": {"code": ', "is not valid"),
    ('[1]', "is not an object"),
    ('{"agent": {"other": {}}}', "'code' is not in it"),
    ('{"agent": {"code": {"permission": "allow"}}}', "permissions of the agent 'code'"),
    ('{"agent": {"code": {}}, "mcp": {"servers": {}}}', "list of servers"),
    ('{"agent": {"code": {}}, "permission": "ask"}', "its permissions"),
    (None, "cannot be read")])
def test_a_config_of_another_form_is_left_alone_and_the_status_says_so(world, bad, why):
    w = world(kilo=bad)
    turn(w, True)
    assert (w.kilo() if bad else os.path.exists(w.root / "kilo.jsonc")) == (bad or False)
    st = w.c.memory.snapshot(w.P)["search_tool"]
    assert st["on"] is False and why in st["why"] and "kilo.jsonc" in st["why"]
    assert not [x for x in os.listdir(w.root) if ".bak-" in x or x.endswith(".tmp")]
    assert w.c._session_rules(w.P, w.P.adapter.describe("T1"), "implement", "implementer")[-1]["action"] == "deny"
    if bad:                                        # put right: it is written at the next look
        (w.root / "kilo.jsonc").write_text(KILO, encoding="utf-8", newline="\n")
        assert placed(w)["on"] is True


def test_without_role_rules_it_is_not_written(world):
    w = world(rules="")
    turn(w, True)
    assert w.kilo() == KILO and "no role rules" in SC.status(w.c, w.P)["why"]


def test_a_regenerated_main_config_keeps_it_and_a_track_looks_into_its_own_folder(world, tmp_path):
    w = world()
    rules = w.P.profile.raw["role_rules"]
    track = type("T", (), {"worktree": str(tmp_path / "wt"), "needs": ["none"], "name": "x"})()
    plain = open(KC.track_kilo_config(track, profile=w.P.profile), encoding="utf-8").read()
    assert "foundry-past" not in plain
    turn(w, True)
    KC.regenerate(w.P.profile, rules, apply=True)
    text = w.kilo()
    assert jsonc.parse(text)["agent"]["code"]["permission"][SC.DENY] == "deny"
    turn(w, True)
    assert w.kilo() == text
    got = jsonc.parse(open(KC.track_kilo_config(track, profile=w.P.profile), encoding="utf-8").read())
    assert got["mcp"]["foundry-past"]["command"][-1] == str(tmp_path / "wt")
    assert all(got["agent"][a]["permission"][SC.DENY] == "deny" for a in ("code", "reviewer", "helper"))
    KC.track_kilo_config(track, profile=w.P.profile)          # the same again: nothing to rewrite
    turn(w, False)
    assert "foundry-past" not in open(KC.track_kilo_config(track, profile=w.P.profile), encoding="utf-8").read()


def test_no_other_session_gets_it_whatever_its_own_rules_allow(world):
    """The agent's rules in the config, then the session's: the last that fits counts."""
    from foundry_coordinator import lead as LD
    w = world()
    spec = w.P.adapter.describe("T1")
    kinds = {"write": LD.lead_write_permissions(w.P, spec), "track": LD.track_repair_permissions(w.P),
             "read": LD.lead_permissions(w.P, spec)}

    def lead(perms):
        return [*perms, *SC.rules(w.c, w.P, "lead", False)]
    assert all(lead(p) == p for p in kinds.values())                  # off: as before
    placed(w)
    agents = jsonc.parse(w.kilo())["agent"]
    mine = lambda a: [{"permission": k, "pattern": "*", "action": v} for k, v in agents[a]["permission"].items()      # noqa: E731
                      if isinstance(v, str)]
    what = {("lead", k): LD.kilo_decision(mine("code") + lead(p), SS.NAME, "*") for k, p in kinds.items()}
    for phase, role in (("review", "reviewer"), ("plan", "planner"), ("checks", "implementer")):
        what[role, phase] = LD.kilo_decision(mine("code") + w.c._session_rules(w.P, spec, phase, role), SS.NAME, "*")
    what["helper", ""] = LD.kilo_decision([*mine("code"), *w.P.adapter.helper_permissions(spec),
                                           *SC.rules(w.c, w.P, "helper", False)], SS.NAME, "*")
    assert set(what.values()) == {"deny"}, what
    assert LD.kilo_decision(mine("code") + w.c._session_rules(w.P, spec, "implement", "implementer"), SS.NAME, "*") == "allow"
    assert LD.kilo_decision(mine("code") + kinds["write"], SS.NAME, "*") == "allow"      # why the rule is needed
    turn(w, False)                                 # the server still runs until the reload
    assert LD.kilo_decision(mine("code") + lead(kinds["write"]), SS.NAME, "*") == "deny"


@pytest.mark.parametrize("on", [False, True])
def test_a_running_lead_with_write_access_is_denied_it(tmp_path, on):
    from tests.coordinator import test_lead_e2e as E
    client = E.E2EClient(E.primary_script([]), lambda ctx: E.lead_reply(E.game_assignment()))
    e = E._game_with(tmp_path, client, write_access=True)
    if on:
        from foundry_coordinator.automation import set_live
        set_live(e["P"], "session_search", True)
    e["c"].approve("game", E.TID, [], "victor")
    lead = lambda: [s for s in client.starts if s["metadata"].get("role") == "lead"]      # noqa: E731
    assert run_until(e["c"], lead, limit=60)
    rules = lead()[0]["permissions"]
    assert any(r["permission"] == "*" and r["action"] == "allow" for r in rules)
    assert (rules[-1] == {"permission": SC.DENY, "pattern": "*", "action": "deny"}) is on
    assert on or not any("foundry-past" in str(r) for s in client.starts for r in s["permissions"])


def test_it_is_in_place_only_after_the_reload_and_a_given_up_one_is_asked_again(world, monkeypatch):
    w = world()
    now = [time.time()]
    w.c.clock = lambda: now[0]
    build = lambda: w.c._session_rules(w.P, w.P.adapter.describe("T1"), "implement", "implementer")[-1]["action"]      # noqa: E731
    asked = lambda: len(w.c.store.q("SELECT 1 FROM events WHERE kind='client_request'"))      # noqa: E731
    turn(w, True)
    q = client(w, busy=True, clock=w.c.clock)
    q.poll()
    for _ in range(3):
        now[0] += 60
        st = again(w)
    assert (st["on"], build(), asked()) == (False, "deny", 1)
    assert "waits for a quiet moment to reload the agent server (Foundry Client waits until no session works)" in (
        w.c.memory.snapshot(w.P)["search_tool"]["why"])
    was = w.c.memory.snapshot(w.P)["search_tool"]
    q.mgr.procs["kilo"].pending_reason = "3 sessions run"
    q.poll()
    again(w)
    assert w.c.memory.snapshot(w.P)["search_tool"] == was      # another number is no news
    now[0] += 2 * 3600 + 1
    q.poll()                                       # the client gives up
    assert again(w)["on"] is False and asked() == 2 and "gave up" in SC.status(w.c, w.P)["waits"]
    again(w)
    assert asked() == 2                            # once, not at every look
    now[0] += 60
    client(w, clock=w.c.clock).poll()
    assert again(w)["on"] is True and build() == "allow" and asked() == 2
    # a client that cannot do it is not asked every time
    w.c._session_search["state"]["game"]["owed"] = {"reload_kilo": {"file": "x", "at": now[0], "n": 1}}
    for name in os.listdir(w.state / "client-requests" / "results"):
        os.remove(w.state / "client-requests" / "results" / name)
    for _ in range(40):
        now[0] += 60
        again(w)
    assert asked() == 3


def test_a_stop_between_the_file_and_the_request_loses_neither_reload_nor_tracks(world, monkeypatch):
    w = world()
    from foundry_coordinator import client_requests as CR
    w.c.store.x("INSERT INTO tracks (project_id, name, state) VALUES ('game','side','running')")
    with monkeypatch.context() as m:
        def stop(*a, **k):
            raise KeyboardInterrupt
        m.setattr(SC, "_tracks", stop)
        with pytest.raises(KeyboardInterrupt):
            turn(w, True)
    assert "foundry-past" in w.kilo() and not CR.pending(str(w.state))
    del w.c._session_search                        # a new coordinator
    done = []
    monkeypatch.setattr(w.c.tracks, "config_again", lambda P, row: done.append(row["name"]))
    turn(w, True)
    assert [r["kind"] for r in CR.pending(str(w.state))] == ["reload_kilo"] and done == ["side"]
    assert SC.status(w.c, w.P)["on"] is False


@pytest.mark.parametrize("needs", ["[]", '["blender"]'])
def test_a_track_whose_config_cannot_be_written_stays_owed_until_it_is(world, tmp_path, monkeypatch, needs):
    """Through the real track manager, which says a failed write in an event only."""
    w = world()
    now = [time.time()]
    w.c.clock = lambda: now[0]
    wt = tmp_path / "side"
    wt.write_text("no folder")                     # nothing can be written in there
    w.c.store.x("INSERT INTO tracks (project_id, name, state, worktree, needs, sprints, data) VALUES "
                "('game','side','running',?,?,'[]','{}')", (str(wt), needs))
    # two such events for one try: the file as it should be, and the plain copy
    tries = lambda: len(w.c.store.q("SELECT 1 FROM events WHERE kind='track_kilo_config_failed'"))      # noqa: E731
    build = lambda P: SC.rules(w.c, P, "implementer", True)[-1]["action"]      # noqa: E731
    st = placed(w)
    side = w.c.tracks.track_project(w.P, w.c.store.track("game", "side"))
    assert st["on"] is True and "the config of a track is still to be changed (side)" in st["why"]
    assert (build(w.P), build(side), tries()) == ("allow", "deny", 2)
    for _ in range(20):
        now[0] += 60
        again(w)
    assert 4 <= tries() <= 12 and list(SC.status(w.c, w.P)["tracks"]) == ["side"]
    wt.unlink()
    wt.mkdir()
    now[0] += 7200
    st = again(w)
    assert (st["tracks"], st["why"], build(side)) == ({}, "", "allow") and "foundry-past" in (wt / "kilo.jsonc").read_text()
    from foundry_coordinator import services
    with monkeypatch.context() as m:               # and the same when it is switched off
        def full(*a, **k):
            raise OSError("the disk is full")
        m.setattr(services, "track_kilo_config", full)
        turn(w, False)
    assert list(SC.status(w.c, w.P)["tracks"]) == ["side"] and "foundry-past" in (wt / "kilo.jsonc").read_text()
    now[0] += 7200
    client(w, clock=w.c.clock).poll()
    assert not again(w)["files"] and "foundry-past" not in (wt / "kilo.jsonc").read_text()


OC = '\n[clients.oc]\nkind = "opencode"\n'


def test_each_server_counts_by_itself_and_one_nobody_can_reload_is_not_asked_for_ever(world, monkeypatch):
    w = world(rules=RULES + OC)
    oc = w.root / "opencode.jsonc"
    oc.write_text(KILO, encoding="utf-8", newline="\n")
    now = [time.time()]
    w.c.clock = lambda: now[0]
    asked = lambda: len(w.c.store.q("SELECT 1 FROM events WHERE kind='client_request'"))      # noqa: E731
    last = lambda r="implementer": w.c._session_rules(w.P, w.P.adapter.describe("T1"), "implement", r)[-1]      # noqa: E731
    turn(w, True)
    os.rename(w.state / "client-requests" / "reload_opencode-game.json", w.state / "later")
    os.makedirs(w.state / "client-requests" / "processing")
    os.rename(w.state / "later", w.state / "client-requests" / "processing" / "reload_opencode-game.json")
    q = client(w, clock=w.c.clock)
    q.inflight["reload_opencode-game.json"] = {"action": "reload_kilo", "component": "kilo", "since": now[0], "restarts0": 0, "req": {}}
    with monkeypatch.context() as m:               # OpenCode's still waits, Kilo's is done
        m.setattr(q, "_settle", lambda name, real=q._settle: real(name) if "opencode" not in name else None)
        q.poll()
    st = again(w)
    assert st["on"] is True and st["why"] == "it waits for a quiet moment to reload the agent server OpenCode"
    assert last()["action"] == "allow"
    with monkeypatch.context() as m:
        m.setattr(w.P.client, "for_role", lambda r: type("C", (), {"name": "opencode"}), raising=False)
        assert last()["action"] == "deny"
    q.inflight.clear()
    client(w, clock=w.c.clock).poll()              # the client has no OpenCode of its own
    n = asked()
    for _ in range(60):
        now[0] += 3600
        st = again(w)
    assert asked() == n == 2 and st["on"] is True and "does not manage OpenCode" in st["why"] and not st["owed"]
    assert w.c.memory.snapshot(w.P)["search_tool"]["on"] is True
    turn(w, False)
    client(w, clock=w.c.clock).poll()
    for _ in range(60):
        now[0] += 3600
        st = again(w)
    assert asked() == 4 and not (st["files"] or st["owed"] or st["why"]) and w.kilo() == oc.read_text(encoding="utf-8") == KILO
    assert not any("foundry-past" in last(r)["permission"] for r in ("implementer", "reviewer"))


def test_a_config_that_left_the_settings_is_cleaned_too(world):
    w = world(rules=RULES + OC)
    oc = w.root / "opencode.jsonc"
    oc.write_text(KILO, encoding="utf-8", newline="\n")
    placed(w)
    del w.P.profile.raw["clients"]
    st = again(w)
    assert st["on"] is True and st["why"] == "" and "foundry-past" in oc.read_text(encoding="utf-8")
    del w.c._session_search                        # after a restart
    placed(w, False)
    assert oc.read_text(encoding="utf-8") == KILO == w.kilo() and not SC.status(w.c, w.P)["files"]


@pytest.mark.parametrize("perm", ['{"*": "allow", /* all */ }', '{"*": "allow" /* , */ }', '{ /* none */ }', '{}', '{"*": "allow" , }'])
@pytest.mark.parametrize("rest", ['', ', "mcp": {}, "permission": {}', ', "permission": {"*": "ask", /* x */ }', ', "mcp": { /* a, b */ }'])
def test_odd_forms_read_back_as_before_plus_our_entries(world, perm, rest):
    text = '{"agent": {"code": {"permission": %s}}%s}\n' % (perm, rest)
    w = world(kilo=text)
    was = jsonc.parse(text)
    turn(w, True)
    now = jsonc.parse(w.kilo())
    assert now["agent"]["code"]["permission"] == {**was["agent"]["code"]["permission"], SC.DENY: "deny"}
    assert set(now["mcp"]) == {"foundry-past"}
    turn(w, False)
    assert json.dumps(jsonc.parse(w.kilo())) == json.dumps(was)       # an empty object stays too
    if "/" not in text:
        assert w.kilo() == text


def test_a_text_that_would_not_read_back_is_not_written(world, monkeypatch):
    w = world()
    real = SC._put
    for broken in (lambda t, p, v: real(t, p, v).replace('"*": "ask"', '"*": "allow"'), lambda t, p, v: real(t, p, v) + ","):
        monkeypatch.setattr(SC, "added", lambda text, server, name, b=broken: b(text, ("permission",), {SC.DENY: "deny"}))
        turn(w, True)
        st = SC.status(w.c, w.P)
        assert w.kilo() == KILO and st["on"] is False and "more than its own entries" in st["why"] and "kilo.jsonc" in st["why"]
        assert not [x for x in os.listdir(w.root) if ".bak-" in x or x.endswith(".tmp")]


def test_a_change_by_somebody_else_in_that_moment_is_kept(world, monkeypatch):
    w = world()
    real, other = SC.shutil.copymode, KILO.replace("foundry/x", "foundry/y")

    def meanwhile(*a, **k):
        (w.root / "kilo.jsonc").write_text(other, encoding="utf-8", newline="\n")
        return real(*a, **k)
    (w.root / "kilo.jsonc.tmp").write_text("another writer's")
    with monkeypatch.context() as m:
        m.setattr(SC.shutil, "copymode", meanwhile)
        turn(w, True)
    st = SC.status(w.c, w.P)
    assert w.kilo() == other and "something else changed it" in st["why"] and not [x for x in os.listdir(w.root) if ".bak-" in x]
    assert placed(w)["on"] is True and jsonc.parse(w.kilo())["model"] == "foundry/y"
    assert sorted(x for x in os.listdir(w.root) if x.endswith(".tmp")) == ["kilo.jsonc.tmp"]
    assert (w.root / "kilo.jsonc.tmp").read_text() == "another writer's"


@pytest.mark.skipif(os.name == "nt", reason="rights and links as Linux has them")
def test_rights_stay_and_a_link_stays_a_link(world):
    w = world()
    kept = w.root.parent / "kept.jsonc"
    os.replace(w.root / "kilo.jsonc", kept)
    os.symlink(kept, w.root / "kilo.jsonc")
    os.chmod(kept, 0o600)
    turn(w, True)
    assert os.path.islink(w.root / "kilo.jsonc") and "foundry-past" in kept.read_text()
    assert os.stat(kept).st_mode & 0o777 == 0o600


def test_the_builder_keeps_its_deny_when_the_roles_are_deployed(world):
    w = world(rules=RULES + '\n[builder]\nenabled = true\ntasks = ["T1"]\n')
    rules = w.P.profile.raw["role_rules"]
    from foundry_coordinator import builder
    name = builder.settings(w.P.profile)["agent"]
    KC.regenerate(w.P.profile, rules, apply=True)
    assert name in jsonc.parse(w.kilo())["agent"]
    placed(w)
    changed = json.loads(json.dumps(rules))
    changed["implementer"]["deny_tools"] = ["websearch"]
    assert KC.regenerate(w.P.profile, changed, apply=True)["applied"]
    text = w.kilo()
    assert jsonc.parse(text)["agent"][name]["permission"][SC.DENY] == "deny"
    assert again(w)["on"] is True and w.kilo() == text and not SC.status(w.c, w.P)["owed"]


def test_a_lane_on_another_computer_gets_none_of_it(world, tmp_path):
    w = world()
    lane = {"worktree": str(tmp_path / "wt"), "needs": ["none"], "name": "x", "data": {"host": "slot-1"}}
    was = open(KC.track_kilo_config(lane, profile=w.P.profile), encoding="utf-8").read()
    placed(w)
    assert open(KC.track_kilo_config(lane, profile=w.P.profile), encoding="utf-8").read() == was


def test_the_installed_client_starts_its_own_program(monkeypatch, tmp_path):
    name = "foundry-client.exe" if os.name == "nt" else "foundry-client"
    (tmp_path / name).write_text("x")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "FoundryClient.exe"))
    b = SC.block(str(tmp_path / "state" / "coordinator.sqlite"), "game", "C:/game")
    assert b["command"] == [str(tmp_path / name), "coordinator", "--state", str(tmp_path / "state"), "find", "game",
                            "--serve", "--workspace", "C:/game"] and b["enabled"] is True
    got = []
    monkeypatch.setattr(SS, "serve_process", lambda *x: got.append(x) or 0)
    assert cli.main(b["command"][2:]) == 0 and got == [(os.path.join(str(tmp_path / "state"), "coordinator.sqlite"), "game",
                                                       "C:/game")]


# ---- the search -----------------------------------------------------------------------------------

def server(w, *asks, command=None, project="game"):
    """Starts what the config names, asks, closes its input; (answers, seconds until it ended)."""
    b = SC.block(w.c.store.path, project, w.P.profile.workspace)
    p = subprocess.Popen(command or b["command"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env={**os.environ, **b.get("environment", {})}, cwd=str(w.root), encoding="utf-8")
    out, err = p.communicate("".join(json.dumps({"jsonrpc": "2.0", **x}) + "\n" for x in asks), timeout=120)
    assert p.returncode == 0, err
    return [json.loads(x) for x in out.splitlines()]


def ask(query, files=(), i=1):
    return {"id": i, "method": "tools/call", "params": {"name": "find", "arguments": {"query": query, "files": list(files)}}}


def said(answer):
    return answer["result"]["content"][0]["text"]


def test_the_process_answers_and_ends_when_its_input_closes(world):
    w = world()
    ready(w)
    got = server(w, {"id": 1, "method": "initialize", "params": {}}, {"method": "notifications/initialized"},
                 {"id": 2, "method": "tools/list"}, ask("birds river shadow", i=3), ask("quantum zebra", i=4),
                 {"id": 5, "method": "nothing"}, {"id": 6, "method": "tools/call", "params": {"name": "write"}})
    assert [x["id"] for x in got] == [1, 2, 3, 4, 5, 6]
    assert [t["name"] for t in got[1]["result"]["tools"]] == ["find"] and len(json.dumps(got[1]["result"])) < 900
    assert "lose their shadow" in said(got[2]) and "[docs/memory/KNOWN_ISSUES.md > Known issues | " in said(got[2])
    assert said(got[3]).startswith("Nothing found") and got[4]["error"]["code"] == -32601 and "error" in got[5]


def test_the_process_ends_with_the_one_that_started_it(world, tmp_path):
    """Kilo is gone, and something else still holds the other end of the pipe."""
    w = world()
    b = SC.block(w.c.store.path, "game", w.P.profile.workspace)
    r, wr = os.pipe()
    code = ("import subprocess, sys\np = subprocess.Popen(%r, stdin=int(sys.argv[1]) if sys.platform != 'win32' else "
            "sys.stdin, stdout=subprocess.DEVNULL)\nprint(p.pid, flush=True)\nimport time; time.sleep(3)" % (b["command"],))
    boss = subprocess.Popen([sys.executable, "-c", code, str(r)], stdin=r, stdout=subprocess.PIPE, text=True,
                            env={**os.environ, **b["environment"]}, **({} if os.name == "nt" else {"pass_fds": (r,)}))
    pid = int(boss.stdout.readline())
    boss.wait(60)
    import psutil
    end = time.time() + 30

    def there():
        try:
            return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False
    while time.time() < end and there():
        time.sleep(0.2)
    os.close(r)
    os.close(wr)
    assert not there()


def test_a_session_cannot_ask_another_project(world):
    w = world()
    ready(w)
    cols = [r["name"] for r in w.c.store.q("PRAGMA table_info(memory_entries)")]
    row = {**w.c.store.q("SELECT * FROM memory_entries LIMIT 1")[0], "project_id": "other", "entry_id": "o1",
           "text": "- The rocket belongs to the other game."}
    w.c.store.x(f"INSERT INTO memory_entries ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [row[c] for c in cols])
    w.c.store.x("INSERT INTO memory_fts (project_id, entry_id, file, heading, text, tags) VALUES ('other','o1','x','x',?,'')", (row["text"],))
    a, b = server(w, ask("rocket"), {**ask("rocket", i=2), "params": {"name": "find", "arguments": {"query": "rocket", "project": "other"}}})
    assert said(a).startswith("Nothing found") and said(b).startswith("Nothing found")
    assert "rocket belongs" in said(server(w, ask("rocket"), project="other")[0])


def test_it_writes_nothing_and_holds_no_lock(world):
    w = world()
    ready(w)
    with w.c.store.tx():                           # the coordinator is in the middle of writing
        w.c.store.set_meta("x", "1")
        assert "lose their shadow" in said(server(w, ask("birds river shadow"))[0])
    q = SS.reader(w.c.store.path)
    with pytest.raises(Exception, match="readonly|read-only|read only"):
        q("INSERT INTO meta (key, value) VALUES ('a','b')")
    q.close()
    status = git(w.root, "status", "--porcelain")
    server(w, ask("lamp", ["src/index.lua"]))
    assert git(w.root, "status", "--porcelain") == status


def test_a_database_that_is_gone_is_said_and_the_process_goes_on(world, tmp_path):
    w = world()
    cmd = SC.block(w.c.store.path, "game", str(w.root))["command"]
    cmd[cmd.index("--db") + 1] = str(tmp_path / "none.sqlite")
    a, b = server(w, ask("birds"), {"id": 2, "method": "ping"}, command=cmd)
    assert a["result"]["isError"] is True and "Work on without it" in said(a) and b["result"] == {}


def hit(w, query, files=()):
    q = SS.reader(w.c.store.path)
    try:
        return SS.find(q, "game", query, files, str(w.root))
    finally:
        q.close()


def test_each_hit_says_whether_its_files_changed(world):
    w = world()
    for f in ("a", "b", "c"):
        (w.root / "src").mkdir(exist_ok=True)
        (w.root / "src" / f"{f}.lua").write_text("return 1\n", newline="\n")
    _mem(w.root, "CONVENTIONS.md", "# C\n\n## Zoo\n\n- The zebra lives in src/a.lua and nowhere else.\n"
                                   "- The giraffe of src/b.lua is tall.\n- The monkey in src/c.lua climbs up.\n")
    git(w.root, "add", "-A")
    git(w.root, "commit", "-qm", "zoo")
    ready(w)
    w.c.memory.dates.tick("game", None)
    (w.root / "src" / "b.lua").write_text("return 2\n", newline="\n")
    os.remove(w.root / "src" / "c.lua")
    from foundry_coordinator.memory import dates as DD
    w.c.store.x(DD.SCHEMA)
    at = int(git(w.root, "log", "-1", "--format=%ct"))
    for e in w.c.memory.entries(w.P, "CONVENTIONS.md"):
        w.c.store.x("INSERT OR REPLACE INTO memory_dates VALUES ('game',?,?)", (e["entry_id"], at))
    assert "its files: unchanged since]" in hit(w, "zebra")
    assert "its files: changed since: src/b.lua]" in hit(w, "giraffe")
    assert "its files: not there now: src/c.lua]" in hit(w, "monkey climbs")
    w.c.store.x("DELETE FROM memory_dates")
    assert "date not known | its files: not checked (its date is not known)]" in hit(w, "zebra")
    # a path of this computer is the same file
    assert "src/b.lua is tall" in hit(w, "", [str(w.root / "src" / "b.lua")])


def test_only_a_path_that_was_surely_here_is_called_gone(world):
    w = world('memory_choice = "words_files"')
    (w.root / "src" / "client").mkdir(parents=True)
    (w.root / "other").mkdir()
    for f in ("src/client/Hud.lua", "src/client/Old.lua", "src/Two.lua", "other/Two.lua"):
        (w.root / f).write_text("return 1\n", newline="\n")
    full = str(w.root).replace("\\", "/")
    _mem(w.root, "CONVENTIONS.md", "# C\n\n## Zoo\n\n- The zebra is drawn in client/Hud.lua alone.\n"
         f"- The giraffe is drawn in {full}/src/client/Hud.lua alone.\n"
         "- The okapi is told of at https://example.com/docs/zoo.html and in C:/elsewhere/zoo/Okapi.lua alone.\n"
         "- The monkey climbs in client/Old.lua until evening.\n- The badger digs in never/was/Here.lua under x/Two.lua now.\n")
    git(w.root, "add", "-A")
    git(w.root, "commit", "-qm", "zoo")
    ready(w)
    assert "its files: unchanged since]" in hit(w, "zebra") and "its files: unchanged since]" in hit(w, "giraffe")
    assert "its files" not in hit(w, "okapi") and "its files" not in hit(w, "badger")
    os.remove(w.root / "src" / "client" / "Old.lua")
    (w.root / "src" / "client" / "Hud.lua").write_text("return 2\n", newline="\n")
    assert "its files: not there now: src/client/Old.lua]" in hit(w, "monkey")
    assert "its files: changed since: src/client/Hud.lua]" in hit(w, "zebra")


def test_odd_and_long_questions_are_cut_first_and_end_in_time(world, monkeypatch):
    w = world()
    ready(w)
    t = time.time()
    assert "lose their shadow" in hit(w, "birds\x00 river \ud800shadow", ["src/\x00a.lua", "src/\ud800b.lua"])
    hit(w, "birds", ["a/" * 50000 + "x.lua"] * 500)
    hit(w, "lamp " * 200000)
    assert time.time() - t < 20
    monkeypatch.setattr(SS, "DB_S", -1.0)
    out = SS.handle(lambda q, f: (lambda r: SS.find(r, "game", q, f, str(w.root)))(SS.reader(w.c.store.path)),
                    {"id": 1, "method": "tools/call", "params": {"name": "find", "arguments": {"query": "birds river"}}})
    assert out["result"]["isError"] and "Work on without it" in said(out)


def test_an_answer_is_short_and_without_secrets(world):
    w = world()
    _mem(w.root, "CONVENTIONS.md", "# C\n\n" + "".join(f"## Zoo {i}\n\n- The zebra " + " ".join(f"{x}{n}" for n in range(300)) + ".\n" for i, x in enumerate(
        ("red", "blue", "green", "white"))) + "\n## Key\n\n- The okapi has token = abcdefghijklmnopqrstuvwxyz012345\n")
    w.c.memory.reindex(w.P)
    got = hit(w, "zebra")
    assert 300 < len(got) <= SS.ALL and got.count("[docs/memory/") <= SS.HITS and "zebra" in got
    assert hit(w, "okapi").startswith("Nothing found")
    assert hit(w, "the and for").startswith("Nothing to search for")


def card(w, task, title, goal, files, done=100.0, hidden=0):
    sha = git(w.root, "rev-parse", "HEAD")
    WC.migrate(w.c.store)
    WC.keep(w.c.store, "game", task, 1.0, {
        "task": task, "title": title, "goal": goal, "kind": "code", "anchor": sha, "done": done, "code": {f: 10 for f in files},
        "own": [{"sha": sha, "at": 1, "files": list(files)}], "corrections": [{"text": "The price was off by one."}],
        "names": [[files[0], "prices are whole"]], "tests": [], "folders": []})
    w.c.store.x("UPDATE work_cards SET hidden=? WHERE task_id=?", (hidden, task))


def test_worked_examples_are_found_beside_notes(world):
    w = world()
    ready(w)
    card(w, "S-9", "The market stall", "A player haggles about a melon.", ["src/index.lua"])
    got = hit(w, "haggle melon")
    assert got.startswith("[sprint S-9, commit ") and "| its files: " in got and "A review said: The price was off by one." in got
    card(w, "S-8", "Lamps of the shop", "The shop opens with lamps.", ["src/shop/lamp.lua"])
    both = hit(w, "lamp shop opens")
    assert "[sprint S-8" in both and "drawn twice when the shop opens" in both        # a good one of each kind
    w.c.store.x("UPDATE work_cards SET hidden=1")
    assert "sprint S-" not in hit(w, "haggle melon") + hit(w, "lamp shop opens")


def test_cards_are_made_for_the_search_alone(world, monkeypatch):
    w = world()
    made = []
    monkeypatch.setattr(WC, "_live", lambda c, P, st: made.append(P.id))
    WC.tick(w.c, w.P)
    assert not made
    turn(w, True)
    WC.tick(w.c, w.P)
    w.c._work_cards["live"]["game"].join(10)
    assert made == ["game"]


def test_the_command_answers_as_the_tool_does(world, capsys):
    w = world()
    ready(w)
    base = ["--state", str(w.state)]
    assert cli.main([*base, "find", "game", "birds", "river", "--files", "src/index.lua,src/no.lua"]) == 0
    assert "lose their shadow" in capsys.readouterr().out
    assert cli.main([*base, "find", "nobody", "birds"]) == 2 and "unknown project" in capsys.readouterr().out


# ---- notes to look at -----------------------------------------------------------------------------

def sick(w):
    (w.root / "src").mkdir(exist_ok=True)
    for f in ("old.lua", "kept.lua"):
        (w.root / "src" / f).write_text("return 1\n", newline="\n")
    same = "The river gate opens after {} seconds when the last of the ten animals has crossed the old wooden bridge"
    _mem(w.root, "CONVENTIONS.md", "# C\n\n## Gate\n\n" + f"- {same.format(5)} slowly.\n- {same.format(5)}.\n- {same.format(7)}.\n"
         "- The whole of src/old.lua is a list of names.\n- src/kept.lua and src/old.lua are read at the start.\n"
         "- Nobody wrote src/never.lua so far.\n")
    git(w.root, "add", "-A")
    git(w.root, "commit", "-qm", "a")
    git(w.root, "rm", "-q", "src/old.lua")
    git(w.root, "commit", "-qm", "b")


def test_the_check_lists_doubles_and_notes_about_files_that_are_gone(world, capsys):
    w = world()
    sick(w)
    w.c.memory.reindex(w.P)
    before = (w.root / "docs/memory/CONVENTIONS.md").read_text(encoding="utf-8")
    got = care.check(w.c.store.q, "game", lambda *a: git(w.root, *a))
    assert got["doubles_total"] == 1 and "5 seconds" in got["doubles"][0]["drop"]["text"] and "5 seconds" in got["doubles"][0]["keep"]["text"]
    assert [x["files"] for x in got["gone"]] == [["src/old.lua"]] and "list of names" in got["gone"][0]["note"]["text"]
    assert (w.root / "docs/memory/CONVENTIONS.md").read_text(encoding="utf-8") == before


def test_the_button_checks_in_a_thread_and_the_list_reaches_the_router(world):
    w = world()
    sick(w)
    ff = MemFoundry()
    ch = ControlChannel(w.c, foundry=ff, source_id="coordinator:test")
    w.c.memory.reindex(w.P)
    beat = ch._beat()
    assert "memory_check" in beat["features"] and "memory_check" in beat["source"]["capabilities"]["actions"]
    ch.poll()
    ff.actions = [{"action_id": "a1", "kind": "memory_check", "project_id": "game", "task_id": "", "actor": "v", "payload": {}},
                  {"action_id": "a2", "kind": "memory_check", "project_id": "nope", "task_id": "", "actor": "v", "payload": {}}]
    ch.poll()
    rep = {r[0]: r for r in ff.reports}
    assert rep["a1"][1] == "applied" and rep["a2"][1] == "rejected"
    w.c._memory_care["game"].join(60)
    ff.actions, n = [], len(ff.batches)
    ch.poll()
    assert len(ff.batches) == n + 1
    sent = ff.batches[-1]["observations"][0]["care"]
    assert sent["doubles_total"] == 1 and sent["gone_total"] == 1
    ch.poll()
    assert len(ff.batches) == n + 1               # unchanged: not sent again
