"""v0.181.342 (gap audit item 35): coordinator paths that were covered only by helpers or
source greps, now driven through their entry points: `kit status` through the CLI's main, the
engine's sprint start with an agent lease, a Studio host hold and a hand-edit hold, the control
actions for slots and Studio hand edits through the real control channel, a manual-sync game's
calls run, and a freshly seeded kit game's doctor and gate dry runs.
"""
import subprocess

from tests.coordinator.test_kit_upgrade_v334 import kit  # noqa: F401
from tests.coordinator.test_kit_upgrade_v334 import kit_v11, seed


def _head(g):
    return subprocess.run(["git", "-C", str(g), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()


# ------------------------------------------------------------------ kit status through main

def test_kit_status_through_the_cli_main_changes_nothing(tmp_path, kit, capsys):  # noqa: F811
    from foundry_coordinator.cli import main as cli_main
    kd, root = kit
    g = seed(tmp_path, kd)
    kit_v11(kd, root)
    head = _head(g)
    branches = subprocess.run(["git", "-C", str(g), "branch", "--list"], capture_output=True,
                              text=True, check=True).stdout
    code = cli_main(["--state", str(tmp_path / "nostate"), "kit", "status", "--repo", str(g),
                     "--kit-dir", str(kd)])
    out = capsys.readouterr().out
    assert code == 0
    assert out.splitlines()[0].startswith("kit v1.0.0 -> v1.1.0:")
    assert "TAKE    docs/C.md (new)" in out and "KIT BRANCH" not in out
    assert _head(g) == head and subprocess.run(
        ["git", "-C", str(g), "branch", "--list"], capture_output=True, text=True,
        check=True).stdout == branches                         # no branch made
    assert not (tmp_path / "nostate").exists()                 # no coordinator state opened
    # a checkout that is not a kit game says why, and exits 2
    plain = tmp_path / "plain"
    plain.mkdir()
    subprocess.run(["git", "init", "-q", str(plain)], check=True)
    subprocess.run(["git", "-C", str(plain), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    assert cli_main(["--state", str(tmp_path / "nostate"), "kit", "status", "--repo",
                     str(plain), "--kit-dir", str(kd)]) == 2
    assert "KIT NOT DONE" in capsys.readouterr().out


# ------------------------------------------------------------------ the engine's start holds

from foundry_coordinator import agent_lease as ALZ  # noqa: E402
from foundry_coordinator import states as S  # noqa: E402
from tests.coordinator.helpers import (FakeFoundry, coordinator, make_repo,  # noqa: E402
                                       write_ok, write_profile)

T1 = {"id": "T1", "title": "Make the thing", "spec": "Write src/a.txt containing OK.",
      "scope": ["src/a.txt"]}


class LeaseFoundry(FakeFoundry):
    """FakeFoundry with the router's agent lease calls (agent_lease.py asks them)."""

    def __init__(self, answer):
        super().__init__()
        self.answer, self.asked, self.released = answer, [], []

    def agent_lease(self, project, role, persona, session):
        self.asked.append((project, role, persona, session))
        return dict(self.answer)

    def agent_lease_renew(self, lid):
        return {"ok": True}

    def agent_lease_release(self, lid):
        self.released.append(lid)
        return {"ok": True}


def _game(tmp_path, answer):
    ALZ._NO_ROUTER.clear()
    ALZ._LAST_TICK.clear()
    root, _ = make_repo(tmp_path, "game", [T1])
    f = LeaseFoundry(answer)
    c = coordinator(tmp_path, [write_profile(tmp_path, "game", root)],
                    {"game": write_ok("src/a.txt")}, foundry={"game": f})
    c.approve("game", "T1", [], "victor")
    return c, f


def test_the_start_waits_for_an_agent_holding_nothing_then_starts(tmp_path):
    c, f = _game(tmp_path, {"granted": False, "wait": True, "reason": "claude is full (2/2)"})
    c.tick()
    c.tick()
    t = c.store.task("game", "T1")
    assert t["state"] == S.READY and t["next_action"] == "waiting for an agent: claude is full (2/2)"
    assert f.asked and f.asked[0][:2] == ("game", "implementer")
    assert c.store.holds("game", "T1") == [] and f.binds == []       # no lock, no session
    f.answer = {"granted": True, "enforced": True, "lease_id": "L1", "group": "claude"}
    c.tick()
    t = c.store.task("game", "T1")
    assert t["state"] != S.READY                                   # it started
    impl = [b for b in f.binds if b["role"] == "implementer"]
    assert impl and impl[0]["meta"].get(ALZ.KEY) == "L1"            # the session carries it


def test_a_refused_agent_tells_the_owner_once_and_the_sprint_waits(tmp_path):
    c, f = _game(tmp_path, {"granted": False, "wait": False,
                            "reason": "the persona Foundry-Kilo-Local is disabled"})
    for _ in range(3):
        c.tick()
    t = c.store.task("game", "T1")
    assert t["state"] == S.READY and "refused" in t["next_action"]
    assert c.store.holds("game", "T1") == [] and f.binds == []
    ev = [e for e in c.store.events("game", 200) if "agent_refused" in json_dump(e)]
    assert len(ev) == 1                                             # once per reason


def json_dump(e):
    import json
    return json.dumps(e, default=str)


def test_a_studio_host_hold_comes_before_the_agent(tmp_path, monkeypatch):
    from foundry_coordinator import studio_host
    c, f = _game(tmp_path, {"granted": True, "lease_id": "L1"})
    monkeypatch.setattr(studio_host, "reason", lambda c_, P, tid, windows=None:
                        "waiting: the main Studio is slot-1, which is busy")
    c.tick()
    c.tick()
    t = c.store.task("game", "T1")
    assert t["state"] == S.READY and t["next_action"].startswith("waiting: the main Studio")
    assert f.asked == [] and c.store.holds("game", "T1") == [] and f.binds == []


def test_open_hand_edits_on_its_scripts_hold_the_sprint(tmp_path, monkeypatch):
    from foundry_coordinator import studio_edits
    c, f = _game(tmp_path, {"granted": True, "lease_id": "L1"})
    item = {"id": "se-1", "kind": "edit", "branch": "studio-edits/slot-1-1",
            "scripts": [{"path": "src/a.txt"}]}
    monkeypatch.setattr(studio_edits, "items_for", lambda P: [item])
    monkeypatch.setattr(studio_edits, "notice", lambda c_, P, items: None)
    monkeypatch.setattr(studio_edits, "import_required", lambda P: False)
    c.tick()
    c.tick()
    t = c.store.task("game", "T1")
    assert t["state"] == S.READY
    assert t["next_action"].startswith("waiting for the owner's answer on Studio hand edits "
                                       "(studio-edits/slot-1-1): src/a.txt")
    assert f.asked == [] and c.store.holds("game", "T1") == [] and f.binds == []
    monkeypatch.setattr(studio_edits, "items_for", lambda P: [])     # answered
    c.tick()
    assert f.asked                                                  # it goes on to the agent


# ------------------------------------------------------------------ control actions, end to end

from tests.coordinator.test_control_bridge import act  # noqa: E402
from tests.coordinator.test_control_bridge import env  # noqa: E402,F401


def test_slot_moves_reach_the_coordinator_through_the_channel(env):     # noqa: F811
    cc, ch = env["cc"], env["ch"]
    ch.poll()                                       # the heartbeat declares the slot pool
    a = cc.slot_action("router", "slot_release", "game", {"slot": "slot-9", "to": "other"},
                       "move slot-9 to other")
    ch.poll()
    v = cc.action_view(a["action_id"])
    assert v["status"] == "applied" and "slot-9 is not one of game's slots" in v["status_detail"]
    assert v["claimed_by"] == "coordinator:test"
    a = cc.slot_action("router", "slot_assigned", "game", {"slot": "slot-9", "from": "other"},
                       "slot-9 came from other")
    ch.poll()
    v = cc.action_view(a["action_id"])
    assert v["status"] == "applied" and v["status_detail"] == "slot-9 is now game's (from other)"
    assert v["claimed_by"] == "coordinator:test"


def test_a_hand_edit_answer_reaches_the_coordinator_through_the_channel(env,  # noqa: F811
                                                                         monkeypatch):
    from foundry_coordinator import studio_edits as SE
    cc, ch = env["cc"], env["ch"]
    monkeypatch.setattr(SE, "applies", lambda P: True)   # as an mcp_push game's
    ch.poll()
    item = {"id": "0123abcd", "state": "open", "kind": "edit", "based": "abc123",
            "branch": "studio-edits/slot-1-1", "scripts": [{"path": "src/a.txt"}]}
    monkeypatch.setattr(cc, "studio_edits_view", lambda projects, pid="": {
        "studio_edits": {"game": {"items": [item]}}})
    a = act(cc, kind="studio_edits_answer", task_id="", id="0123abcd", choice="accept")
    assert a["status"] == "accepted"
    ch.poll()
    v = cc.action_view(a["action_id"])
    # the coordinator checks again against its own record: it has no such item
    assert v["status"] == "rejected" and "0123abcd" in v["status_detail"]


# ------------------------------------------------------------------ a manual-sync calls run

from foundry_coordinator.projects.animaluprising import studio_gate as SG  # noqa: E402
from tests.coordinator.test_place_instances_v330 import PlaceStudio, _list  # noqa: E402
from tests.coordinator.test_studio_gate import fakes, repo  # noqa: E402,F401


def _manual_env(fakes, repo, monkeypatch, tmp_path):                    # noqa: F811
    """The calls run's real entry point (studio_gate.main), its Studio snippets answered by a
    fake Studio that holds what was pushed and the place's models."""
    from tests.coordinator.test_studio_gate_calls import UI, host_half, rules
    monkeypatch.setenv("AU_LOCK_DIR", str(tmp_path / "locks"))
    (tmp_path / "locks").mkdir(exist_ok=True)
    monkeypatch.setenv("FOUNDRY_GATE_BRIDGE_PORT", "0")
    set_rules, _ = fakes
    set_rules(*rules(UI))
    host_half(repo, "C1")
    fake = PlaceStudio(models=[("Workspace", "Map")])
    labels = []
    orig = SG.Gate.edit

    def edit(self, code, label="edit", timeout=None):
        labels.append(label)
        if code.startswith("-- foundry-sync:"):
            r = fake.execute_luau(code, "Edit", timeout or 120.0)
            self.raw(label, "", r["text"])
            return r["text"], r["is_error"]
        return orig(self, code, label, timeout)
    monkeypatch.setattr(SG.Gate, "edit", edit)
    return fake, labels


def _calls(repo, sync, rid):
    out = []
    rc = SG.main(["--repo", str(repo), "--sync", sync, "--timeout", "20", "--run-id", rid,
                  "calls", "--sprint", "C1", "--regression", "subset:ui", "--rerun", "all"],
                 out=out.append)
    return rc, out


def test_a_manual_games_calls_run_verifies_without_pushing(fakes, repo, monkeypatch,  # noqa: F811
                                                            tmp_path):
    fake, labels = _manual_env(fakes, repo, monkeypatch, tmp_path)
    rc, out = _calls(repo, "mcp_push", "rid-push")       # what the implementer copied in
    assert rc == 0, "\n".join(out)
    labels.clear()
    rc, out = _calls(repo, "manual", "rid-manual")
    assert rc == 0, "\n".join(out)
    assert out[-1].startswith("CALLS C1 PASS")
    assert not [x for x in labels if x.startswith("sync push")]        # never pushes
    assert "verifyLive" in labels
    text = (repo / "docs" / "progress" / "C1_studio_lines.txt").read_text(encoding="ascii")
    assert "studio_sync = manual" in text
    # the place lacks an instance the tests need: a tooling stop, nothing tested
    _list(repo, ["Workspace.Map", "Workspace.Arena"])
    from tests.coordinator.test_studio_gate_calls import host_half
    host_half(repo, "C1")                                 # the host half on the new HEAD
    labels.clear()
    rc, out = _calls(repo, "manual", "rid-manual-2")
    assert rc == 2, "\n".join(out)
    assert any("1 of 2 instance(s) the tests need are not in the place: Workspace.Arena" in o
               for o in out)
    assert out[-1].startswith("CALLS C1 ERROR")
    assert "verifyLive" not in labels


# ------------------------------------------------------------------ a freshly seeded kit game

def _seed_game(tmp_path, monkeypatch, sync="mcp_push"):
    """`new-game` through the CLI (the real kit), its draft profile made live."""
    import shutil
    from foundry_coordinator.cli import main as cli_main
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@x"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@x")):
        monkeypatch.setenv(k, v)
    g = tmp_path / "Crash"
    rc = cli_main(["new-game", "--id", "crash", "--repo", str(g), "--sync", sync,
                   "--assets", "off", "--draft-dir", str(tmp_path / "profiles")])
    assert rc == 0
    d = tmp_path / "profiles" / "crash"
    shutil.copy(d / "project.draft.toml", d / "project.toml")
    return g, d / "project.toml"


from tests.coordinator.test_roblox_kit_v304 import gate  # noqa: E402,F401


def test_a_seeded_games_adapter_doctor_and_gate_dry_run(tmp_path, monkeypatch,
                                                        gate):  # noqa: F811
    """The kit runner under the generic profile (the gate fixture restores the module after);
    AU's profile, applied by the AU module's import above, is not the kit game's."""
    from foundry_coordinator.adapters import build_project
    from foundry_coordinator.profile import load
    RG = gate
    g, prof = _seed_game(tmp_path, monkeypatch)
    p = load(str(prof))
    object.__setattr__(p, "workspace", str(g))
    P = build_project(p, str(tmp_path / "state"), client=None, foundry=None)
    rows = P.adapter.doctor()
    assert rows and all(len(r) == 3 for r in rows)
    got = {r[1]: r[0] for r in rows}
    for name in ("rule amendment", "done_check.py", "tools/gate.ps1", "tests/GateRunner.lua",
                 "tests/lune/run.luau", "ports"):
        assert got.get(name) == "PASS", rows                 # the kit's own files and ports
    # only a tool the test machine may lack (lune) can fail; the agent files and the hooks
    # are set up later (warnings)
    assert {r[1] for r in rows if r[0] == "FAIL"} <= {"lune"}, rows

    def no_mcp(*a, **k):
        raise AssertionError("a dry run never connects")
    monkeypatch.setattr(RG.M, "connect", no_mcp)
    out = []
    import subprocess
    st = lambda: subprocess.run(["git", "-C", str(g), "status", "--porcelain"],  # noqa: E731
                                capture_output=True, text=True, check=True).stdout
    head = subprocess.run(["git", "-C", str(g), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout
    before = st()
    rc = RG.main(["--repo", str(g), "calls", "--sprint", "S1", "--regression", "full",
                  "--dry-run"], out=out.append)
    assert not (g / ".plan").exists()                     # nothing written, no lock taken
    assert rc == 0 and out[-1] == "DRY-RUN S1 OK", out
    assert any(x.startswith("ROWS 1 (index rows=1") for x in out), out    # the seed's row
    assert not [x for x in out if x.startswith("FAIL")], out
    assert st() == before and subprocess.run(["git", "-C", str(g), "rev-parse", "HEAD"],
                                             capture_output=True, text=True,
                                             check=True).stdout == head
