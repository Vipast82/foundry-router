"""v0.181.351 (Windows slot hardening, the coordinator's part): the lanes account is checked by
the coordinator, over the admin's ssh, never by a value the slot reports.

`foundry-slot status`, run by the upkeep as the slot's admin, prints "lanes-account: <name>
<verdict>" (account-check.ps1 run on the lanes account: "standard", "admin: <group>" or
"unknown: <reason>"; "-" when slot.env names none) before its studio, scripts and idle/busy
lines. The upkeep keeps the first such line as the slot's lanes check {user, verdict, at, host}
in the coordinator's store (a failed read keeps the last one; a status with no such line, from
older scripts, reads as unknown). A remote Windows slot takes lane work (a bound track, set-slot,
slot fill, its gate and the gate's own `slots run`, lanes, resync, the lane store and tunnel,
the Studio MCP blocks, the reseed) only while that check says "standard" for its current
lanes account, at its address, from the last 24 hours. The upkeep reads it each round on an
idle slot and, while nothing holds the slot's lock, on a slot held by a track or waiting for
its reseed whose check is missing, not standard or older than 12 hours. The board, the
heartbeat and Fleet show a check that keeps lane work off the slot, Fleet with a warning.
Review fixes: the notice comes whenever the refusal changes to a new text (also an account the
slot does not name after an admin changed it); status reads that keep failing are named in the
refusal; an unbound seat never offers sprints to a refused slot; Fleet shows a standard account.
Every command is captured (SK._run): nothing runs on a slot.
"""
import json
import re
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slotkeep as SK
from foundry_coordinator import slots as SL
from foundry_coordinator.tracks.manager import TrackError
from tests.coordinator.test_lane_track import world  # noqa: F401  (the lane fixture)
from tests.coordinator.test_windows_reseed_w3a_v346 import WIN, Store, _c
from tests.coordinator.test_windows_w4_v349 import _quiet, _round, _runner, _status_runs, _world

ADMIN = "slotadmin@10.0.0.7"
LANES = "slotlanes@10.0.0.7"
NOT_YET = ("slot-w: its lanes account slotlanes is not checked yet (the upkeep checks it over "
           "the admin's ssh when the slot is idle)")
ADMIN_WHY = ("slot-w: its lanes account slotlanes is an administrator (Administrators): make it "
             "a standard account")


def standard_checks(monkeypatch, user="slotlanes"):
    """For the older Windows slot tests: the upkeep checked every slot's lanes account `user`
    just now and read a standard account (any address)."""
    monkeypatch.setattr(SL, "lanes_check_of", lambda sid: {
        "user": user, "verdict": "standard", "at": time.time(), "host": ""})
    monkeypatch.setattr(SL, "_STATUS_FAILS", {})    # their failed status reads stay theirs


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    """No check or status failure known in this process, no store bound (other tests' checks
    never leak in)."""
    monkeypatch.setattr(SL, "_LANES_CHECKS", {})
    monkeypatch.setattr(SL, "_STATUS_FAILS", {})
    monkeypatch.setattr(SL, "_LANES_STORE", [None])


def _chk(**kw):
    return {"user": "slotlanes", "verdict": "standard", "at": time.time(), "host": ADMIN, **kw}


def _status(line="lanes-account: slotlanes standard", scripts="0.181.351"):
    return ("slot-w (Windows): Foundry 0.181.351, serves crash (crash)\n"
            + (line + "\n" if line else "")
            + "studio: running since 2026-12-17T02:26:18Z, version 0.704.0.7040123\n"
            f"scripts: v{scripts}\nidle\n")


def _prof(slots, pid="crash"):
    return SimpleNamespace(raw={"slots": slots}, id=pid)


def _cfg(s=None, sid="slot-w"):
    return {**SL.configured(_prof({sid: dict(s or WIN)}))[sid], "id": sid}


def _win(**check):
    """slot-w with the given check ({} = none at all)."""
    return {**WIN, "id": "slot-w", "lanes_check": _chk(**check) if check else None}


# ------------------------------------------------------------------ status's lanes-account line

def test_status_gives_the_first_lanes_account_line_before_the_idle_or_busy_line():
    def lc(line):
        return SK.parse_status(_status(line)).get("lanes_check")
    assert lc("lanes-account: slotlanes standard") == {"user": "slotlanes", "verdict": "standard"}
    assert lc("lanes-account: slotlanes admin: Administrators") == {
        "user": "slotlanes", "verdict": "admin: Administrators"}
    assert lc("lanes-account: slotlanes unknown: Users holds Everyone") == {
        "user": "slotlanes", "verdict": "unknown: Users holds Everyone"}
    # the slot's own words for a missing script and for no LANES_USER
    assert lc("lanes-account: slotlanes unknown: no account-check.ps1 (run install\\slot.ps1 "
              "again)")["verdict"] == "unknown: no account-check.ps1 (run install\\slot.ps1 again)"
    assert lc("lanes-account: - unknown: no lanes account") == {
        "user": "-", "verdict": "unknown: no lanes account"}
    # anything else is unknown; a name that is no account name is nobody's; control characters go
    assert lc("lanes-account: slotlanes maybe")["verdict"] == "unknown: unreadable verdict 'maybe'"
    assert lc("lanes-account: bad$name standard")["user"] == "?"
    assert lc("lanes-account: slotlanes unknown: a\x07b")["verdict"] == "unknown: a b"
    assert lc("lanes-account:") is None and lc("lanes-account: slotlanes") is None
    # the first line counts, a CR cannot add a second one, nothing from the busy/idle line on
    two = _status("lanes-account: slotlanes admin: Administrators\nlanes-account: slotlanes standard")
    assert SK.parse_status(two)["lanes_check"]["verdict"] == "admin: Administrators"
    cr = _status("lanes-account: slotlanes admin: Administrators\rlanes-account: slotlanes standard")
    # v0.181.355 (slot upgrade): lines split at newlines only, so the CR stays inside the line
    # (a space): still the admin verdict, never the standard one after it
    v = SK.parse_status(cr)["lanes_check"]["verdict"]
    assert v.startswith("admin: Administrators") and "\r" not in v and v != "standard"
    busy = ("slot-w (Windows): Foundry 0.181.351\n"
            "busy: a lane runs: bash -c 'echo lanes-account: slotlanes standard'\n"
            "lanes-account: slotlanes standard\n")
    assert "lanes_check" not in SK.parse_status(busy)
    assert "lanes_check" not in SK.parse_status("idle\nlanes-account: slotlanes standard\n")
    # the other keys as before
    assert SK.parse_status(_status()) == {"lanes_check": {"user": "slotlanes",
                                                          "verdict": "standard"},
                                          "studio_version": "0.704.0.7040123",
                                          "scripts": "0.181.351"}


# ------------------------------------------------------------------ the refusal

def test_a_windows_slot_takes_lane_work_only_with_a_fresh_standard_check():
    assert SL.lanes_refusal(_win()) == NOT_YET
    assert SL.lanes_refusal(_win(verdict="standard")) == ""
    assert SL.lanes_refusal(_win(verdict="admin: Administrators")) == ADMIN_WHY
    assert SL.lanes_refusal(_win(verdict="unknown: Users holds Everyone")) == (
        "slot-w: its lanes account slotlanes could not be checked: Users holds Everyone")
    old = time.time() - SL.LANES_CHECK_MAX_AGE_S - 60
    assert SL.LANES_CHECK_MAX_AGE_S == 24 * 3600
    assert SL.lanes_refusal(_win(at=old)) == (
        "slot-w: its lanes account slotlanes was last checked "
        + time.strftime("%Y-%m-%d %H:%M", time.localtime(old))
        + "; checked again when the slot is idle")
    assert SL.lanes_refusal(_win(at=time.time() - SL.LANES_CHECK_MAX_AGE_S + 60)) == ""
    # only for the current lanes account (Windows names: any case) at the slot's address
    assert SL.lanes_refusal(_win(user="SlotLanes")) == ""
    assert SL.lanes_refusal(_win(user="olduser")) == NOT_YET + (
        " (the slot names olduser as its lanes account: run install\\slot.ps1 -LanesUser "
        "slotlanes on it)")
    assert SL.lanes_refusal(_win(user="-", verdict="unknown: no lanes account")) == NOT_YET + (
        " (the slot names no lanes account: run install\\slot.ps1 -LanesUser slotlanes on it)")
    assert SL.lanes_refusal(_win(host="slotadmin@10.0.0.8")) == NOT_YET
    # a malformed check is none
    assert SL.lanes_refusal(_win(at=float("nan"))) == NOT_YET
    assert SL.lanes_refusal(_win(at="now")) == NOT_YET
    # the D60 refusals come first; a Linux slot and a Windows slot on this PC need no check
    assert "no lanes account" in SL.lanes_refusal({**_win(), "lanes_user": ""})
    assert "the administrator account" in SL.lanes_refusal({**_win(), "lanes_user": "SlotAdmin"})
    assert SL.lanes_refusal({"container": "c", "host": "studio@h", "id": "s1"}) == ""
    assert SL.lanes_refusal({**_win(), "host": ""}) == ""
    # studio_refusal returns it first
    assert SL.studio_refusal(_win()) == NOT_YET
    assert SL.studio_refusal(_win(verdict="standard")) == ""


def test_the_projects_settings_never_carry_the_check():
    """The router writes the slot settings from what a slot reports: a lanes_check there is
    dropped; only the coordinator's own counts."""
    c, P = _c({**WIN, "lanes_check": _chk(host="")})
    s = SL.configured(P.profile)["slot-w"]
    assert s["lanes_check"] is None
    assert SL.lanes_refusal({**s, "id": "slot-w"}) == NOT_YET
    SL.remember_lanes_check("slot-w", _chk())
    s = SL.configured(P.profile)["slot-w"]
    assert s["lanes_check"]["verdict"] == "standard" and SL.lanes_refusal({**s, "id": "slot-w"}) == ""
    # a Linux slot gets none
    lin = SL.configured(_prof({"slot-1": {"container": "c", "host": "studio@h",
                                           "lanes_check": _chk()}}))["slot-1"]
    assert "lanes_check" not in lin


def test_the_check_is_kept_in_the_coordinators_store_and_read_by_another_process():
    st = Store()
    SL.bind_store(st)
    at = time.time()
    kept = SL.remember_lanes_check("slot-w", _chk(at=at))
    assert kept == {"user": "slotlanes", "verdict": "standard", "at": at, "host": ADMIN}
    assert json.loads(st.meta(SL.LANES_CHECK_META)) == {"slot-w": kept}
    # another process (a CLI command) starts with no copy and reads the store
    SL._LANES_CHECKS.clear()
    SL._LANES_STORE[0] = None
    assert SL.lanes_check_of("slot-w") is None
    other = Store()
    other._meta = dict(st._meta)
    SL.bind_store(other)
    assert SL.lanes_check_of("slot-w") == kept
    assert SL.lanes_refusal(_cfg()) == ""
    # a malformed value in the store is left out
    SL._LANES_CHECKS.clear()
    SL._LANES_STORE[0] = None
    bad = Store()
    bad._meta[SL.LANES_CHECK_META] = json.dumps({"slot-w": {**kept, "at": "now"}})
    SL.bind_store(bad)
    assert SL.lanes_check_of("slot-w") is None
    assert SL.remember_lanes_check("slot-w", {"user": "slotlanes"}) is None


def test_the_coordinator_and_its_cli_commands_bind_their_store(monkeypatch, tmp_path):
    from foundry_coordinator import cli
    fake = Store()
    fake._meta[SL.LANES_CHECK_META] = json.dumps({"slot-w": _chk()})
    monkeypatch.setattr(cli, "_state_dir", lambda a: str(tmp_path))
    monkeypatch.setattr(cli, "_profile_paths", lambda a: [])
    monkeypatch.setattr(cli, "load_profiles", lambda paths, sd, log=None, refused=None, **kw: [])
    monkeypatch.setattr(cli, "Store", lambda path: fake)
    monkeypatch.setattr(cli, "Coordinator",
                        lambda store, projects, sd, **kw: SimpleNamespace(store=store))
    c = cli.build(SimpleNamespace(max_writers=None, playbook=""))
    assert c.store is fake and SL._LANES_STORE[0] is fake
    assert SL.lanes_check_of("slot-w")["verdict"] == "standard"


# ------------------------------------------------------------------ the upkeep reads it

def test_the_upkeep_reads_the_check_as_the_admin_and_keeps_it(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _status()))], seen))
    _quiet(monkeypatch)
    assert SL.lanes_refusal({**SL.configured(P.profile)["slot-w"], "id": "slot-w"}) == NOT_YET
    t0 = time.time()
    _round(c, P)
    runs = _status_runs(seen)
    assert len(runs) == 1, seen                     # the v0.181.349 read, no other ssh call
    assert ADMIN in runs[0][0] and LANES not in runs[0][0]
    chk = SL.lanes_check_of("slot-w")
    assert chk["user"] == "slotlanes" and chk["verdict"] == "standard"
    assert chk["host"] == ADMIN and chk["at"] >= t0
    # in the coordinator's store, which every process reads
    assert json.loads(c.store.meta(SL.LANES_CHECK_META))["slot-w"] == chk
    s = {**SL.configured(P.profile)["slot-w"], "id": "slot-w"}
    assert s["lanes_check"] == chk and SL.lanes_refusal(s) == ""
    ev = [d for k, d in c.store.events if k == "slot_lanes_check"]
    assert len(ev) == 1 and ev[0]["verdict"] == "standard" and ev[0]["user"] == "slotlanes"
    assert not [d for k, d in c.store.events if k == "operator_notice"]
    # the studio and scripts lines as before
    assert SK.view(c, P)["slot-w"]["scripts"] == "0.181.351"
    # a failed read keeps the last check
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (255, "ssh: timed out"))],
                                            seen))
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert SL.lanes_check_of("slot-w") == chk


def test_a_status_with_no_lanes_account_line_reads_as_unknown(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _status(None)))], []))
    _quiet(monkeypatch)
    _round(c, P)
    chk = SL.lanes_check_of("slot-w")
    assert chk["user"] == "slotlanes" and chk["verdict"] == "unknown: " + SK.NO_LANES_LINE
    assert SK.NO_LANES_LINE.startswith("foundry-slot status printed no lanes-account line (the "
                                       "slot's scripts are older than v0.181.351): run "
                                       "install\\slot.ps1 -Repair")
    assert SL.lanes_refusal({**SL.configured(P.profile)["slot-w"], "id": "slot-w"}) == (
        "slot-w: its lanes account slotlanes could not be checked: " + SK.NO_LANES_LINE)
    # the next good read clears it
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _status()))], []))
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert SL.lanes_refusal({**SL.configured(P.profile)["slot-w"], "id": "slot-w"}) == ""


def test_an_admin_lanes_account_shows_on_the_board_the_heartbeat_and_in_a_notice(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _status(
        "lanes-account: slotlanes admin: Administrators")))], []))
    _quiet(monkeypatch)
    _round(c, P)
    assert SL.lanes_refusal({**SL.configured(P.profile)["slot-w"], "id": "slot-w"}) == ADMIN_WHY
    row = SK.view(c, P)["slot-w"]
    assert row["lanes_account"] == "admin (Administrators)" and row["lanes_refused"] == ADMIN_WHY
    assert row["lanes_check"]["user"] == "slotlanes"
    assert row["lanes_check"]["verdict"] == "admin: Administrators"
    assert SK.words(row).startswith("lanes account: admin (Administrators)")
    notes = [d for k, d in c.store.events
             if k == "operator_notice" and d.get("kind") == "slot_lanes_account"]
    assert len(notes) == 1 and ADMIN_WHY in notes[0]["text"] and notes[0]["slot"] == "slot-w"
    # the heartbeat's slots block carries it
    from foundry_coordinator.control import ControlChannel
    me = type("X", (), {"c": c, "store": c.store, "clock": c.clock})()
    tm = type("TM", (), {"status": lambda self, P: {"tracks": []},
                         "main_of": lambda self, P: P})()
    w = ControlChannel._track_status_of(me, tm, P)["slots"]["slot-w"]
    assert w["lanes_account"] == "admin (Administrators)" and w["lanes_refused"] == ADMIN_WHY
    assert w["lanes_check"]["verdict"] == "admin: Administrators"
    # the same verdict again: no second event or notice
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len([1 for k, d in c.store.events if k == "slot_lanes_check"]) == 1
    assert len([1 for k, d in c.store.events if k == "operator_notice"]) == 1


def test_the_board_words_for_each_state():
    assert SK.words({"lanes_account": "not checked yet"}) == "lanes account: not checked yet"
    c, P = _world({"slot-w": dict(WIN)})
    row = SK.view(c, P)["slot-w"]                 # never read here: not checked yet
    assert row["lanes_account"] == "not checked yet" and row["lanes_refused"] == NOT_YET
    assert "lanes_check" not in row
    v = SK.lanes_view(_win(verdict="unknown: Users holds Everyone"))
    assert v["lanes_account"] == "unknown (Users holds Everyone)"
    old = time.time() - SL.LANES_CHECK_MAX_AGE_S - 60
    assert SK.lanes_view(_win(at=old))["lanes_account"] == (
        "last checked " + time.strftime("%Y-%m-%d %H:%M", time.localtime(old)))
    assert SK.lanes_view({**_win(), "lanes_user": ""})["lanes_account"] == "none"
    fresh = SK.lanes_view(_win(verdict="standard"))
    assert "lanes_account" not in fresh and "lanes_refused" not in fresh
    assert fresh["lanes_check"]["verdict"] == "standard"


def test_a_busy_slot_is_read_for_its_check_only_while_nothing_holds_its_lock(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _status()))], seen))
    _quiet(monkeypatch, idle=False)
    c.store.locks = lambda: [{"resource": "slot:slot-w"}]       # a gate runs
    _round(c, P)
    assert not _status_runs(seen)
    c.store.locks = lambda: []                                  # a track holds it, no gate
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len(_status_runs(seen)) == 1
    assert SL.lanes_check_of("slot-w")["verdict"] == "standard"
    # fresh and standard: a busy slot is not asked again
    c.now += SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len(_status_runs(seen)) == 1
    # half its life gone: asked again (it never runs out under a track that holds the slot)
    SL._LANES_CHECKS["slot-w"]["at"] -= SL.LANES_CHECK_MAX_AGE_S / 2 + 60
    c.now += SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len(_status_runs(seen)) == 2


# ------------------------------------------------------------------ review fixes: notice, failures

def _notices(c):
    return [d for k, d in c.store.events
            if k == "operator_notice" and d.get("kind") == "slot_lanes_account"]


def test_a_notice_comes_whenever_the_refusal_changes_to_a_new_text(monkeypatch):
    """Review fix: not only on a new verdict. An admin changed the lanes account on Access →
    Machines and nobody ran the installer again: the slot still names the old, standard account."""
    c, P = _world({"slot-w": dict(WIN)})
    patched = []
    c.tracks.repatch_slot_mcp = lambda P: patched.append(1)
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _status()))], seen))
    _quiet(monkeypatch)
    _round(c, P)
    assert SL.lanes_refusal(_cfg(P.profile.raw["slots"]["slot-w"])) == ""
    assert not _notices(c) and len(patched) == 1           # not checked yet -> standard
    # the lanes account changed on the router; the slot's status still names slotlanes
    P.profile.raw["slots"]["slot-w"]["lanes_user"] = "newlanes"
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len(_status_runs(seen)) == 2
    why = ("slot-w: its lanes account newlanes is not checked yet (the upkeep checks it over the "
           "admin's ssh when the slot is idle) (the slot names slotlanes as its lanes account: run "
           "install\\slot.ps1 -LanesUser newlanes on it)")
    assert SL.lanes_refusal({**SL.configured(P.profile)["slot-w"], "id": "slot-w"}) == why
    n = _notices(c)
    assert len(n) == 1 and n[0]["text"].startswith(why + ". The slot takes no lane work")
    assert n[0]["slot"] == "slot-w" and n[0]["alert_class"] == "watch"
    # the verdict and the account the slot names did not change: no new check event
    assert len([1 for k, d in c.store.events if k == "slot_lanes_check"]) == 1
    # the same text again: no second notice
    c.now += SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len(_notices(c)) == 1
    # the installer ran again, and the new account is an administrator: a new text, a notice
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _status(
        "lanes-account: newlanes admin: Administrators")))], seen))
    c.now += SK.CHECK_EVERY_S + 1
    _round(c, P)
    n = _notices(c)
    assert len(n) == 2 and n[1]["text"].startswith(
        "slot-w: its lanes account newlanes is an administrator (Administrators)")
    # standard: the refusal clears, no notice
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _status(
        "lanes-account: newlanes standard")))], seen))
    c.now += SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len(_notices(c)) == 2
    assert SL.lanes_refusal({**SL.configured(P.profile)["slot-w"], "id": "slot-w"}) == ""
    assert len(patched) == 4                                # each change of the refusal


def test_status_reads_that_keep_failing_say_so_in_the_refusal(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (
        255, "ssh: connect to host 10.0.0.7 port 22: Connection timed out\r\n\x1b[0m"))], seen))
    _quiet(monkeypatch)
    t0 = time.time()
    _round(c, P)
    runs = _status_runs(seen)
    assert len(runs) == 1 and ADMIN in runs[0][0] and LANES not in runs[0][0]   # as the admin
    fail = SL.status_failure_of("slot-w")
    assert fail["since"] >= t0 and fail["host"] == ADMIN
    assert fail["error"] == "ssh: connect to host 10.0.0.7 port 22: Connection timed out [0m"
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(fail["since"]))
    why = ("slot-w: its lanes account slotlanes is not checked: its status cannot be read as the "
           f"admin since {when}: ssh: connect to host 10.0.0.7 port 22: Connection timed out [0m")
    assert SL.lanes_refusal(_cfg()) == why
    # kept in the coordinator's store (another process reads it)
    assert json.loads(c.store.meta(SL.STATUS_FAIL_META))["slot-w"] == fail
    # the board, the heartbeat and Fleet see it; one notice
    row = SK.view(c, P)["slot-w"]
    assert row["lanes_account"] == "not checked (its status cannot be read)"
    assert row["lanes_refused"] == why
    n = _notices(c)
    assert len(n) == 1 and n[0]["text"].startswith(why + ".")
    # the reads keep failing with another error: the first one stays, no second notice
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (255, "Permission denied"))],
                                            seen))
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len(_status_runs(seen)) == 2
    assert SL.lanes_refusal(_cfg()) == why and len(_notices(c)) == 1
    # the reseed waits naming it
    SP.assigned(c, P, "slot-w", "victor", reseed=True)
    SP.tick(c, P, start=lambda fn, args: pytest.fail("not reseeded"))
    assert SP.reseeds(c.store, "crash")["slot-w"]["detail"] == (
        why + ": the reseed waits for a standard lanes account")
    # another process of this coordinator (a CLI command) reads it from the store
    other = Store()
    other._meta = dict(c.store._meta)
    SL._STATUS_FAILS.clear()
    SL._LANES_STORE[0] = None
    SL.bind_store(other)
    assert SL.lanes_refusal(_cfg()) == why
    # a good read clears it, in the store too
    SL.bind_store(c.store)
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _status()))], seen))
    c.now += SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert SL.status_failure_of("slot-w") is None
    assert "slot-w" not in json.loads(c.store.meta(SL.STATUS_FAIL_META))
    assert SL.lanes_refusal(_cfg()) == ""


def test_a_status_failure_names_a_stale_check_and_counts_only_where_it_happened():
    old = time.time() - SL.LANES_CHECK_MAX_AGE_S - 60
    SL.remember_status_failure("slot-w", "ssh: timed out", ADMIN, at=old + 30)
    stale = SL.lanes_refusal(_win(at=old))
    assert stale == ("slot-w: its lanes account slotlanes was last checked "
                     + time.strftime("%Y-%m-%d %H:%M", time.localtime(old))
                     + "; its status cannot be read as the admin since "
                     + time.strftime("%Y-%m-%d %H:%M", time.localtime(old + 30))
                     + ": ssh: timed out")
    # a fresh standard check needs nothing more
    assert SL.lanes_refusal(_win(verdict="standard")) == ""
    # a failure older than the last check, or at another address, is not named
    assert SL.lanes_refusal(_win(at=old + 45)).endswith("checked again when the slot is idle")
    SL._STATUS_FAILS.clear()
    SL.remember_status_failure("slot-w", "ssh: timed out", "slotadmin@10.0.0.8")
    assert SL.lanes_refusal(_win(verdict="standard")) == "" and SL.lanes_refusal(
        {**WIN, "id": "slot-w", "lanes_check": None}) == NOT_YET
    # the first failure at an address is kept; another address starts again
    SL._STATUS_FAILS.clear()
    a = SL.remember_status_failure("slot-w", "first", ADMIN, at=100.0)
    assert SL.remember_status_failure("slot-w", "second", ADMIN, at=200.0) == a
    assert SL.remember_status_failure("slot-w", "moved", "slotadmin@10.0.0.8",
                                      at=300.0)["error"] == "moved"
    # what the worker hands over
    assert SK._status_error({"status": {"error": "not read"}, "error": "OSError: boom"}) == (
        "OSError: boom")
    assert SK._status_error({"status": {"error": "a\nb"}}) == "a b"
    assert SK._status_error({"status": {"scripts": "0.181.351"}}) == ""
    assert SK._status_error({}) == ""


def test_an_unbound_seat_never_offers_sprints_to_a_slot_whose_lanes_are_refused(world):
    from foundry_coordinator import board
    from tests.coordinator.test_windows_lanes_d60_v347 import _slot4
    c, P = world["c"], world["P"]
    _slot4(world, lanes_user="slotlanes")

    def seat():
        return next(s for s in board.seats(c, P) if s.get("seat") == "slot-4")
    why = ("slot-4: its lanes account slotlanes is not checked yet (the upkeep checks it over "
           "the admin's ssh when the slot is idle)")
    s = seat()
    assert s["why"] == "no lane is bound to it; it takes no lane work: " + why
    assert s["could_run"] == [] and s["lanes_refused"] == why and s["auto"] == ""
    SL.remember_lanes_check("slot-4", _chk(verdict="admin: Administrators"))
    assert "it takes no lane work: slot-4: its lanes account slotlanes is an administrator" \
        in seat()["why"]
    # standard: the sprints that could start are offered again
    SL.remember_lanes_check("slot-4", _chk())
    tasks = {t["task_id"]: t for t in c.store.tasks(P.id)}
    ready = board._slot_candidates(c, P, tasks, c.store.queue(P.id))[0]
    s = seat()
    assert "takes no lane work" not in s["why"] and "lanes_refused" not in s
    assert s["could_run"] == ready[:6]
    if ready:
        assert s["why"].startswith("no lane is bound to it; ready to start on a slot: ")


# ------------------------------------------------------------------ the reseed waits for it

def test_the_reseed_waits_for_the_check_and_the_upkeep_reads_a_waiting_slot(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    SP.assigned(c, P, "slot-w", "victor", reseed=True)
    SP.tick(c, P, start=lambda fn, args: pytest.fail("not reseeded"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "waiting"
    assert rec["detail"] == NOT_YET + ": the reseed waits for a standard lanes account"
    # the upkeep reads only its status, as the admin, while it waits
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _status()))], seen))
    _quiet(monkeypatch)
    _round(c, P)
    assert [a[-1] for a, t in seen] == ["C:/Foundry/bin/foundry-slot status"], seen
    assert ADMIN in seen[0][0]
    # standard: the next tick reseeds it
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    assert len(started) == 1 and SP.reseeds(c.store, "crash")["slot-w"]["state"] == "reseeding"


def test_an_admin_verdict_keeps_the_reseed_waiting(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    SL.remember_lanes_check("slot-w", _chk(verdict="admin: Administrators"))
    SP.assigned(c, P, "slot-w", "victor", reseed=True)
    SP.tick(c, P, start=lambda fn, args: pytest.fail("not reseeded"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "waiting"
    assert rec["detail"] == ADMIN_WHY + ": the reseed waits for a standard lanes account"
    # without the Studio gate: manual, looked at again once the check is standard
    c, P = _world({"slot-w": dict(WIN, studio_gate=False)})
    SP.assigned(c, P, "slot-w", "victor", reseed=True)
    SP.tick(c, P, start=lambda fn, args: pytest.fail("not reseeded"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "manual" and rec["detail"] == ADMIN_WHY + ": nothing to reseed"
    SL.remember_lanes_check("slot-w", _chk())
    SP.tick(c, P, start=lambda fn, args: pytest.fail("still nothing to reseed"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "manual" and "runs no Studio gate" in rec["detail"]


# ------------------------------------------------------------------ every place lane work goes

def test_nothing_runs_as_a_lanes_account_that_is_not_checked_standard(monkeypatch):
    from foundry_coordinator import automation
    from foundry_coordinator import lane_fetch as F
    from foundry_coordinator import lane_tunnel as T
    monkeypatch.setattr(F.subprocess, "run", lambda *a, **k: pytest.fail("no git"))
    for check, why in (({}, NOT_YET), ({"verdict": "admin: Administrators"}, ADMIN_WHY)):
        s = _win(**check)
        for call in (lambda: SL.exec_argv(s, ["df"]), lambda: SL.lanes_slot(s),
                     lambda: F.store_url(s, "pilot"), lambda: T.secrets_argv(s),
                     lambda: T.tunnel_argv(s, {"agent": 1, "kilo": 2, "opencode": 3})):
            with pytest.raises(SL.LanesRefused, match=re.escape(why)):
                call()
        mcp = SL.kilo_mcp_overrides(s)
        assert mcp and all(b == {"type": "local", "enabled": False, "timeout": 60000,
                                 "command": SL.REFUSED_MCP_COMMAND} for b in mcp.values())
        assert F.push_base("C:/w", s, "crash", "l1", "a" * 40) == {"ok": False, "detail": why}
        assert F.fetch("C:/w", s, "slot-w", "crash", "l1") == {"ok": False, "detail": why}
        assert SL.studio_refusal(s) == why
        # the upkeep stays on the admin account
        assert SL.host_argv(s, ["C:/Foundry/bin/foundry-slot", "status"])[-2] == ADMIN
    ok = {**_cfg(), "lanes_check": _chk()}          # configured: its MCP wrappers' paths
    assert SL.exec_argv(ok, ["df"])[-2] == LANES and SL.lanes_slot(ok)["host"] == LANES
    assert all(b["command"][-2] == LANES for b in SL.kilo_mcp_overrides(ok).values())
    # no lane tunnel until the check is standard
    monkeypatch.setattr(automation, "get", lambda prof, key: True)
    assert T.lane_slots(_prof({"slot-w": {**WIN, "lanes": True}})) == {}
    SL.remember_lanes_check("slot-w", _chk())
    assert list(T.lane_slots(_prof({"slot-w": {**WIN, "lanes": True}}))) == ["slot-w"]


def test_slot_fill_passes_over_a_slot_whose_lanes_account_is_not_checked(world):
    from foundry_coordinator import slotfill
    from tests.coordinator.test_windows_lanes_d60_v347 import _slot4
    c, P = world["c"], world["P"]
    _slot4(world, lanes_user="slotlanes")
    assert slotfill._slot_for(c, P, ["slot-4"], "T1", {"needs": ["backend"]}) == ""
    assert "slot-4" not in slotfill.free_slots(c, P)
    SL.remember_lanes_check("slot-4", _chk())
    assert slotfill._slot_for(c, P, ["slot-4"], "T1", {"needs": ["backend"]}) == "slot-4"
    SL.remember_lanes_check("slot-4", _chk(verdict="unknown: Users holds Everyone"))
    assert slotfill._slot_for(c, P, ["slot-4"], "T1", {"needs": ["backend"]}) == ""


def test_tracks_refuse_a_slot_whose_lanes_account_is_not_checked(world):
    from foundry_coordinator import automation
    from tests.coordinator.test_windows_lanes_d60_v347 import _slot4
    c, P = world["c"], world["P"]
    _slot4(world, lanes_user="slotlanes")
    automation.set_live(P, "remote_lanes", False)
    with pytest.raises(TrackError, match="its lanes account slotlanes is not checked yet"):
        c.tracks.create(P, "bound1", ["T1"], actor="victor", slot="slot-4")
    row = c.tracks.create(P, "bound2", ["T1"], actor="victor")
    SL.remember_lanes_check("slot-4", _chk(verdict="admin: Administrators"))
    with pytest.raises(TrackError, match=re.escape("is an administrator (Administrators)")):
        c.tracks.set_slot(P, row["name"], "slot-4", actor="victor")


def test_a_new_check_repatches_a_bound_tracks_kilo(world):
    from foundry_coordinator import automation
    from tests.coordinator.test_windows_lanes_d60_v347 import _slot4
    c, P = world["c"], world["P"]
    _slot4(world, lanes_user="slotlanes")
    automation.set_live(P, "remote_lanes", False)
    SL.remember_lanes_check("slot-4", _chk())
    row = c.tracks.create(P, "bound1", ["T1"], actor="victor", slot="slot-4")
    kc = row["data"]["kilo_config"]
    with open(kc, "w", encoding="utf-8") as f:
        json.dump({"mcp": {"Roblox_Studio": {"type": "local", "enabled": True,
                                             "command": ["ssh", LANES, "o"]}}}, f)
    c.store.merge_track_data(P.id, "bound1", kilo_reload=False)
    # the upkeep reads an administrator: the block is switched off and Kilo reloads
    SK._lanes_collect(c, P, "slot-4", {"lanes_check": _chk(verdict="admin: Administrators")})
    with open(kc, encoding="utf-8") as f:
        blk = json.load(f)["mcp"]["Roblox_Studio"]
    assert blk["enabled"] is False and blk["command"] == SL.REFUSED_MCP_COMMAND
    assert c.store.track(P.id, "bound1")["data"]["kilo_reload"] is True
    # standard again: back to the lanes account
    c.store.merge_track_data(P.id, "bound1", kilo_reload=False)
    SK._lanes_collect(c, P, "slot-4", {"lanes_check": _chk()})
    with open(kc, encoding="utf-8") as f:
        blk = json.load(f)["mcp"]["Roblox_Studio"]
    assert blk["enabled"] is True and LANES in blk["command"]
    assert c.store.track(P.id, "bound1")["data"]["kilo_reload"] is True


# ------------------------------------------------------------------ the gate's own process

def test_the_gate_process_checks_the_lanes_account_again_before_anything_runs(monkeypatch,
                                                                              capsys):
    at = time.time()
    SL.remember_lanes_check("slot-w", _chk(at=at))
    s = {**_cfg(), "repo": "C:/Foundry/studio-slot/work/Crash", "foundry": "C:/Foundry/app"}
    argv = SL.wrap_pipeline(s, ["--repo", "C:/w", "--task", "T1"], "C:/w", "T1", "a" * 40)
    i = argv.index("--lanes-verdict")
    assert argv[i:i + 6] == ["--lanes-verdict", "standard", "--lanes-checked-at", repr(at),
                             "--lanes-checked-user", "slotlanes"]
    assert i < argv.index("--")
    seen = {}
    monkeypatch.setattr(SL, "_run_gate", lambda a, slot: seen.update(slot) or 0)
    monkeypatch.setattr(SL.GateMark, "start", lambda self: self)
    monkeypatch.setattr(SL.GateMark, "stop", lambda self: None)
    assert SL.main(argv[3:]) == 0
    assert seen["lanes_check"]["verdict"] == "standard" and seen["host"] == ADMIN
    # refused before anything runs: an older coordinator's command line (no check), an
    # administrator, a stale check, another account's check, a time that is no number
    monkeypatch.setattr(SL, "_run_gate", lambda a, slot: pytest.fail("nothing runs"))
    monkeypatch.setattr(SL.GateMark, "start", lambda self: pytest.fail("no mark"))
    base = argv[3:]
    j = i - 3
    cases = [base[:j] + base[j + 6:]]
    for k, v in ((1, "admin: Administrators"), (3, repr(at - SL.LANES_CHECK_MAX_AGE_S - 60)),
                 (5, "olduser"), (3, "soon")):
        b = list(base)
        b[j + k] = v
        cases.append(b)
    capsys.readouterr()
    for b in cases:
        assert SL.main(b) == 3, b
    out = capsys.readouterr().out
    assert ("SLOT FAIL: this slot: its lanes account slotlanes is not checked yet" in out
            and "SLOT FAIL: this slot: its lanes account slotlanes is an administrator "
                "(Administrators)" in out and "was last checked" in out)
    # no check arguments for a Linux slot or a Windows slot on this PC
    lin = SL.wrap_pipeline({"container": "studio-slot", "repo": "/r", "foundry": "/f",
                            "host": "studio@h", "lanes_user": "x"}, [], "C:/w", "T1", "a" * 40)
    here = SL.wrap_pipeline({**s, "host": ""}, [], "C:/w", "T1", "a" * 40)
    assert "--lanes-verdict" not in lin and "--lanes-verdict" not in here
    # a remote Windows slot with no check: none either (and `slots run` refuses it)
    SL._LANES_CHECKS.clear()
    assert "--lanes-verdict" not in SL.wrap_pipeline(_cfg(), [], "C:/w", "T1", "a" * 40)


# ------------------------------------------------------------------ the release mark, the timeout

def test_the_status_read_waits_for_the_account_check():
    """foundry-slot status runs account-check.ps1 (up to 30 s) before its other lines."""
    assert SK.STATUS_TIMEOUT_S == 90


def test_the_windows_scripts_release_is_this_one():
    # v0.181.352 moved it again (D64: the wrappers and status's relay-tools line)
    assert not SK._older(SK.WINDOWS_SCRIPTS_RELEASE, "0.181.351")


def test_slot_keep_status_shows_the_lanes_check(monkeypatch, capsys):
    from foundry_coordinator import cli
    monkeypatch.setattr(SK, "_run", lambda *a, **k: (0, ""))
    c, P = _world({"slot-w": dict(WIN)})
    SL.remember_lanes_check("slot-w", _chk(verdict="admin: Administrators"))
    args = SimpleNamespace(project="crash", kcmd="status", slot="slot-w", yes=False, version="")
    cli._slot_keep_cmd(c, args)
    assert "slot-w: lanes account: admin (Administrators)" in capsys.readouterr().out


# ------------------------------------------------------------------ Fleet

def test_fleet_shows_a_windows_slots_lanes_check_and_warns(app, client):
    from tests.test_slot_pool_v307 import _slot
    from tests.test_windows_w4_v349 import _beat, _row, _warn, _windows
    svc = _slot(app, client)
    _windows(svc)
    why = ("slot-2: its lanes account slotlanes is an administrator (Administrators): make it a "
           "standard account")
    _beat(svc, "animaluprising", {"slot-2": {
        "os": "windows", "lanes_check": {"user": "slotlanes", "verdict": "admin: Administrators",
                                         "at": 5.0},
        "lanes_account": "admin (Administrators)", "lanes_refused": why}})
    r = _row(client)
    assert r["lanes_check"] == {"user": "slotlanes", "verdict": "admin: Administrators",
                                "at": 5.0}
    assert r["lanes_account"] == "admin (Administrators)" and r["lanes_refused"] == why
    w = _warn(client, "windows_lanes_account")
    assert len(w) == 1 and w[0]["machine"] == "slot-2" and w[0]["fix"] == why
    assert why in w[0]["text"]
    # a fresh standard check: shown, no warning
    _beat(svc, "animaluprising", {"slot-2": {
        "os": "windows", "lanes_check": {"user": "slotlanes", "verdict": "standard", "at": 5.0}}})
    r = _row(client)
    assert r["lanes_check"]["verdict"] == "standard" and not r.get("lanes_refused")
    # review fix: the page's pill shows "lanes account: standard"
    assert r["lanes_account"] == "standard"
    assert not _warn(client, "windows_lanes_account")
    # a standard check that ran out: the coordinator's words and the warning, not "standard"
    stale = ("slot-2: its lanes account slotlanes was last checked 2026-12-15 10:00; checked "
             "again when the slot is idle")
    _beat(svc, "animaluprising", {"slot-2": {
        "os": "windows", "lanes_check": {"user": "slotlanes", "verdict": "standard", "at": 5.0},
        "lanes_account": "last checked 2026-12-15 10:00", "lanes_refused": stale}})
    r = _row(client)
    assert r["lanes_account"] == "last checked 2026-12-15 10:00" and r["lanes_refused"] == stale
    assert _warn(client, "windows_lanes_account")[0]["fix"] == stale
    # no check at all (an older coordinator): no pill
    _beat(svc, "animaluprising", {"slot-2": {"os": "windows"}})
    assert "lanes_account" not in _row(client)
    # a Linux row never carries them
    _beat(svc, "animaluprising", {"slot-2": {"os": "linux", "lanes_refused": why,
                                             "lanes_check": {"user": "x", "verdict": "standard",
                                                             "at": 5.0}}})
    assert not {"lanes_check", "lanes_account", "lanes_refused"} & set(_row(client))
    assert not _warn(client, "windows_lanes_account")


# ------------------------------------------------------------------ code review fixes

def test_a_tunnels_old_copy_of_the_check_gives_way_to_a_newer_one():
    """Code review: a tunnel keeps the slot's settings (and so its check) from the
    coordinator's start; the upkeep's newer check counts, in either direction."""
    old = time.time() - SL.LANES_CHECK_MAX_AGE_S - 60
    s = _win(at=old)
    assert "was last checked" in SL.lanes_refusal(s)
    SL.remember_lanes_check("slot-w", _chk())
    assert SL.lanes_refusal(s) == ""
    # LanesRefused no more for the tunnel's argv either
    assert SL.lanes_slot(s)["host"] == LANES
    # a newer admin verdict wins over a fresh standard copy
    SL.remember_lanes_check("slot-w", _chk(verdict="admin: Administrators", at=time.time() + 5))
    assert SL.lanes_refusal(_win()) == ADMIN_WHY
    # an older one in this process never undoes the slot's newer copy
    SL._LANES_CHECKS.clear()
    SL.remember_lanes_check("slot-w", _chk(verdict="admin: Administrators", at=old))
    assert SL.lanes_refusal(_win(verdict="standard")) == ""


def _lane_world(tmp_path, monkeypatch, started):
    from foundry_coordinator import client_requests, lane_tunnel
    store = Store()
    c = SimpleNamespace(store=store, clock=time.time, state_dir=str(tmp_path), tracks=None,
                        log=lambda m: None)
    P = SimpleNamespace(id="crash", profile=_prof({"slot-w": dict(WIN, lanes=True)}))
    monkeypatch.setattr(lane_tunnel, "lane_slots", lambda prof: {
        sid: s for sid, s in SL.configured(prof).items()
        if s.get("lanes") is True and not SL.lanes_refusal({**s, "id": sid})})
    monkeypatch.setattr(lane_tunnel, "_BY_PROJECT", {"crash": {"slot-w": {}}} if started else {})
    return c, P, client_requests


def test_lanes_left_out_at_start_ask_for_a_restart_once_the_check_passes(tmp_path, monkeypatch):
    """Code review: lanes are built when the coordinator starts and a refused slot is left out;
    when its check passes the coordinator asks the Foundry Client for a restart (at its safe
    point), and only then."""
    c, P, CR = _lane_world(tmp_path, monkeypatch, started=False)
    # still refused: nothing asked
    SK._lanes_refusal_changed(c, P, "slot-w", NOT_YET)
    assert CR.pending(str(tmp_path), "restart_coordinator") == []
    SL.remember_lanes_check("slot-w", _chk())
    SK._lanes_refusal_changed(c, P, "slot-w", "")
    req = CR.pending(str(tmp_path), "restart_coordinator")
    assert len(req) == 1 and req[0]["project"] == "crash"
    assert "slot-w passed its check" in req[0]["reason"]
    assert ("slot_lanes_restart", {"slot": "slot-w", "text": req[0]["reason"]}) in c.store.events


def test_lanes_already_running_or_no_lanes_ask_for_no_restart(tmp_path, monkeypatch):
    c, P, CR = _lane_world(tmp_path, monkeypatch, started=True)
    SL.remember_lanes_check("slot-w", _chk())
    SK._lanes_refusal_changed(c, P, "slot-w", "")
    assert CR.pending(str(tmp_path), "restart_coordinator") == []      # its tunnel reconnects
    c, P, CR = _lane_world(tmp_path, monkeypatch, started=False)
    P.profile.raw["slots"]["slot-w"]["lanes"] = False
    SK._lanes_refusal_changed(c, P, "slot-w", "")
    assert CR.pending(str(tmp_path), "restart_coordinator") == []      # no lanes to start


def test_the_foundry_of_a_refused_windows_slot_is_read_as_its_admin(monkeypatch):
    """Code review: never through the lanes account (LanesRefused while it is refused), also
    for a slot whose settings clear foundry_host_dir."""
    seen = []
    monkeypatch.setattr(SK, "_run", lambda argv, *a, **k: (seen.append(argv) or (0, "abc1234\n0.181.351\n")))
    slot = {**_cfg(), "foundry_host_dir": ""}
    assert SL.lanes_refusal(slot)                  # not checked: refused
    got = SK.read_foundry(slot)
    assert got.get("version") == "0.181.351", got
    assert ADMIN in seen[0] and LANES not in seen[0]
    assert "C:/Foundry/studio-slot/foundry" in seen[0][-1]


def test_a_check_that_passes_asks_for_one_restart_and_a_restarted_coordinator_none(
        tmp_path, monkeypatch):
    """Check of the fixes: through the upkeep's round. The refusal's last text is kept in the
    store before the request, so the restarted coordinator (a new process: no in-memory copy,
    the same store) sends no second request and no second notice."""
    from foundry_coordinator import client_requests as CR, lane_tunnel
    c, P = _world({"slot-w": dict(WIN, lanes=True)})
    c.state_dir = str(tmp_path)
    monkeypatch.setattr(lane_tunnel, "lane_slots", lambda prof: {
        sid: s for sid, s in SL.configured(prof).items()
        if s.get("lanes") is True and not SL.lanes_refusal({**s, "id": sid})})
    monkeypatch.setattr(lane_tunnel, "_BY_PROJECT", {})        # left out at start
    seen = []
    _quiet(monkeypatch)
    # first round: the status read fails, the slot stays refused (a notice, no request)
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (255, "ssh: timed out"))], seen))
    _round(c, P)
    assert CR.pending(str(tmp_path), "restart_coordinator") == []
    notices = len(_notices(c))
    # the check passes: one request
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _status()))], seen))
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    _round(c, P)
    req = CR.pending(str(tmp_path), "restart_coordinator")
    assert len(req) == 1 and req[0]["count"] == 1
    # the restarted coordinator: same store, nothing in memory
    c2, _ = _world({})
    c2.store, c2.state_dir, c2.now = c.store, str(tmp_path), c.now + SK.CHECK_EVERY_S + 1
    _round(c2, P)
    req = CR.pending(str(tmp_path), "restart_coordinator")
    assert len(req) == 1 and req[0]["count"] == 1
    assert len(_notices(c2)) == notices
