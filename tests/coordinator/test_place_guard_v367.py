"""v0.181.367: no push, gate, playtest or scripted call into a place that is not the game's TEST
place, and never into LIVE (place_rule.py). Through the runner's own commands, with an in-process
fake Studio (push) and the fake MCP servers (regression, calls, bots, doctor); never Studio."""

from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
from types import SimpleNamespace

import pytest

from foundry_automation import roblox_settings as RS
from foundry_coordinator import autoheal as AH
from foundry_coordinator import mcp_stdio as M
from foundry_coordinator import states as S
from foundry_coordinator.projects.roblox import place_rule as PR
from foundry_coordinator.projects.roblox import studio_gate as G
from tests.coordinator import test_lead_coverage_v336 as LC
from tests.coordinator import test_studio_gate as SGT
from tests.coordinator import test_studio_gate_calls as CALLS
from tests.coordinator import test_studio_sync_v299 as SYNC
from tests.coordinator.test_studio_gate import fakes, repo  # noqa: F401  (fixtures)
from tests.coordinator.test_studio_sync_v299 import game  # noqa: F401  (fixture)

TEST_U, TEST_P, LIVE_U, LIVE_P, SLOT_U, SLOT_P = 201, 101, 901, 801, 301, 302
IDS = {"test_universe": TEST_U, "test_place": TEST_P, "live_universe": LIVE_U,
       "live_place": LIVE_P}
KEYS = ("MODULE", "ENV_PREFIX", "DEVICES", "SIZE_NAMES", "DESKTOP_DEVICE", "RUN_LAST",
        "EVIDENCE_FOLDER", "LOCK_ENV", "LOCK_DEFAULT", "PROJECT_ID", "PLACE_WORD",
        "PLACE_TEST_ONLY", "PLACE_IDS")


@pytest.fixture(autouse=True)
def kit(tmp_path, monkeypatch):
    """The kit's own profile (what `-m foundry_coordinator.projects.roblox.studio_gate` runs
    with), locks in a temp folder, and none of this machine's slot values."""
    importlib.import_module("foundry_coordinator.projects.animaluprising.studio_gate")
    saved = {k: getattr(G, k) for k in KEYS}
    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setenv("GAME_LOCK_DIR", str(locks))
    monkeypatch.setenv("AU_LOCK_DIR", str(locks))
    monkeypatch.setenv("FOUNDRY_GATE_BRIDGE_PORT", "0")
    for k in (PR.ENV, "STUDIO_OPEN", "ROJO_NEVER_PLACE_IDS", "FOUNDRY_STUDIO_ID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(G, "PLACE_RETRY_S", 0.0)
    monkeypatch.setattr(G, "PLACE_WAIT_S", 0.0)
    G.apply_profile(module=G.GENERIC_MODULE, env_prefix="GAME", devices=[], run_last=[],
                    evidence_folder="docs/evidence/{task}", lock_env=("GAME_LOCK_DIR",),
                    lock_default="", project_id="", place_word="the game's",
                    place_test_only=True)
    G.PLACE_IDS = ""
    yield
    for k, v in saved.items():
        setattr(G, k, v)
    G._build_snippets()


def toml(root, ids=None, commit=True, raw=None):
    text = raw if raw is not None else "[ids]\n" + "".join(
        f"{k} = {v}\n" for k, v in (IDS if ids is None else ids).items())
    (root / "game.toml").write_text(text, encoding="utf-8", newline="\n")
    if commit:
        SGT.commit(root, "ids")


GUARD = re.compile(r'if game\.PlaceId~=(\d+) then error\(string\.format\("([^"]*)",game\.PlaceId\),0\)'
                   r' end ')


class Studio(SYNC.FakeStudio):
    """The push tests' fake Studio, with a place open."""

    def __init__(self, place=TEST_P, universe=TEST_U):
        super().__init__()
        self.place, self.universe, self.reads, self.playing = place, universe, 0, False
        self.switch_to, self.studio_name = None, "Game"

    def execute_luau(self, code, datamodel="Edit", timeout=120.0):
        if code == PR.PLACE_READ:
            self.reads += 1
            if self.playing and datamodel == "Edit":
                return {"text": "not available in play mode", "is_error": True}
            if self.place is None:
                return {"text": "timed out", "is_error": True}
            text = f"FOUNDRY PLACE {self.place} {self.universe}"
            if self.switch_to:
                self.place, self.universe = self.switch_to
            return {"text": text, "is_error": False}
        code = re.sub(r"^if game\.(?:GameId|PlaceId)==.*? end ", "", code)      # AU's form
        m = GUARD.match(code)              # the line in front of every write (place_rule.guard)
        if m:
            code = code[m.end():]
            if int(m.group(1)) != self.place:
                return {"text": m.group(2).replace("%.0f", str(self.place)), "is_error": True}
        return super().execute_luau(code, datamodel, timeout)


def push(root, studio, *args, flags=()):
    out = []
    rc = G.main(["--repo", str(root), "--sync", "mcp_push", *flags, "push", *args],
                out=out.append, official=studio, community=object())
    return rc, "\n".join(out)


# ---- the push ----------------------------------------------------------------------------

def test_a_push_into_the_test_place_works(game):
    toml(game)
    st = Studio()
    rc, out = push(game, st)
    assert rc == 0 and "PUSH DONE" in out and "push" in st.kinds()


@pytest.mark.parametrize("place,universe,words", [
    (LIVE_P, LIVE_U, "is LIVE"),
    (LIVE_P, 0, "is LIVE"),                       # its universe not known yet
    (555, LIVE_U, "is LIVE"),                     # another place of the LIVE universe
    (555, 556, f"is 555 (universe 556), not the game's TEST place {TEST_P} (universe {TEST_U})"),
    (555, TEST_U, "is 555"),                      # another place of the TEST universe
    (0, 0, "local file (place id 0)"),
])
def test_a_push_into_any_other_place_writes_nothing(game, place, universe, words):
    toml(game)
    st = Studio(place, universe)
    rc, out = push(game, st)
    assert rc == 2 and "PUSH NOT DONE: wrong place in Studio: " in out and words in out
    assert "Nothing was written or played" in out
    assert st.calls == [] and st.dm == {}         # not even a scan


@pytest.mark.parametrize("args", [(), ("--adopt-clean",)])
def test_live_is_refused_whatever_the_flags_say(game, monkeypatch, args):
    """No override: LIVE named as the TEST place, by a flag, a slot value or game.toml."""
    toml(game)
    monkeypatch.setenv(PR.ENV, f"test_place={LIVE_P},test_universe={LIVE_U}")
    monkeypatch.setenv("STUDIO_OPEN", f"roblox-studio:1+placeId:{LIVE_P}+universeId:{LIVE_U}")
    st = Studio(LIVE_P, LIVE_U)
    rc, out = push(game, st, *args, flags=("--place-ids", f"test_place={LIVE_P}"))
    assert rc == 2 and "is LIVE" in out and st.calls == []


def test_a_never_publish_place_of_the_settings_is_refused_too(game):
    toml(game)
    st = Studio(TEST_P, TEST_U)
    rc, out = push(game, st, flags=("--place-ids", f"test_place={TEST_P},never={TEST_P}"))
    assert rc == 2 and "never-publish" in out and st.calls == []


def test_a_game_with_no_test_id_is_refused_and_told_the_ids_to_enter(game):
    toml(game, dict.fromkeys(IDS, 0))
    st = Studio(777, 778)
    rc, out = push(game, st)
    assert rc == 2 and "no TEST place id" in out and "777 (universe 778)" in out
    assert "roblox.test_place_id" in out and "game.toml [ids]" in out and st.calls == []
    st = Studio(0, 0)
    rc, out = push(game, st)
    assert rc == 2 and "publish it to a TEST experience first" in out and st.calls == []


def test_only_a_test_universe_id_accepts_its_places(game):
    toml(game, {"test_universe": TEST_U, "test_place": 0})
    assert push(game, Studio(555, TEST_U))[0] == 0
    for place, uni in ((555, 556), (555, 0)):
        st = Studio(place, uni)
        assert push(game, st)[0] == 2 and st.calls == []


def test_the_settings_test_id_wins_and_every_live_id_counts(game):
    toml(game)
    flags = ("--place-ids", "test_place=111,live_universe=999,never=888")
    assert push(game, Studio(111, 5), flags=flags)[0] == 0
    for place, uni in ((TEST_P, TEST_U), (111, 999), (888, 5), (LIVE_P, 5), (111, LIVE_U)):
        st = Studio(place, uni)
        assert push(game, st, flags=flags)[0] == 2 and st.calls == [], (place, uni)


def test_a_dry_run_only_warns(game):
    toml(game)
    st = Studio(555, 556)
    rc, out = push(game, st, "--dry-run")
    lines = out.splitlines()
    assert rc == 0 and lines[0].startswith("NOTE a real push would stop here: wrong place")
    # the slot's push check reads the last two lines
    assert lines[-1] == "PUSH DRY RUN" and "push" not in st.kinds()


def test_a_game_toml_that_cannot_be_read_stops_the_push(game):
    toml(game, raw="[ids\ntest_place = 1\n")
    st = Studio()
    rc, out = push(game, st)
    assert rc == 2 and "game.toml cannot be read" in out and st.calls == []
    toml(game, raw='[ids]\ntest_place = "abc"\n')
    rc, out = push(game, st)
    assert rc == 2 and "is not a place or universe id" in out and st.calls == []


def test_a_game_toml_deleted_in_the_working_tree_still_counts(game):
    toml(game)
    (game / "game.toml").unlink()
    st = Studio(LIVE_P, LIVE_U)
    rc, out = push(game, st)
    assert rc == 2 and "is LIVE" in out and st.calls == []


def test_a_malformed_flag_or_slot_value_stops_instead_of_being_skipped(game, monkeypatch):
    toml(game)
    st = Studio()
    for bad in ("live_universe=9x", "live=9", "never=1+", "nonsense", "test_place=1,test_place=2"):
        rc, out = push(game, st, flags=("--place-ids", bad))
        assert rc == 2 and "--place-ids: cannot read" in out, bad
    monkeypatch.setenv(PR.ENV, "never=abc")
    rc, out = push(game, st)
    assert rc == 2 and PR.ENV in out and st.calls == []


def test_a_studio_that_does_not_say_its_place_is_not_written_to(game):
    toml(game)
    st = Studio(None)
    rc, out = push(game, st)
    assert rc == 2 and "Studio place check: the Studio MCP timed out" in out
    assert st.reads == 4 and st.calls == []
    # a tooling stop the coordinator retries, not one for the owner
    assert AH.infra_signature(out) == "studio"


def test_a_studio_in_a_playtest_answers_from_the_server_datamodel(game):
    toml(game)
    st = Studio()
    st.playing = True
    assert push(game, st)[0] == 0 and st.reads == 2


def test_a_repo_with_no_game_toml_and_no_ids_is_refused(game, monkeypatch):
    st = Studio(LIVE_P, LIVE_U)
    rc, out = push(game, st)
    assert rc == 2 and "has no TEST place id" in out and st.calls == []
    # a slot's never-sync list counts also when the slot has no place of its own
    monkeypatch.setenv("ROJO_NEVER_PLACE_IDS", str(LIVE_P))
    assert "is LIVE" in push(game, Studio(LIVE_P, 1))[1]


def test_a_place_with_no_universe_yet_is_no_answer_while_a_live_universe_is_set(game):
    toml(game, {**IDS, "live_place": 0})
    st = Studio(TEST_P, 0)
    rc, out = push(game, st)
    assert rc == 2 and "no universe id yet" in out and "Studio place check:" in out
    assert st.reads == 4 and st.calls == []
    toml(game, {**IDS, "live_universe": 0})             # none set: nothing to mistake it for
    assert push(game, Studio(TEST_P, 0))[0] == 0


def test_a_place_opened_after_the_check_is_never_written_to(game):
    toml(game)
    st = Studio()
    st.switch_to = (LIVE_P, LIVE_U)                     # right after the place was read
    rc, out = push(game, st)
    assert rc == 2 and "another place was opened during the run" in out
    assert AH.infra_signature(out) == "wrong_place" and st.calls == [] and st.dm == {}


def test_the_guard_line_for_each_profile():
    r = {"strict": True, "test_place": 1, "test_universe": 0, "slot": "", "never": {9},
         "live_universes": {8}}
    assert PR.guard(r, 7).startswith("if game.PlaceId~=7 then error(") and \
        PR.guard(r, 7).endswith(" end ") and "\n" not in PR.guard(r, 7)
    assert PR.guard({**r, "strict": False}, 7).startswith(
        "if game.GameId==8 or game.PlaceId==9 then error(")


# ---- a command line without the ids -------------------------------------------------------

def profile(root, **rb):
    return SimpleNamespace(raw={"roblox": rb}, workspace=str(root), id="g")


def test_the_projects_ids_are_kept_beside_the_checkout(game, tmp_path):
    """A session that leaves out --place-ids, or a commit that empties game.toml, changes
    nothing: LIVE stays refused, in every worktree of the checkout."""
    prof = profile(game, test_place_id=TEST_P, live_universe_id=LIVE_U,
                   never_publish_place_ids=[LIVE_P])
    PR.keep(prof)
    kept = game / ".git" / "foundry" / "place-ids"
    assert kept.read_text(encoding="utf-8").strip() == \
        f"test_place={TEST_P},live_universe={LIVE_U},never={LIVE_P}"
    toml(game, {**dict.fromkeys(IDS, 0), "test_place": LIVE_P})
    assert "is LIVE" in push(game, Studio(LIVE_P, 1))[1]
    assert push(game, Studio(TEST_P, TEST_U))[0] == 0
    SYNC.git(game, "worktree", "add", "-q", "--detach", str(tmp_path / "wt"))
    assert PR.kept_path(str(tmp_path / "wt")) and \
        "is LIVE" in push(tmp_path / "wt", Studio(LIVE_P, 1))[1]
    # AU is held to its LIVE ids there too
    G.apply_profile(place_test_only=False)
    assert "is LIVE" in push(game, Studio(LIVE_P, 1))[1]
    G.apply_profile(place_test_only=True)
    kept.write_text("rubbish", encoding="utf-8")
    assert push(game, Studio())[0] == 2                 # unreadable ids stop, never skip
    PR.keep(profile(game))                              # no ids in the settings: no file
    assert not kept.exists()
    PR.keep(profile(tmp_path / "nowhere", test_place_id=1))      # no checkout: nothing


def test_the_fast_lane_session_gets_the_ids_in_its_command(game):
    from foundry_coordinator.adapters.base import TaskSpec
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter

    def prompt(**rb):
        fl = {"enabled": True, "tasks": ["T-1"], "gate_module": G.GENERIC_MODULE}
        prof = SimpleNamespace(
            id="g", workspace=str(game), raw={"fast_lane": fl, "roblox": rb},
            roles={"implementer": "P"}, fast_lane=fl, fast_lane_task=lambda t: True,
            persona=lambda role, tid="": "P", exempt=lambda tid: [], deps_accept_pending=[])
        a = RobloxGameAdapter.__new__(RobloxGameAdapter)
        a.p, a.cfg, a.state_dir = prof, {}, str(game)
        return a.fast_lane_prompt(TaskSpec(
            project_id="g", task_id="T-1", title="t", spec="s", scope=[], tags=[], deps=[],
            data={"tier": "B", "plan": "docs/progress/T-1_PLAN.md"}), {"run_id": "r",
                                                                      "attempt": 1})
    p = prompt(test_place_id=TEST_P, live_universe_id=LIVE_U)
    assert f"--place-ids test_place={TEST_P},live_universe={LIVE_U}" in p
    assert (game / ".git" / "foundry" / "place-ids").exists()
    assert "--place-ids" not in prompt()


# ---- AnimalUprising ------------------------------------------------------------------------

def test_au_reads_nothing_without_live_ids_and_refuses_only_live_with_them(game):
    G.apply_profile(place_test_only=G.AU_PROFILE["place_test_only"])
    toml(game)                                    # even a game.toml changes nothing for AU
    st = Studio(0, 0)
    assert push(game, st)[0] == 0 and st.reads == 0
    flags = ("--place-ids", f"test_place=5,live_universe={LIVE_U},never={LIVE_P}")
    assert push(game, Studio(0, 0), flags=flags)[0] == 0       # a restored place file
    assert push(game, Studio(555, 556), flags=flags)[0] == 0
    for place, uni in ((LIVE_P, 1), (555, LIVE_U)):
        st = Studio(place, uni)
        rc, out = push(game, st, flags=flags)
        assert rc == 2 and "is LIVE" in out and st.calls == []


def test_the_au_module_applies_the_au_profile_and_the_kits_does_not():
    code = ("import {m} as m; from foundry_coordinator.projects.roblox import studio_gate as G; "
            "print(G.PLACE_TEST_ONLY)")
    for mod, want in (("foundry_coordinator.projects.animaluprising.studio_gate", "False"),
                      ("foundry_coordinator.projects.roblox.studio_gate", "True")):
        r = subprocess.run([os.sys.executable, "-c", code.format(m=mod)], capture_output=True,
                           text=True, encoding="utf-8", cwd=os.getcwd())
        assert r.stdout.strip() == want, r.stderr


# ---- a slot --------------------------------------------------------------------------------

def test_a_slot_uses_its_own_place_not_the_workstations(game, monkeypatch):
    toml(game)
    link = f"roblox-studio:1+launchmode:edit+task:EditPlace+placeId:{SLOT_P}+universeId:{SLOT_U}"
    monkeypatch.setenv("STUDIO_OPEN", link)
    monkeypatch.setenv("ROJO_NEVER_PLACE_IDS", f"{LIVE_P} 802")
    assert push(game, Studio(SLOT_P, SLOT_U))[0] == 0
    st = Studio(TEST_P, TEST_U)
    rc, out = push(game, st)
    assert rc == 2 and f"this slot's own place {SLOT_P}" in out and "Access -> Machines" in out
    for place, uni in ((LIVE_P, 1), (802, 1), (SLOT_P, LIVE_U)):
        assert "is LIVE" in push(game, Studio(place, uni))[1]
    # the slot's own place is on its never-sync list: refused, and told that the ids clash
    monkeypatch.setenv("ROJO_NEVER_PLACE_IDS", f"{SLOT_P}")
    out = push(game, Studio(SLOT_P, SLOT_U))[1]
    assert "is LIVE" in out and "as LIVE too, so correct them" in out
    monkeypatch.setenv("ROJO_NEVER_PLACE_IDS", f"{LIVE_P} 802")
    # the coordinator's value wins over the container's
    monkeypatch.setenv(PR.ENV, "test_place=402,slot=slot-2")
    assert push(game, Studio(402, 9))[0] == 0
    assert "slot-2's own place 402" in push(game, Studio(SLOT_P, SLOT_U))[1]


def test_the_slot_value_is_made_from_the_slot_and_the_project(game):
    from foundry_coordinator import studio_calls as SC
    rb = {"test_place_id": TEST_P, "test_universe_id": TEST_U, "live_universe_id": LIVE_U,
          "never_publish_place_ids": [LIVE_P]}
    kitdoc = {"adapter": {"module": "foundry_coordinator.projects.roblox.adapter:X"}, "roblox": rb}
    slot = {"id": "slot-2", "place_id": SLOT_P, "universe_id": SLOT_U,
            "rojo_never_place_ids": [LIVE_P, 802]}
    P = SimpleNamespace(profile=SimpleNamespace(raw=kitdoc))
    assert SC.slot_place_env(P, slot) == {PR.ENV: (
        f"test_place={SLOT_P},test_universe={SLOT_U},live_universe={LIVE_U},"
        f"never={LIVE_P}+802,slot=slot-2")}
    # its own place on its never-sync list stays on it (the run is refused)
    assert f"+{SLOT_P}" in "+" + SC.slot_place_env(
        P, {**slot, "rojo_never_place_ids": [SLOT_P]})[PR.ENV].split("never=")[1]
    # a slot with no place of its own: the game's TEST place
    assert SC.slot_place_env(P, {"id": "s", "place_id": 0})[PR.ENV].startswith(
        f"test_place={TEST_P},")
    # AU, whose settings hold no id: nothing is handed over, whatever its slot has
    au = {"adapter": {"module": "foundry_coordinator.projects.animaluprising.adapter:X"},
          "animaluprising": {"studio_sync": "rojo"}}
    assert SC.slot_place_env(SimpleNamespace(profile=SimpleNamespace(raw=au)), slot) == {}


def test_slots_run_hands_the_value_into_the_slot(tmp_path, monkeypatch, capsys):
    from foundry_coordinator import slots
    ran = []

    class P:
        def __init__(self, argv, **k):
            ran.append(argv)

        def wait(self):
            return 0
    monkeypatch.setattr(slots, "_docker", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=b"SLOT-CHECKOUT abc OK\n"))
    monkeypatch.setattr(slots, "copy_back", lambda *a, **k: [])
    monkeypatch.setattr(slots.subprocess, "Popen", P)
    argv = ["run", "--container", "studio-slot", "--slot-repo", "/r", "--worktree",
            str(tmp_path), "--task", "T1", "--head", "a" * 40, "--", "pipeline", "--repo", "x"]
    monkeypatch.setattr(slots, "GateMark", lambda *a: SimpleNamespace(
        start=lambda: SimpleNamespace(stop=lambda: None)))
    slots.main(argv)
    assert "FOUNDRY_GATE_PLACE_IDS" not in " ".join(ran[-1])      # AU's command as it was
    monkeypatch.setenv(PR.ENV, "test_place=302,never=801+802,slot=slot-2")
    slots.main(argv)
    assert "FOUNDRY_GATE_PLACE_IDS=test_place=302,never=801+802,slot=slot-2" in " ".join(ran[-1])


# ---- the settings ---------------------------------------------------------------------------

def test_the_projects_ids_reach_the_runner_only_when_set():
    assert RS.runner_flags({"roblox": {"test_place_id": 0, "never_publish_place_ids": []}}) == []
    doc = {"roblox": {"test_place_id": TEST_P, "test_universe_id": TEST_U,
                      "live_universe_id": LIVE_U, "never_publish_place_ids": [LIVE_P, 0, "x"]}}
    assert RS.runner_flags(doc) == ["--place-ids", f"test_place={TEST_P},test_universe={TEST_U},"
                                                   f"live_universe={LIVE_U},never={LIVE_P}"]
    ids = RS.place_ids(doc)
    assert RS.parse_place_ids(RS.format_place_ids(ids)) == ids


# ---- a gate, scripted calls, bot matches, a playtest ------------------------------------------

def place_rule_for(place, universe, times=None):
    r = {"tool": "execute_luau", "match": "FOUNDRY PLACE",
         "text": f"FOUNDRY PLACE {place} {universe}"}
    return {**r, "times": times} if times else r


def instance(place, name="Game"):
    return {"tool": "get_connected_instances",
            "text": json.dumps({"instances": [{"id": "i1", "placeName": name,
                                               "placeId": place}]})}


def touched(calls):
    """Every call that is not a look at which Studio is open."""
    look = ("list_roblox_studios", "get_connected_instances")
    return [c for c in calls if c.get("name", c.get("tool")) not in look
            and "FOUNDRY PLACE" not in json.dumps(c)]


@pytest.mark.parametrize("place,universe,other,words", [
    (LIVE_P, LIVE_U, LIVE_P, "is LIVE"), (555, 556, 555, "is 555"), (0, 0, 0, "place id 0"),
    (TEST_P, TEST_U, 555, "two Studio MCP servers are on different places")])
def test_no_gate_runs_in_another_place(fakes, repo, place, universe, other, words):
    set_rules, calls = fakes
    toml(repo)
    off, com = SGT.regression_rules([place_rule_for(place, universe)], [instance(other)])
    set_rules(off, com)
    rc, out, v = SGT.run_regression(repo, "UI-9")
    assert rc == 2 and v["result"] == "ERROR"
    assert "wrong place in Studio: " in json.dumps(v) and words in json.dumps(v)
    assert touched(calls()) == []


def test_a_gate_in_the_test_place_runs(fakes, repo):
    set_rules, calls = fakes
    toml(repo)
    off, com = SGT.regression_rules([place_rule_for(TEST_P, TEST_U)], [instance(TEST_P)])
    set_rules(off, com)
    rc, out, v = SGT.run_regression(repo, "UI-9")
    assert rc == 0, out
    assert any((c.get("name") or c.get("tool")) == "solo_playtest" for c in calls())


def test_scripted_calls_leave_the_last_lines_file_alone(fakes, repo):
    set_rules, calls = fakes
    toml(repo)
    off, com = CALLS.rules(CALLS.UI, extra_off=[place_rule_for(LIVE_P, LIVE_U)],
                           extra_comm=[instance(LIVE_P)])
    set_rules(off, com)
    CALLS.host_half(repo, "UI-3a")
    lines = repo / "docs" / "progress" / "UI-3a_studio_lines.txt"
    lines.write_text("the last run\n", encoding="ascii")
    rc, out = CALLS.run_calls(repo, "UI-3a", "--suites", "S28")
    assert rc == 2 and "wrong place in Studio" in "\n".join(out)
    assert lines.read_text(encoding="ascii") == "the last run\n" and touched(calls()) == []


def test_bot_matches_do_not_start_in_another_place(fakes, repo):
    set_rules, calls = fakes
    toml(repo)
    set_rules([place_rule_for(555, 556)], [instance(555)])
    runs = repo / "runs.json"
    runs.write_text(json.dumps([{"label": "r1", "persona": "careful", "length": "Skirmish"}]), encoding="utf-8")
    out = []
    rc = G.main(["--repo", str(repo), "--timeout", "20", "bots", "--sprint", "BOT-1",
                 "--runs-file", str(runs)], out=out.append)
    assert rc == 2 and "wrong place in Studio" in "\n".join(out), out
    assert touched(calls()) == []


def test_a_playtest_checks_the_place_again(repo):
    """Another place opened between the gate's start and the playtest."""
    toml(repo)
    started = []

    class Com:
        def call_tool(self, name, args=None, timeout=0):
            started.append(name)
            return {"text": "ok", "is_error": False}
    st = Studio()
    g = G.Gate(str(repo), "T1", "sprint", official=st, community=Com())
    try:
        g.preflight()
        st.place, st.universe = LIVE_P, LIVE_U
        with pytest.raises(G.GateTooling, match="is LIVE"):
            g.start_playtest(wait=1)
        g.players = 2
        with pytest.raises(G.GateTooling, match="is LIVE"):
            g.start_playtest(wait=1)
    finally:
        g.close()
    assert started == []


def test_an_older_community_server_is_asked_for_its_place(fakes, repo):
    set_rules, calls = fakes
    toml(repo)
    none = {"tool": "get_connected_instances",
            "text": json.dumps({"instances": [{"id": "i1", "placeName": "Game"}]})}
    off, com = SGT.regression_rules([place_rule_for(TEST_P, TEST_U)],
                                    [none, place_rule_for(555, 1)])
    set_rules(off, com)
    rc, out, v = SGT.run_regression(repo, "UI-9")
    assert rc == 2 and "different places" in json.dumps(v)


def test_the_studio_import_still_only_reads(game, tmp_path, monkeypatch):
    """A Studio-first game's import runs before any id is known (D24)."""
    from tests.coordinator import test_studio_import_v328 as IMP
    toml(game, dict.fromkeys(IDS, 0))
    rc, out = IMP.run(game, IMP.place(), tmp_path)
    assert rc == 0 and out[-1].startswith("IMPORT DONE"), out


class Listing:
    """A community server's MCP client: which Studios are connected now."""

    def __init__(self, *places):
        self.places, self.started, self.tools = list(places), [], []

    def tool_names(self):
        return ["get_connected_instances", "solo_playtest"]

    def close(self):
        pass

    def call_tool(self, name, args=None, timeout=0):
        if name == "get_connected_instances":
            return {"is_error": False, "text": json.dumps({"instances": [
                {"id": f"i{p}", "placeName": "Game", "placeId": p} for p in self.places]})}
        self.started.append(name)
        return {"text": "ok", "is_error": False}


def test_a_playtest_asks_the_community_server_again(repo):
    """The TEST Studio stays open, but its community plugin dropped and another Studio's
    connected: the playtest would start there."""
    toml(repo)
    cl = Listing(TEST_P)
    g = G.Gate(str(repo), "T1", "sprint", official=Studio(), community=M.CommunityStudio(cl))
    try:
        g.preflight()
        cl.places = [LIVE_P]
        with pytest.raises(G.GateTooling, match="different places"):
            g.start_playtest(wait=1)
        cl.places = [TEST_P, LIVE_P]                 # two at once: which one is not a guess
        with pytest.raises((G.GateTooling, M.McpError), match="exactly one"):
            g.start_playtest(wait=1)
    finally:
        g.close()
    assert cl.started == []


def test_a_playtest_waits_for_a_studio_that_is_still_leaving_one(repo, monkeypatch):
    toml(repo)
    st = Studio()
    g = G.Gate(str(repo), "T1", "sprint", official=st, community=object())
    monkeypatch.setattr(G, "PLACE_WAIT_S", 30.0)
    monkeypatch.setattr(G.time, "sleep", lambda s: None)
    real, n = st.execute_luau, []

    def busy(code, datamodel="Edit", timeout=0):
        n.append(datamodel)
        return {"text": "busy", "is_error": True} if len(n) < 9 else real(code, datamodel)
    st.execute_luau = busy
    try:
        g.check_place(wait=G.PLACE_WAIT_S)
    finally:
        g.close()
    assert len(n) == 9


def test_a_run_whose_community_server_never_answered_writes_nothing(repo):
    """The preflight stops before the place is checked: the run's own clean-up must not write
    into a Studio nobody looked at."""
    toml(repo)
    st, cl = Studio(LIVE_P, LIVE_U), Listing(TEST_P)
    cl.places = []
    g = G.Gate(str(repo), "T1", "sprint", official=st, community=M.CommunityStudio(cl))
    try:
        with pytest.raises(M.McpError):
            g.preflight()
        with pytest.raises(G.GateTooling, match="not checked"):
            g.edit("return 1")
        toml(repo, raw="[ids\n")                     # ids that cannot be read: the same
        g2 = G.Gate(str(repo), "T1", "sprint", official=st, community=object())
        with pytest.raises(G.GateTooling, match="cannot be read"):
            g2.preflight()
        with pytest.raises(G.GateTooling, match="cannot be read"):
            g2.edit("return 1")
        g2.close()
    finally:
        g.close()
    assert st.calls == []


def test_a_playtest_waits_for_a_community_server_with_two_studios(repo, monkeypatch):
    toml(repo)
    cl = Listing(TEST_P)
    g = G.Gate(str(repo), "T1", "sprint", official=Studio(), community=M.CommunityStudio(cl))
    naps = []
    try:
        g.preflight()
        cl.places = [TEST_P, TEST_P]                 # the last playtest's Studio is still listed

        def nap(s):
            naps.append(s)
            cl.places = [TEST_P]
        monkeypatch.setattr(G.time, "sleep", nap)
        g.check_place(both=True, wait=30.0)
    finally:
        g.close()
    assert len(naps) == 1


# ---- a finished track that waits for the owner -------------------------------------------------

def test_a_track_that_waited_is_gated_and_merged_at_the_main_of_now(tmp_path):
    """Main moves while the track waits for the TEST place: the next gate and its verdict are
    for that HEAD, not for the one the track was merged at."""
    from foundry_coordinator.adapters.base import UNKNOWN, VerificationResult
    from tests.coordinator import test_tracks_merge as TM
    from tests.coordinator.helpers import git, run_until
    c, P, clock, root = TM.env(tmp_path)
    TM.finish_track(c, P, "blender", ["B1"])
    real, heads = P.adapter.verify, []

    def verify(spec, phase, head, base, ws=None):
        heads.append(head)
        if len(heads) < 4:
            return [VerificationResult("gate", UNKNOWN, True, "", f"{PR.START}: 5 is open", head)]
        return real(spec, phase, head, base)
    P.adapter.verify = verify

    def data():
        return c.store.track("game", "blender")["data"]
    assert run_until(c, lambda: data().get("gate_wait") == "wrong_place", limit=10)
    old = data()["merge_head"]
    with open(os.path.join(root, "notes.md"), "w", encoding="utf-8") as f:
        f.write("another commit\n")
    git(root, "add", "notes.md")
    git(root, "commit", "-q", "-m", "main moves")
    new = git(root, "rev-parse", "HEAD")
    assert new != old
    for _ in range(12):
        clock.t += 901
        c.tick()
        if c.store.track("game", "blender")["state"] == "merged":
            break
    row = c.store.track("game", "blender")
    assert row["state"] == "merged", row["data"]
    assert heads[0] == old and heads[-1] == new and row["merged_sha"] == new
    assert not TM.events(c, "track_gate_retry")          # none of the waits was a retry


def test_the_wrong_place_is_named_before_the_checks_that_did_not_run():
    from foundry_coordinator import fast_lane as FL
    checks = [{"id": f"host.{i}", "result": "FAIL", "detail": "x" * 300} for i in range(6)]
    why = f"Studio: {PR.START}: the open place is 5. {PR.NOTHING}"
    v = {"result": "ERROR", "checks": checks, "error": why}
    for n in (2, 4):
        got = FL.tooling_reasons(v, n)
        assert len(got) == n and AH.infra_signature("merge gate: " + "; ".join(got)) == "wrong_place"
        assert sum(PR.START in x for x in got) == 1
    # any other tooling error keeps its order and words
    v["error"] = "boom"
    assert FL.tooling_reasons(v, 2) == FL.failed_check_lines(v)[:2]
    assert FL.WRONG_PLACE == PR.START + ": "


# ---- the doctor and the place check ------------------------------------------------------------

def test_the_gate_doctor_names_the_place(fakes, repo):
    set_rules, calls = fakes
    toml(repo)
    for place, uni, want in ((TEST_P, TEST_U, "PASS: doctor.place"),
                             (LIVE_P, LIVE_U, "FAIL: doctor.place")):
        set_rules([place_rule_for(place, uni)], [instance(place)])
        out = []
        G.main(["--repo", str(repo), "--timeout", "20", "doctor"], out=out.append)
        assert any(x.startswith(want) for x in out), out


def test_place_check_looks_at_both_servers(game):
    """The gate it answers for does: an OK here with the two on different places would run the
    sprint into the same stop for ever."""
    toml(game)
    out = []
    G.main(["--repo", str(game), "--sync", "mcp_push", "place-check"], out=out.append,
           official=Studio(), community=M.CommunityStudio(Listing(555)))
    assert "different places" in out[-1] and out[-1].startswith("PLACE CHECK ERROR"), out


def test_place_check_says_wrong_place_until_the_test_place_is_open(game):
    toml(game)
    for st, last in ((Studio(555, 556), "PLACE CHECK ERROR: wrong place in Studio"),
                     (Studio(), "PLACE CHECK OK")):
        out = []
        G.main(["--repo", str(game), "--sync", "mcp_push", "place-check"], out=out.append,
               official=st, community=object())
        assert out[-1].startswith(last), out


# ---- the coordinator -----------------------------------------------------------------------------

WRONG = ("scripted Studio gate: tooling: " + PR.refusal(
    {"strict": True, "test_place": TEST_P, "test_universe": TEST_U, "slot": "",
     "live_universes": {LIVE_U}, "never": {LIVE_P}}, 555, 556))


def test_a_wrong_place_waits_for_the_owner_without_a_rerun_or_a_lead_case(tmp_path, monkeypatch):
    assert AH.plan("studio_calls_error", WRONG) == ("wrong_place", "restart")
    assert AH.plan("fast_lane_gate_error", "fast lane: " + WRONG) == ("wrong_place", "verify")
    # ids that cannot be read are the owner's too, never a retry or a Lead case
    toml(tmp_path, raw="[ids", commit=False)
    g = G.Gate(str(tmp_path), "T", "sprint", official=Studio(), community=object())
    with pytest.raises(G.GateTooling) as e:
        g.check_place()
    g.close()
    assert AH.infra_signature(str(e.value)) == "wrong_place"
    assert str(tmp_path) not in str(e.value)
    c, P, clock = LC._c(tmp_path, monkeypatch)
    monkeypatch.setattr(AH, "_can_check", lambda c, P: True)
    LC._stop(c, P, WRONG)
    t = c.store.task("crash", "GP-1")
    assert t["state"] == S.BLOCKED and t["blocker"].startswith("needs the owner (wrong_place)")
    assert "once the TEST place is open" in t["blocker"] and len(t["blocker"]) <= 1000
    assert t["next_action"].startswith("the owner opens the TEST place in Studio")
    assert t["data"]["auto_heal"]["owner"] is True          # place-check runs, then the sprint


def test_the_missing_instances_texts_are_as_they_were(tmp_path, monkeypatch):
    c, P, clock = LC._c(tmp_path, monkeypatch)
    monkeypatch.setattr(AH, "_can_check", lambda c, P: True)
    LC._stop(c, P, "scripted Studio gate: " + LC.MISSING)
    t = c.store.task("crash", "GP-1")
    assert "once it has them" in t["blocker"] and "adds them in Studio" in t["next_action"]


# ---- the two places the ids are kept ----------------------------------------------------------------

def notes(tmp_path, ids, **rb):
    if ids is not None:
        toml(tmp_path, ids, commit=False)
    return PR.notes(SimpleNamespace(raw={"roblox": rb}, workspace=str(tmp_path)))


def test_notes_name_what_differs(tmp_path):
    same = dict(test_universe_id=TEST_U, test_place_id=TEST_P, live_universe_id=LIVE_U,
                never_publish_place_ids=[LIVE_P])
    assert notes(tmp_path, IDS, **same) == []
    got = " | ".join(notes(tmp_path, IDS, **{**same, "test_place_id": 7,
                                             "never_publish_place_ids": []}))
    assert f"test_place = {TEST_P}, the project's roblox.test_place_id = 7" in got
    assert f"live_place = {LIVE_P} is not in" in got
    got = " | ".join(notes(tmp_path, {**IDS, "test_universe": LIVE_U},
                           **{**same, "test_universe_id": LIVE_U}))
    assert "is also the LIVE universe" in got
    assert "no TEST place id" in " | ".join(notes(tmp_path, dict.fromkeys(IDS, 0)))
    toml(tmp_path, raw="[ids", commit=False)
    assert "cannot be read" in notes(tmp_path, None)[0]


def test_notes_are_silent_for_a_game_with_neither(tmp_path):
    assert notes(tmp_path, None) is None


def test_the_doctor_and_the_heartbeat_carry_the_notes(tmp_path):
    from foundry_coordinator.control import ControlChannel
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
    toml(tmp_path, commit=False)
    prof = SimpleNamespace(raw={"roblox": {"test_place_id": 7}}, workspace=str(tmp_path), id="g")
    ad = SimpleNamespace(p=prof)
    [(level, name, text)] = RobloxGameAdapter.id_drift(ad)
    assert level == "WARN" and name == "place ids" and "= 7" in text
    link = SimpleNamespace(c=SimpleNamespace(projects={
        "g": SimpleNamespace(profile=prof),
        "web": SimpleNamespace(profile=SimpleNamespace(raw={}, workspace=str(tmp_path)))}))
    got = ControlChannel._games_status(link)
    assert list(got) == ["g"] and any("= 7" in x for x in got["g"]["place_notes"])


@pytest.mark.parametrize("system", ["proxmox/foundry-slot.sh", "windows/foundry-slot"])
def test_a_slots_push_check_hands_on_the_ids(system):
    """The coordinator's ids, else the --place-id the open place was checked against (never the
    container's STUDIO_OPEN, which may name the place before)."""
    import shutil
    src = open(os.path.join("contrib", "studio-slot", *system.split("/")), encoding="utf-8").read()
    [line] = re.findall(r'^\s*(if \[ -z "\$ids" \].*ids="test_place=.*fi)$', src, re.M)
    assert 'FOUNDRY_GATE_PLACE_IDS="$ids"' in src and '--place-ids) IDS_ARG="${2:-}"' in src
    [check] = re.findall(r'^(case "\$IDS_ARG" in .*esac)$', src, re.M)
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("no bash")

    def sh(code):
        return subprocess.run([bash, "-c", code], capture_output=True, text=True,
                              encoding="utf-8").stdout
    for ids, arg, want in (("", "302", "test_place=302"), ("", "0", ""), ("", "", ""),
                           ("test_place=1,never=2+3", "302", "test_place=1,never=2+3")):
        assert sh(f'PLACE_ARG="{arg}"; ids="{ids}"; {line}; printf %s "$ids"') == want
    good = "test_place=1,test_universe=2,live_universe=3,never=4+5,slot=slot-1.a_b"
    for ids, want in ((good, ""), ("a;rm", "bad"), ("a b", "bad"), ("$(x)", "bad"), ("", "")):
        assert sh(f"bad() {{ printf bad; }}; IDS_ARG='{ids}'; {check}") == want, ids


def test_a_reseeds_real_push_is_held_to_the_projects_ids(monkeypatch):
    from tests.coordinator import test_gap_slots_v337 as GS
    from foundry_coordinator import slot_pool as SP
    ids = "test_place=302,live_universe=8,slot=slot-1"
    real = SP._reseed_work

    def work(slot, project, ws, branch, box):
        box["place_ids"] = ids
        return real({**slot, "place_id": 302}, project, ws, branch, box)
    monkeypatch.setattr(SP, "_reseed_work", work)

    def doctor(seen):
        return [x for x, _ in seen if " doctor " in f" {x} "]
    box, seen = GS._reseed(monkeypatch, [])
    assert box.get("ok") is True and f"--place-ids {ids}" in doctor(seen)[-1]
    assert "--push" in doctor(seen)[-1]
    # scripts older than this release: no real push without the check
    box, seen = GS._reseed(monkeypatch, [(lambda x: "--place-ids" in x,
                                          (2, "foundry-slot: unknown option: --place-ids"))])
    d = doctor(seen)
    assert box.get("ok") is True and len(d) == 2
    assert "--place-ids" not in d[1] and "--push" not in d[1] and "--sync mcp_push" in d[1]
    # older still: --push is refused first, then the ids, then --sync; the reseed still passes
    def no(flag):
        return lambda x: flag in x.split(), (2, f"foundry-slot: unknown option: {flag}")
    box, seen = GS._reseed(monkeypatch, [no("--push"), no("--sync"), no("--place-ids")])
    d = doctor(seen)
    assert box.get("ok") is True, box
    assert len(d) == 3 and "--sync" in d[1] and "--place-ids" not in d[1] and "--sync" not in d[2]
    assert "--place-id 302" in d[2]
