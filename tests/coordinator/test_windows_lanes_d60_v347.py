"""v0.181.347 (D60): a Windows slot's lanes and its gate's checkout and pipeline run as a third,
non-admin "lanes" account (the installer's -LanesUser, the slot setting lanes_user), reached
over ssh at the slot's address; the admin account in `host` keeps the upkeep. A Windows slot
reached over ssh with no lanes account gets no work at all."""
import subprocess
import types

import pytest

from foundry_coordinator import lane_fetch as F
from foundry_coordinator import lane_tunnel as T
from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slotkeep as SK
from foundry_coordinator import slots as SL
from foundry_coordinator.tracks.manager import TrackError

WIN = {"os": "windows", "studio": "native", "host": "slotadmin@10.0.0.7", "studio_gate": True,
       "lanes_user": "slotlanes", "lanes": True}
NO_LANES = {k: v for k, v in WIN.items() if k != "lanes_user"}
WHY = ("slot slot-w is a Windows slot with no lanes account: its lanes and gates would run as "
       "its administrator (run install\\slot.ps1 -LanesUser <account> on it, D60)")


@pytest.fixture(autouse=True)
def _lanes_checked(monkeypatch):
    """v0.181.351: the upkeep checked the slot's lanes account just now and read a standard
    account (tests/coordinator/test_windows_hardening_v351.py tests the check itself)."""
    from tests.coordinator.test_windows_hardening_v351 import standard_checks
    standard_checks(monkeypatch)


def _prof(slots, pid="crash"):
    return types.SimpleNamespace(raw={"slots": slots}, id=pid)


def _cfg(s):
    return {**SL.configured(_prof({"slot-w": dict(s)}))["slot-w"], "id": "slot-w"}


def test_what_runs_in_the_slot_goes_to_the_lanes_account_and_upkeep_to_the_admin():
    s = _cfg(WIN)
    assert s["lanes_host"] == "slotlanes@10.0.0.7" and s["host"] == "slotadmin@10.0.0.7"
    argv = SL.exec_argv(s, ["bash", "-lc", "C:/Foundry/bin/slot-checkout abc"])
    assert argv[-2] == "slotlanes@10.0.0.7" and "slotadmin@10.0.0.7" not in argv
    assert SL.host_argv(s, ["C:/Foundry/bin/foundry-slot", "status"])[-2] == "slotadmin@10.0.0.7"
    assert SL.lanes_slot(s)["host"] == "slotlanes@10.0.0.7"
    # the game mirror and the Foundry push stay the admin's (upkeep)
    assert s["game_push_url"].startswith("slotadmin@10.0.0.7:C:/Foundry/studio-slot/")
    assert s["foundry_push_url"].startswith("slotadmin@10.0.0.7:")
    # a raw slot (not through configured) is read the same way
    assert SL.lanes_host({**WIN, "id": "slot-w"}) == "slotlanes@10.0.0.7"
    # a Linux slot and a Windows slot on this PC: unchanged
    lin = {"container": "studio-slot", "host": "studio@10.0.0.5", "lanes_user": "x"}
    assert SL.lanes_slot(lin) is lin and SL.lanes_host(lin) == ""
    assert SL.exec_argv(lin, ["df"])[-1] == "docker exec studio-slot df"
    assert SL.lanes_host({**WIN, "host": ""}) == ""


def test_a_lanes_account_that_is_no_account_name_is_never_an_ssh_target():
    for bad in ("x@evil", "-oProxyCommand=calc", "a b", "a" * 21, ""):
        s = {**WIN, "lanes_user": bad, "id": "slot-w"}
        assert SL.lanes_host(s) == "" and SL.lanes_refusal(s) == WHY, bad


def test_a_windows_slot_with_no_lanes_account_takes_no_work():
    w = {**NO_LANES, "id": "slot-w"}
    assert SL.lanes_refusal(w) == WHY and SL.studio_refusal(w) == WHY
    assert SL.lanes_refusal({**WIN, "id": "slot-w"}) == ""
    assert SL.studio_refusal({**WIN, "id": "slot-w"}) == ""
    # a Linux slot, and a Windows slot on this PC (nothing runs as a slot's admin): as before
    assert SL.lanes_refusal({"container": "c", "host": "studio@h", "id": "s1"}) == ""
    assert SL.lanes_refusal({**NO_LANES, "host": "", "id": "slot-w"}) == ""
    # the resync refuses it too (it runs in the slot)
    assert SL.resync(w) == (False, WHY[:200])


def test_the_lanes_paths_use_the_lanes_account():
    s = _cfg(WIN)
    assert F.store_url(s, "pilot") == "slotlanes@10.0.0.7:C:/Foundry/lanes/pilot.git"
    assert T.secrets_argv(s)[-2:] == ["slotlanes@10.0.0.7", "cat C:/Foundry/secrets/lane/lane.json"]
    t = T.tunnel_argv(s, {"agent": 1, "kilo": 2, "opencode": 3})
    assert "slotlanes@10.0.0.7" in t and "slotadmin@10.0.0.7" not in t
    # a Studio MCP block for a bound track's Kilo reaches the relay as the lanes account
    mcp = SL.kilo_mcp_overrides(s)
    assert mcp and all(b["command"][-2] == "slotlanes@10.0.0.7" for b in mcp.values())


def test_nothing_for_the_lanes_runs_as_the_admin_on_a_slot_without_a_lanes_account(monkeypatch):
    s = _cfg(NO_LANES)
    assert "lanes_host" not in s or not s["lanes_host"]
    for call in (lambda: SL.exec_argv(s, ["df"]), lambda: F.store_url(s, "pilot"),
                 lambda: T.secrets_argv(s),
                 lambda: T.tunnel_argv(s, {"agent": 1, "kilo": 2, "opencode": 3})):
        with pytest.raises(SL.LanesRefused, match="no lanes account"):
            call()
    # a bound track's Studio MCP blocks are switched off (review pass 2: raising here left an
    # existing kilo.jsonc on the admin's command, and crashed set_needs)
    mcp = SL.kilo_mcp_overrides(s)
    assert mcp and all(b == {"type": "local", "enabled": False, "timeout": 60000,
                             "command": SL.REFUSED_MCP_COMMAND} for b in mcp.values())
    assert "slotadmin" not in repr(mcp)
    # the lane store's push and fetch refuse it, naming why, before any git runs
    monkeypatch.setattr(F.subprocess, "run", lambda *a, **k: pytest.fail("no git"))
    assert F.push_base("C:/w", s, "crash", "l1", "a" * 40) == {"ok": False, "detail": WHY}
    assert F.fetch("C:/w", s, "slot-w", "crash", "l1") == {"ok": False, "detail": WHY}
    # the upkeep stays on the admin account
    assert SL.host_argv(s, ["C:/Foundry/bin/foundry-slot", "status"])[-2] == "slotadmin@10.0.0.7"
    # no lane tunnel for it
    from foundry_coordinator import automation
    monkeypatch.setattr(automation, "get", lambda prof, key: True)
    assert T.lane_slots(_prof({"slot-w": dict(NO_LANES)})) == {}
    assert list(T.lane_slots(_prof({"slot-w": dict(WIN)}))) == ["slot-w"]


def test_the_admin_account_is_no_lanes_account():
    s = {**WIN, "lanes_user": "SlotAdmin", "id": "slot-w"}
    assert SL.lanes_host(s) == "" and "is the administrator account" in SL.lanes_refusal(s)
    with pytest.raises(SL.LanesRefused):
        SL.exec_argv(s, ["df"])
    # a stale lanes_host key is never read back (always derived)
    assert SL.lanes_host({**WIN, "lanes_host": "evil@10.9.9.9"}) == "slotlanes@10.0.0.7"
    assert SL.lanes_host({**NO_LANES, "lanes_host": "slotlanes@10.0.0.7"}) == ""


def test_the_gate_process_runs_the_checkout_and_pipeline_as_the_lanes_account(monkeypatch):
    """wrap_pipeline's argv, parsed by `slots run` itself (main), reaches the slot as the lanes
    account for the checkout and the pipeline, and as the admin for the mirror and the marks."""
    s = {**_cfg(WIN), "repo": "C:/Foundry/studio-slot/work/Crash", "foundry": "C:/Foundry/app"}
    argv = SL.wrap_pipeline(s, ["--repo", "C:/w", "--task", "T1"], "C:/w", "T1", "a" * 40)
    assert argv[argv.index("--lanes-user") + 1] == "slotlanes"
    seen = {}

    def gate(a, slot):
        seen["slot"] = slot
        seen["checkout"] = SL.exec_argv(slot, ["bash", "-lc", "slot-checkout"])
        seen["mark"] = SL.host_argv(slot, ["sh", "-c", "touch m"])
        return 0
    monkeypatch.setattr(SL, "_run_gate", gate)
    monkeypatch.setattr(SL.GateMark, "start", lambda self: self)
    monkeypatch.setattr(SL.GateMark, "stop", lambda self: None)
    assert SL.main(argv[3:]) == 0
    assert seen["checkout"][-2] == "slotlanes@10.0.0.7" and seen["mark"][-2] == "slotadmin@10.0.0.7"
    # an older coordinator's command line (no --lanes-user) is refused before anything runs
    i = argv.index("--lanes-user")
    old = argv[3:i] + argv[i + 2:]
    monkeypatch.setattr(SL, "_run_gate", lambda a, slot: pytest.fail("nothing runs"))
    monkeypatch.setattr(SL.GateMark, "start", lambda self: pytest.fail("no mark"))
    assert SL.main(old) == 3
    # no --lanes-user for a Linux slot or a Windows slot on this PC
    lin = SL.wrap_pipeline({"container": "studio-slot", "repo": "/r", "foundry": "/f",
                            "host": "studio@h", "lanes_user": "x"}, [], "C:/w", "T1", "a" * 40)
    assert "--lanes-user" not in lin


def test_a_resync_and_a_stop_run_as_the_lanes_account(monkeypatch):
    seen = []

    def run(argv, **kw):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, b"ok", b"")
    monkeypatch.setattr(SL.subprocess, "run", run)
    s = _cfg(WIN)
    assert SL.resync(s, project="crash")[0]
    SL.stop(s, "crash")
    assert [a[-2] for a in seen] == ["slotlanes@10.0.0.7", "slotlanes@10.0.0.7"]
    assert "studio-reopen --wait --rojo" in seen[0][-1] and "slot-proc kill" in seen[1][-1]


# ------------------------------------------------------------------ slot fill and tracks

from tests.coordinator.test_lane_track import world  # noqa: E402,F401  (the lane fixture)


def _slot4(world, **kw):
    s = world["P"].profile.raw["slots"]["slot-4"]
    s.update(os="windows", studio="native", container="", host="slotadmin@10.0.0.7",
             studio_gate=True, **kw)
    s.pop("lanes_user", None) if "lanes_user" not in kw else None
    return s


def test_the_slot_fill_passes_over_a_windows_slot_with_no_lanes_account(world):
    from foundry_coordinator import slotfill
    c, P = world["c"], world["P"]
    _slot4(world)
    P.profile.raw["slots"]["slot-z"] = {"container": "studio-slot", "host": "studio@10.0.0.5"}
    assert slotfill._slot_for(c, P, ["slot-4", "slot-z"], "T1", {"needs": ["backend"]}) == "slot-z"
    assert slotfill._slot_for(c, P, ["slot-4"], "T1", {"needs": ["backend"]}) == ""
    assert slotfill._takes_a_track(c, P, "slot-4",
                                   SL.configured(P.profile)["slot-4"]) is False
    assert "slot-4" not in slotfill.free_slots(c, P)
    _slot4(world, lanes_user="slotlanes")
    assert slotfill._slot_for(c, P, ["slot-4", "slot-z"], "T1", {"needs": ["backend"]}) == "slot-4"


def test_tracks_and_lanes_refuse_a_windows_slot_with_no_lanes_account(world):
    c, P = world["c"], world["P"]
    _slot4(world)
    with pytest.raises(TrackError, match="no lanes account"):
        c.tracks.create(P, "remote1", ["T1"], actor="victor", slot="slot-4")
    from foundry_coordinator import automation
    automation.set_live(P, "remote_lanes", False)
    with pytest.raises(TrackError, match="-LanesUser <account>"):
        c.tracks.create(P, "bound1", ["T1"], actor="victor", slot="slot-4")
    row = c.tracks.create(P, "bound2", ["T1"], actor="victor")
    with pytest.raises(TrackError, match="no lanes account"):
        c.tracks.set_slot(P, row["name"], "slot-4", actor="victor")


# ------------------------------------------------------------------ the slot pool

from tests.coordinator.test_windows_reseed_w3a_v346 import _c, _runner  # noqa: E402


def test_the_pool_reseeds_a_windows_slot_once_it_has_its_lanes_account():
    c, P = _c(dict(NO_LANES, place_id=333))
    SP.assigned(c, P, "slot-w", "victor", reseed=True)
    SP.tick(c, P, start=lambda fn, args: pytest.fail("not reseeded"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    # waiting: not ready (no gate there), tried again each tick
    assert rec["state"] == "waiting" and rec["detail"] == \
        WHY + ": waiting for its lanes account to reseed it"
    assert SP.blocked(c.store, "crash", "slot-w")
    SP.tick(c, P, start=lambda fn, args: pytest.fail("still not reseeded"))
    # the installer reports the account: the next tick reseeds it
    P.profile.raw["slots"]["slot-w"]["lanes_user"] = "slotlanes"
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    assert len(started) == 1 and SP.reseeds(c.store, "crash")["slot-w"]["state"] == "reseeding"
    # without the Studio gate there is nothing to reseed: manual, naming the lanes account
    c, P = _c(dict(NO_LANES, studio_gate=False))
    SP.assigned(c, P, "slot-w", "victor", reseed=True)
    SP.tick(c, P, start=lambda fn, args: pytest.fail("not reseeded"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "manual" and rec["detail"] == WHY + ": nothing to reseed"


def test_an_older_foundry_slot_without_push_check_never_pushes_as_the_admin(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: ok")),
        ("slot-checkout", (0, "SLOT-CHECKOUT abc OK (sync mcp_push)")),
        ("foundry-slot doctor", (0, "ok relay: answers")),
        ("push-check", (2, "foundry-slot: unknown option: push-check (see --help)")),
    ], seen))
    monkeypatch.setattr(SK, "keep_fresh", lambda slot, ws, br, since=0: {"ok": True, "detail": ""})
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    box = {"sync": "mcp_push"}
    SP._reseed_work(_cfg({**WIN, "place_id": 333}), "crash", "C:/w", "main", box)
    assert not box.get("ok") and "the slot's foundry-slot has no push-check" in box["error"]
    doctor = [a for a, t in seen if " doctor " in " ".join(a)]
    assert len(doctor) == 1 and "--push" not in doctor[0][-1] and "--sync" not in doctor[0][-1]
    # the checkout ran as the lanes account, the reseed and the doctor as the admin
    by = {k: next(a[-2] for a, t in seen if k in a[-1])
          for k in ("foundry-slot reseed", "slot-checkout", " doctor ", "push-check")}
    assert by == {"foundry-slot reseed": "slotadmin@10.0.0.7", "slot-checkout": "slotlanes@10.0.0.7",
                  " doctor ": "slotadmin@10.0.0.7", "push-check": "slotlanes@10.0.0.7"}


def test_a_failed_push_check_fails_the_reseed(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: ok")),
        ("slot-checkout", (0, "SLOT-CHECKOUT abc OK (sync mcp_push)")),
        ("foundry-slot doctor", (0, "ok relay: answers")),
        ("push-check", (1, "ok relay: answers\nFAIL push: a push from the slot's checkout failed")),
    ], seen))
    monkeypatch.setattr(SK, "keep_fresh", lambda slot, ws, br, since=0: {"ok": True, "detail": ""})
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    box = {"sync": "mcp_push"}
    SP._reseed_work(_cfg({**WIN, "place_id": 333}), "crash", "C:/w", "main", box)
    assert box["error"] == "slot doctor: push: a push from the slot's checkout failed"
    # a game that does not push: no push-check at all
    seen.clear()
    box = {}
    monkeypatch.setattr(SK, "_run", _runner([
        ("slot-checkout", (0, "SLOT-CHECKOUT abc OK")),
        ("foundry-slot doctor", (0, "ok relay: answers"))], seen))
    SP._reseed_work(_cfg({**WIN, "place_id": 333}), "crash", "C:/w", "main", box)
    assert box.get("ok") and not [a for a, t in seen if "push-check" in a[-1]]


def test_the_schema_and_defaults_know_the_lanes_account():
    from foundry_automation import schema as SCH
    assert "lanes_user" in {f[0] for f in SCH.SLOT_FIELDS} and SL.DEFAULTS["lanes_user"] == ""
    assert "lanes_host" not in {f[0] for f in SCH.SLOT_FIELDS}      # derived, never a setting


# ------------------------------------------------------------------ review pass 2

def test_a_kilo_config_follows_the_lanes_account_both_ways(tmp_path):
    """Review (pass 2): a refused slot left an existing kilo.jsonc on the admin's command."""
    import json
    kc = tmp_path / "kilo.jsonc"
    kc.write_text(json.dumps({"mcp": {
        "Roblox_Studio": {"type": "local", "enabled": True, "command": ["ssh", "slotadmin@x", "o"]},
        "robloxstudio-mcp": {"type": "local", "enabled": False, "command": ["mine"]},
        "media": {"type": "local", "enabled": True, "command": ["m"]}}}), encoding="utf-8")
    refused, ok = _cfg(NO_LANES), _cfg(WIN)
    assert SL.patch_kilo_config(str(kc), refused) == ["Roblox_Studio"]
    mcp = json.loads(kc.read_text(encoding="utf-8"))["mcp"]
    assert mcp["Roblox_Studio"] == {"type": "local", "enabled": False, "timeout": 60000,
                                    "command": SL.REFUSED_MCP_COMMAND}
    # a block the track switched off itself, and other servers, are left alone
    assert mcp["robloxstudio-mcp"] == {"type": "local", "enabled": False, "command": ["mine"]}
    assert mcp["media"]["command"] == ["m"]
    assert SL.patch_kilo_config(str(kc), refused) == []
    # the slot gets its lanes account: the switched-off block points at it again
    assert SL.patch_kilo_config(str(kc), ok) == ["Roblox_Studio"]
    mcp = json.loads(kc.read_text(encoding="utf-8"))["mcp"]
    assert mcp["Roblox_Studio"]["enabled"] is True
    assert mcp["Roblox_Studio"]["command"][-2] == "slotlanes@10.0.0.7"
    assert mcp["robloxstudio-mcp"]["command"] == ["mine"]


def test_a_settings_revision_repatches_a_bound_tracks_kilo(world):
    import json
    from foundry_coordinator import automation
    c, P = world["c"], world["P"]
    _slot4(world, lanes_user="slotlanes")
    automation.set_live(P, "remote_lanes", False)
    row = c.tracks.create(P, "bound1", ["T1"], actor="victor", slot="slot-4")
    kc = row["data"]["kilo_config"]
    with open(kc, "w", encoding="utf-8") as f:
        json.dump({"mcp": {"Roblox_Studio": {"type": "local", "enabled": True,
                                             "command": ["ssh", "slotlanes@10.0.0.7", "o"]}}}, f)
    c.store.merge_track_data(P.id, "bound1", kilo_reload=False)
    # the revision drops the lanes account: the block is switched off and Kilo reloads
    P.profile.raw["slots"]["slot-4"].pop("lanes_user")
    c.tracks.after_config_apply(P, {}, {})
    with open(kc, encoding="utf-8") as f:
        blk = json.load(f)["mcp"]["Roblox_Studio"]
    assert blk["enabled"] is False and blk["command"] == SL.REFUSED_MCP_COMMAND
    assert c.store.track(P.id, "bound1")["data"]["kilo_reload"] is True
    ev = [e for e in c.store.events(P.id) if e["kind"] == "track_slot_mcp"]
    assert any("no lanes account" in str(e["detail"].get("refused") or "") for e in ev)
    # and back once the account is reported
    c.store.merge_track_data(P.id, "bound1", kilo_reload=False)
    P.profile.raw["slots"]["slot-4"]["lanes_user"] = "slotlanes"
    c.tracks.after_config_apply(P, {}, {})
    with open(kc, encoding="utf-8") as f:
        blk = json.load(f)["mcp"]["Roblox_Studio"]
    assert blk["enabled"] is True and "slotlanes@10.0.0.7" in blk["command"]
    # a Linux slot's track is never touched here (with a container, so the slot is configured
    # and a missing guard would rewrite the block for docker exec)
    P.profile.raw["slots"]["slot-4"].update(os="linux", container="studio-slot")
    assert c.tracks.repatch_slot_mcp(P) == []
    with open(kc, encoding="utf-8") as f:
        assert "slotlanes@10.0.0.7" in json.load(f)["mcp"]["Roblox_Studio"]["command"]
    P.profile.raw["slots"]["slot-4"].update(os="windows", container="")
    # a remote lane's kilo.jsonc (on the slot) is never patched here
    c.store.merge_track_data(P.id, "bound1", remote_worktree="C:/Foundry/lanes/game/bound1")
    P.profile.raw["slots"]["slot-4"].pop("lanes_user")
    assert c.tracks.repatch_slot_mcp(P) == []
    c.store.merge_track_data(P.id, "bound1", remote_worktree=None)
    # a kilo.jsonc that cannot be read is named; the pass goes on
    with open(kc, "w", encoding="utf-8") as f:
        f.write("{not json")
    assert c.tracks.repatch_slot_mcp(P) == []
    ev = [e for e in c.store.events(P.id) if e["kind"] == "track_kilo_config_failed"]
    assert ev and ev[0]["detail"]["track"] == "bound1"


def test_a_slot_left_manual_for_its_lanes_account_is_looked_at_again():
    c, P = _c(dict(NO_LANES, studio_gate=False))
    SP.assigned(c, P, "slot-w", "victor", reseed=True)
    SP.tick(c, P, start=lambda fn, args: pytest.fail("not reseeded"))
    assert SP.reseeds(c.store, "crash")["slot-w"]["state"] == "manual"
    # the installer runs with -LanesUser and -StudioUser: the next tick reseeds it
    P.profile.raw["slots"]["slot-w"].update(lanes_user="slotlanes", studio_gate=True)
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    assert len(started) == 1 and SP.reseeds(c.store, "crash")["slot-w"]["state"] == "reseeding"
    # any other manual slot stays manual
    c, P = _c(dict(WIN, studio_gate=False))
    SP.assigned(c, P, "slot-w", "victor", reseed=True)
    SP.tick(c, P, start=lambda fn, args: pytest.fail("not reseeded"))
    P.profile.raw["slots"]["slot-w"]["studio_gate"] = True
    SP.tick(c, P, start=lambda fn, args: pytest.fail("a manual slot stays manual"))


def test_two_projects_with_different_lanes_accounts_for_one_slot_conflict():
    assert "lanes_user" in T.TUNNEL_KEYS


def test_a_track_made_from_a_main_kilo_with_refused_blocks_never_switches_them_on():
    import json
    from foundry_automation import jsonc
    from foundry_coordinator import kilo_config as K
    refused = {"type": "local", "enabled": False, "timeout": 60000,
               "command": SL.REFUSED_MCP_COMMAND}
    main = json.dumps({"mcp": {"Roblox_Studio": dict(refused), "robloxstudio-mcp": dict(refused)}})
    # needs with Studio: kept off and marked (switched on with the slot's lanes account)
    out = jsonc.parse(K.track_text(main, ["studio"], None, "C:/w")["text"])["mcp"]
    assert any(b == refused for b in out.values())
    assert all(b["enabled"] is False for b in out.values())
    # needs without Studio: the mark goes, so patch_kilo_config never switches them on
    out = jsonc.parse(K.track_text(main, ["backend"], None, "C:/w")["text"])["mcp"]
    assert all(b["command"] == ["foundry-studio-not-needed"] and b["enabled"] is False
               for b in out.values())


def test_a_manual_slot_waits_once_the_studio_gate_is_on_without_a_lanes_account():
    c, P = _c(dict(NO_LANES, studio_gate=False))
    SP.assigned(c, P, "slot-w", "victor", reseed=True)
    SP.tick(c, P, start=lambda fn, args: pytest.fail("not reseeded"))
    P.profile.raw["slots"]["slot-w"]["studio_gate"] = True
    SP.tick(c, P, start=lambda fn, args: pytest.fail("no lanes account yet"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "waiting" and "waiting for its lanes account" in rec["detail"]
