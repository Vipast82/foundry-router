"""v0.181.345 (D49 W2, second half): the Studio gate on a Windows slot.

W1's refusals are lifted: a track is bound to a Windows slot, its gate takes its lock, slot fill
offers it any sprint but one needing Blender (outside D49), and a lane on it may need Studio.
The gate runs C:/Foundry/bin/slot-checkout (with the task for the Studio client's log), pushes
when the project does, and a resync reopens Studio through the Studio account's client
(studio-reopen --rojo). A lane's Kilo on the slot starts the relay connector itself (no bash).
A Linux slot's commands are unchanged."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from foundry_coordinator import slots as SL

ROOT = Path(__file__).resolve().parents[2]
# a Windows slot whose installer ran with -StudioUser (it reported studio_gate at ready)
WIN = {"os": "windows", "studio": "native", "host": "slotadmin@10.0.0.7", "studio_gate": True,
       "lanes_user": "slotlanes"}  # v0.181.347: and its lanes account (D60)


@pytest.fixture(autouse=True)
def _lanes_checked(monkeypatch):
    """v0.181.351: the upkeep checked the slot's lanes account just now and read a standard
    account (tests/coordinator/test_windows_hardening_v351.py tests the check itself)."""
    from tests.coordinator.test_windows_hardening_v351 import standard_checks
    standard_checks(monkeypatch)


class _Prof:
    def __init__(self, slots, pid="crash"):
        self.raw, self.id = {"slots": slots}, pid


def test_studio_runs_on_a_windows_slot_with_its_studio_account_and_blender_stays_linux():
    w = {**WIN, "id": "slot-w"}
    assert SL.studio_refusal(w) == "" and SL.studio_refusal({"container": "c"}) == ""
    for off in ({**w, "studio_gate": False}, {k: v for k, v in w.items() if k != "studio_gate"}):
        assert SL.studio_refusal(off) == (
            "slot slot-w is a Windows slot that runs no Studio gate: its installer ran without "
            "-StudioUser (run install\\slot.ps1 -StudioUser <account> on it, D59)")
    assert SL.blender_refusal(w) == ("slot slot-w is a Windows slot, which runs no Blender "
                                     "pipeline (outside D49)")
    assert SL.blender_refusal({"container": "c", "id": "s1"}) == ""
    assert SL.push_capable({**WIN, "container": ""}) and SL.push_capable({"container": "c"})
    assert not SL.push_capable({"container": ""})
    assert SL.checkout_cmd(w) == "C:/Foundry/bin/slot-checkout"
    assert SL.checkout_cmd({"container": "c"}) == "slot-checkout"


def test_a_windows_slot_gate_pushes_when_the_project_does():
    s = {**SL.configured(_Prof({"w": dict(WIN)}))["w"], "id": "w"}
    argv = SL.wrap_pipeline(s, ["pipeline"], "/w", "T1", "abc", sync="mcp_push")
    i = argv.index("--")
    j = argv.index("--sync")
    assert j < i and argv[j:j + 10] == ["--sync", "mcp_push", "--studio-id", "w", "--os", "windows",
                                        "--python", "C:/Foundry/venv/Scripts/python.exe",
                                        "--lanes-user", "slotlanes"]     # v0.181.347 (D60)
    assert "--lanes-verdict" in argv[:i]                                   # v0.181.351
    # a Linux container slot: exactly as before
    lin = SL.wrap_pipeline({**SL.DEFAULTS, "container": "studio-slot", "id": "s1",
                            "repo": "/home/studio/work/AnimalUprising"}, ["pipeline"], "/w", "T1",
                           "abc", sync="mcp_push")
    j = lin.index("--")
    assert lin[j - 4:j] == ["--sync", "mcp_push", "--studio-id", "s1"] and "--os" not in lin


class _R:
    def __init__(self, text, rc=0):
        self.stdout, self.returncode = text.encode(), rc


def _gate_args(tmp_path, **kw):
    import argparse
    a = dict(container="", slot_repo="C:/Foundry/studio-slot/work/crash", foundry="C:/f",
             path_prefix="", worktree=str(tmp_path), task="T1", head="abc123", checkout_timeout=60,
             pipeline=["pipeline", "--repo", str(tmp_path)], sync="", studio_id="",
             lune_cache_dir="", lane_worktree="")
    a.update(kw)
    return argparse.Namespace(**a)


def test_the_gate_runs_the_windows_slot_checkout_and_its_studio_mcp_env(tmp_path, monkeypatch):
    seen, popen = [], []

    def docker(slot, script, timeout=None, stdout=None):
        seen.append(script)
        return _R("SLOT-CHECKOUT abc123 OK\n")
    monkeypatch.setattr(SL, "_docker", docker)

    class P:
        def __init__(self, argv, **kw):
            popen.append(argv)

        def wait(self):
            return 0
    monkeypatch.setattr(SL.subprocess, "Popen", P)
    monkeypatch.setattr(SL, "copy_back", lambda *a, **k: [])
    monkeypatch.setenv("FOUNDRY_SLOT_PROJECT", "crash")
    slot = {"container": "", "host": "", "ssh": None, "game_push_url": "", "foundry_push_url": "",
            "foundry_host_dir": "", "os": "windows", "python": "C:/py.exe"}
    SL._run_gate(_gate_args(tmp_path), slot)
    assert seen[0] == "FOUNDRY_TASK=T1 C:/Foundry/bin/slot-checkout abc123 --expect-project crash"
    script = popen[0][-1]
    assert "export FOUNDRY_MCP_OFFICIAL=" in script
    # -P: nothing in the game copy is imported by the elevated admin's python
    assert "cd C:/Foundry/studio-slot/work/crash && C:/py.exe -P -m foundry_coordinator." \
        "studio_calls" in script
    # a Linux slot: the container's own slot-checkout, as before
    seen.clear()
    SL._run_gate(_gate_args(tmp_path, slot_repo="/home/studio/work/crash"),
                 {**slot, "os": "linux", "container": "studio-slot", "python": "python3"})
    assert seen[0] == "slot-checkout abc123 --expect-project crash"
    assert "&& python3 -m foundry_coordinator.studio_calls" in popen[-1][-1]   # as before


def test_a_resync_on_a_windows_slot_reopens_studio_through_its_client(monkeypatch):
    seen, waits = [], []
    monkeypatch.setattr(SL, "_docker", lambda slot, script, timeout=None, stdout=None:
                        seen.append(script) or waits.append(timeout)
                        or _R("studio-reopen: Studio is back (ok)\n"))
    ok, detail = SL.resync({**WIN, "id": "slot-w"}, project="crash")
    assert ok and detail == "studio-reopen: Studio is back (ok)"
    assert seen[0].endswith("C:/Foundry/bin/studio-reopen --wait --rojo --expect-project crash")
    assert seen[0].startswith(SL.guard_sh("crash", {**WIN}))           # the marker file guard
    assert waits[0] == 420             # as a Linux slot: auto-heal waits on it
    seen.clear()
    SL.resync({**WIN, "id": "slot-w"}, restart_rojo=False)
    assert seen[0] == "C:/Foundry/bin/studio-reopen --wait"
    # without its Studio account nothing is run
    seen.clear()
    ok, detail = SL.resync({**WIN, "studio_gate": False, "id": "slot-w"})
    assert not ok and "runs no Studio gate" in detail and seen == []
    # a Linux slot: as before
    seen.clear()
    SL.resync({"container": "studio-slot", "id": "s1"}, project="crash")
    assert seen[0].endswith("pkill -x rojo || true; sleep 3; studio-reopen --wait "
                            "--expect-project crash") and waits[-1] == 420


def test_a_windows_slot_waits_longer_for_its_checkout_unless_set():
    got = SL.configured(_Prof({"w": dict(WIN), "v": {**WIN, "checkout_timeout_s": 900},
                               "l": {"container": "c"}}))
    assert got["w"]["checkout_timeout_s"] == 2100 and got["v"]["checkout_timeout_s"] == 900
    assert got["l"]["checkout_timeout_s"] == 600
    argv = SL.wrap_pipeline({**got["w"], "id": "w"}, ["pipeline"], "/w", "T1", "abc")
    assert argv[argv.index("--checkout-timeout") + 1] == "2100"


def test_a_lanes_kilo_on_a_windows_slot_starts_the_relay_connector_itself():
    s = SL.configured(_Prof({"w": dict(WIN)}))["w"]
    off = SL.lane_mcp_block(s, "Roblox_Studio", {"environment": {"X": "1"}})
    assert off == {"command": ["C:/Foundry/venv/Scripts/python.exe", "-P", "-m",
                               "foundry_client.mcp_relay", "connect", "official"],
                   "environment": {"X": "1", "PYTHONPATH": "C:/Foundry/studio-slot/foundry",
                                   "PYTHONIOENCODING": "utf-8",
                                   "FOUNDRY_MCP_PROFILE": "lane"}}       # v0.181.352 (D64)
    assert SL.lane_mcp_block(s, "robloxstudio-mcp")["command"][-1] == "community"
    lin = SL.configured(_Prof({"l": {"container": "c"}}))["l"]
    assert SL.lane_mcp_block(lin, "Roblox_Studio") == {
        "command": ["/usr/local/bin/studio-mcp-official"]}


from tests.coordinator.test_lane_track import world  # noqa: E402,F401  (the lane fixture)


def test_a_lane_on_a_windows_slot_may_need_studio_and_reaches_it_through_the_relay(world):
    c, P = world["c"], world["P"]
    s = P.profile.raw["slots"]["slot-4"]
    s.update(os="windows", studio="native", container="", host="", studio_gate=True)
    kilo = {"mcp": {"Roblox_Studio": {"type": "local", "command": ["C:/x/mcp.bat"],
                                      "enabled": True},
                    "robloxstudio-mcp": {"type": "local", "command": ["npx", "x"],
                                         "enabled": True, "environment": {"K": "v"}}}}
    Path(P.profile.workspace, "kilo.jsonc").write_text(json.dumps(kilo), encoding="utf-8")
    row = c.tracks.create(P, "remote1", ["T1"], needs=["studio"], actor="victor", slot="slot-4")
    assert row["data"]["host"] == "slot-4" and "studio" in row["needs"]
    from foundry_automation import jsonc
    got = jsonc.parse(Path(row["data"]["kilo_config"]).read_text(encoding="utf-8"))["mcp"]
    py = "C:/Foundry/venv/Scripts/python.exe"
    assert got["Roblox_Studio"]["enabled"] is True
    assert got["Roblox_Studio"]["command"] == [py, "-P", "-m", "foundry_client.mcp_relay",
                                               "connect", "official"]
    assert got["robloxstudio-mcp"]["command"] == [py, "-P", "-m", "foundry_client.mcp_relay",
                                                  "connect", "community"]
    assert got["robloxstudio-mcp"]["environment"]["FOUNDRY_MCP_PROFILE"] == "lane"
    assert got["robloxstudio-mcp"]["environment"]["K"] == "v"
    # Blender on a lane stays refused, on either OS
    from foundry_coordinator.tracks.manager import TrackError
    with pytest.raises(TrackError, match="has no blender yet"):
        c.tracks.create(P, "remote2", ["B1"], needs=["blender"], actor="victor", slot="slot-4")


def test_the_installer_sets_up_the_studio_account():
    ps = (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")
    assert '[string]$StudioUser = ""' in ps
    for want in ('"studio-mcp-official", "robloxstudio-mcp", "slot-checkout", "studio-reopen"',
                 # not an administrator (v0.181.351: account-check.ps1, every privileged group)
                 "$verdict = Test-StandardAccount $Name",
                 "is the account running this installer",               # not this one
                 "has not signed in yet (no profile)",
                 # v0.181.347 (D60): the lanes account reads the relay file
                 # (v0.181.351: the Studio account writes below the relay folder, never on it)
                 'Grant-AccountFolder $relayDir $studio.Sid "the Studio account"',
                 '"*$($lanesAcct.Sid):(OI)(CI)RX"',
                 "mcp_relay_reader = $lanesAcct.Sid", 'title_match = "[SLOT-"', "api_port = 47812",
                 "-LogonType Interactive -RunLevel Limited", "-LogonType S4U -RunLevel Limited",
                 '"Foundry Studio client"', '"Foundry lanes client"',
                 "$want.components.rojo = @{ enabled = $true; project = $gameCopy; port = 34872 }",
                 "this slot holds lanes but runs no Studio gate",
                 # C:\\Foundry: written only by administrators (elevated) and SYSTEM;
                 # v0.181.347 (D60): the lanes account writes its lanes (and its folders)
                 '& icacls $Root /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" '
                 '"*S-1-5-18:(OI)(CI)F" `',
                 # v0.181.351: below its folders only (Grant-AccountFolder)
                 'Grant-AccountFolder $d $lanesAcct.Sid',
                 'Unregister-ScheduledTask -TaskName "Foundry Studio client" -Confirm:$false',
                 '& icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q'):
        assert want in ps, want
    # the account is checked before anything changes
    assert ps.index("if ($StudioUser) { $studio = Get-StudioAccount $StudioUser }") < \
        ps.index('Say "1/8 tools"')
    # C:\\Foundry is locked before any client is started from it
    lock = ps.index("& icacls $Root /inheritance:r")
    assert lock < ps.index('Start-ScheduledTask -TaskName "Foundry lanes client"')
    # v0.181.347 (D60): no client of the admin account is started any more
    assert 'Start-Process -FilePath (Join-Path $venv "Scripts\\pythonw.exe")' not in ps
    # a run without -StudioUser after one with it removes only the Studio account's task (the
    # lanes account's client stays)
    undo = ps.index('if (Get-ScheduledTask -TaskName "Foundry Studio client"')
    assert 'Unregister-ScheduledTask -TaskName "Foundry lanes client"' not in ps[undo:]
    if os.name == "nt":
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            "$e=$null; [void][System.Management.Automation.Language.Parser]::"
                            f"ParseFile('{ROOT / 'install' / 'slot.ps1'}',[ref]$null,[ref]$e); "
                            "$e.Count"], capture_output=True, text=True, timeout=60)
        assert r.stdout.strip() == "0", r.stdout + r.stderr


def test_a_sprint_needing_blender_is_never_bound_to_a_windows_slot(tmp_path):
    from foundry_coordinator.tracks.manager import TrackError
    from tests.coordinator.test_tracks_manager import env
    c, P, root = env(tmp_path)
    P.profile.raw.setdefault("slots", {}).update({
        "slot-1": {"container": "studio-slot", "host": "studio@10.0.0.5"},
        "slot-w": dict(WIN)})
    with pytest.raises(TrackError, match="runs no Blender pipeline"):
        c.tracks.create(P, "art", ["B1"], needs=["blender"], actor="victor", slot="slot-w")
    row = c.tracks.create(P, "art", ["B1"], needs=["blender"], actor="victor", slot="slot-1")
    with pytest.raises(TrackError, match="runs no Blender pipeline"):
        c.tracks.set_slot(P, row["name"], "slot-w", actor="victor")
    # a sprint needing neither goes there
    assert c.tracks.create(P, "code", ["T1"], needs=["backend"], actor="victor",
                           slot="slot-w")["data"]["slot"] == "slot-w"


def test_blender_never_goes_to_a_windows_slot():
    from foundry_coordinator import slot_blender as SB

    class Prof:
        def __init__(self, raw, slot=""):
            self.raw = raw
            if slot:
                self.slot = slot
    raw = {"slots": {"slot-w": dict(WIN), "slot-1": {"container": "c"}},
           "blender": {"pool": ["slot-w:2", "slot-1:2", "local:1"], "slot": "slot-w"}}
    assert [w["id"] for w in SB.pool(Prof(raw))] == ["slot-1", SB.LOCAL]
    assert [w["id"] for w in SB.pool(Prof(raw, "slot-w"))] == ["slot-1", SB.LOCAL]
    assert [w["id"] for w in SB.pool(Prof(raw, "slot-1"))] == ["slot-1", SB.LOCAL]
    assert SB.blender_slot(Prof(raw, "slot-w")) == "" == SB.blender_slot(Prof(raw))
    raw["blender"]["slot"] = "slot-1"
    assert SB.blender_slot(Prof(raw, "slot-w")) == "slot-1"
    assert SB.blender_slot(Prof(raw, "slot-1")) == "slot-1"


def test_the_gates_time_limit_counts_a_longer_slot_checkout(monkeypatch):
    from foundry_coordinator import studio_calls as SC
    calls = SC.StudioCalls.__new__(SC.StudioCalls)
    monkeypatch.setattr(SC, "settings", lambda P: {"host_timeout_minutes": 30,
                                                    "run_budget_minutes": 30,
                                                    "full_run_budget_minutes": 60})
    for slot, want in ((None, 75), ({"checkout_timeout_s": 600}, 75),
                       ({**WIN, "checkout_timeout_s": 2100}, 100)):
        monkeypatch.setattr(calls, "_slot", lambda P, s=slot: s, raising=False)
        assert calls._limit_s(None, {}) == want * 60, slot
