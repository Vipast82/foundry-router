"""v0.181.354, fix round 1 of the move path (finecomb MOVE_PATH_354.md).

- C354-1: after a move the slot sits under the new project in a reseed state the upkeep skips,
  so this coordinator never read its scripts. The reset (slot_pool._win_signout) now reads
  `foundry-slot status` itself, as the admin, with the upkeep's command, timeout and parser,
  when the scripts were never read or were last read as refused (the owner may have run
  -Repair since), keeps the read where the upkeep keeps its own (scripts_read sees it), then
  applies the same rule. A failed read refuses naming its error; the next try reads again.
- C354-6: a lane-keys answer is applied only while the reseed record still names its run's id
  (lane_keys_req); one that finished after a reseed's setup, a move or a by-hand run only
  writes its event.
- R354-4: studio-reset's own "studio-reset: warning: ..." lines (foundry-slot forwards them)
  join setup_warnings as "studio-reset: ...", with the same notice rules: a later clean setup
  clears them, lane-keys never does.
Every command is captured (SK._run): nothing runs on a slot.
"""
import json
import re
from types import SimpleNamespace

import pytest

from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slotkeep as SK
from tests.coordinator.test_d62b_v354 import (GIT_WARN, KEY, KEY_OK, KEY_WARN, Router,
                                              _key_runs, _keys_runner, _keys_world, _runner)
from tests.coordinator.test_windows_hardening_v351 import _fresh  # noqa: F401
from tests.coordinator.test_windows_reseed_w3a_v346 import WIN, _c, _slot
from tests.coordinator.test_windows_studio_reset_d61_v348 import (  # noqa: F401
    RELAY_DOWN, RESET_OK, quick)
from tests.coordinator.test_windows_w4_v349 import _quiet, _round

ADMIN = "slotadmin@10.0.0.7"
STATUS_CMD = "C:/Foundry/bin/foundry-slot status"
STATUS_OK = ("slot-w (Windows): Foundry 0.181.354, serves old (old)\n"
             "lanes-account: slotlanes standard\n"
             "studio: running since 2026-12-17T02:26:18Z, version 0.704.0.7040123\n"
             "scripts: v0.181.354\nidle\n")
SIGNIN = {"signin_id": "abc123", "owner": "son", "roblox_user": 42}


@pytest.fixture(autouse=True)
def _checked(monkeypatch):
    """The lanes account checked standard just now; the slot's scripts are read for real
    (SP.scripts_read is not stood in here)."""
    from tests.coordinator.test_windows_hardening_v351 import standard_checks
    standard_checks(monkeypatch)


def _moved(monkeypatch, answers, key=KEY):
    """The router moved the slot here for son (Assign to): the new project's record, nothing
    read by this coordinator's upkeep for it."""
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = router = Router(key=key)
    SP.assigned(c, P, "slot-w", "victor", from_project="old", reseed=True, signin=dict(SIGNIN))
    seen = []
    monkeypatch.setattr(SK, "_run", _runner(answers, seen))
    return c, P, router, seen


def _try(c, P):
    """One reseed try: the tick that starts it, the worker, the tick that collects it."""
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = next((f, a) for f, a in started if f is SP._reseed_work)
    fn(*args)
    SP.tick(c, P, start=lambda fn, args: None)
    return args[-1]


def _cmds(seen):
    return [a[-1] for a, _, _ in seen]


def _due_now(c):
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    c.store._meta[SP.RESEED + "crash"] = json.dumps({"slot-w": {**rec, "ts": 0}})


# ------------------------------------------------------------------ C354-1: the move's first reseed

def test_a_slot_moved_here_reads_its_scripts_then_resets(monkeypatch, quick):
    c, P, router, seen = _moved(monkeypatch, [("foundry-slot status", (0, STATUS_OK)),
                                              ("foundry-slot reseed", (0, KEY_OK)),
                                              ("foundry-slot doctor", RELAY_DOWN)])
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "waiting" and rec["signout"] is True
    assert SP.scripts_read(c, P, "slot-w") is None                # never read here
    box = _try(c, P)
    # the status first, as the admin, with the upkeep's command and timeout, no standard input
    argv, timeout, stdin = seen[0]
    assert argv[-2] == ADMIN and argv[-1] == STATUS_CMD
    assert timeout == SK.STATUS_TIMEOUT_S and stdin is None
    # then the reset, which reaches the router and the slot
    assert "--signout" in _cmds(seen)[1] and len(seen) == 3        # status, reset, doctor
    assert router.kinds() == ["stage", "key", "confirm"]
    assert box["scripts_release"] == "0.181.354"
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["signed_out"] == "abc123" and not rec["signout"]
    assert rec["state"] == "needs_signin"                          # the owner signs in next
    # kept where the upkeep keeps its reads: scripts_read (and the board) see it next time
    kept = c._slotkeep["crash"]["slot-w"]
    assert kept["status"]["scripts"] == "0.181.354" and "lanes_check" not in kept["status"]
    assert kept["status"]["studio_version"] == "0.704.0.7040123" and kept["status_at"] > 0
    assert SP.scripts_read(c, P, "slot-w") == "0.181.354"
    # nothing of the key or the password in what is kept
    assert KEY not in json.dumps(kept) + json.dumps(rec)


def test_scripts_already_read_at_this_release_are_not_read_again(monkeypatch, quick):
    c, P, router, seen = _moved(monkeypatch, [("foundry-slot reseed", (0, KEY_OK)),
                                              ("foundry-slot doctor", RELAY_DOWN)])
    c._slotkeep = {"crash": {"slot-w": {"status": SK.parse_status(STATUS_OK), "status_at": 1.0}}}
    _try(c, P)
    assert STATUS_CMD not in _cmds(seen) and router.kinds() == ["stage", "key", "confirm"]


def test_older_scripts_read_by_the_reset_are_refused_before_staging(monkeypatch, quick):
    older = STATUS_OK.replace("scripts: v0.181.354", "scripts: v0.181.353")
    c, P, router, seen = _moved(monkeypatch, [("foundry-slot status", (0, older)),
                                              ("foundry-slot reseed", (0, KEY_OK))])
    box = _try(c, P)
    assert not router.calls and _cmds(seen) == [STATUS_CMD]       # nothing staged or run
    words = ("the slot's scripts are v0.181.353, older than v0.181.354 (their reset's answer "
             "names no attempt: its new password could never be confirmed), so the Studio "
             "account was not reset: run install\\slot.ps1 -Repair on it as its administrator, "
             "then Check again")
    assert box["error"] == "foundry-slot reseed: rc 1: " + words
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "error" and rec["signout"] is True and words in rec["detail"]
    assert not rec.get("signed_out")
    assert SP.scripts_read(c, P, "slot-w") == "0.181.353"           # kept
    # the owner ran -Repair, then Check again: read again (the upkeep skips the slot), reset
    seen.clear()
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, STATUS_OK)),
                                             ("foundry-slot reseed", (0, KEY_OK)),
                                             ("foundry-slot doctor", RELAY_DOWN)], seen))
    SP.assigned(c, P, "slot-w", "victor", retry=True)
    _try(c, P)
    assert _cmds(seen)[0] == STATUS_CMD and "--signout" in _cmds(seen)[1]
    assert router.kinds() == ["stage", "key", "confirm"]
    assert SP.scripts_read(c, P, "slot-w") == "0.181.354"
    assert SP.reseeds(c.store, "crash")["slot-w"]["signed_out"] == "abc123"


def test_scripts_without_a_release_mark_are_refused(monkeypatch, quick):
    unmarked = STATUS_OK.replace("scripts: v0.181.354", "scripts: unknown")
    c, P, router, seen = _moved(monkeypatch, [("foundry-slot status", (0, unmarked))])
    box = _try(c, P)
    assert not router.calls and _cmds(seen) == [STATUS_CMD]
    assert "the slot's scripts carry no release mark" in box["error"]
    assert "install\\slot.ps1 -Repair" in box["error"]
    assert SP.scripts_read(c, P, "slot-w") == ""


def test_a_failed_read_refuses_naming_its_error_and_the_next_try_reads_again(monkeypatch,
                                                                              quick):
    c, P, router, seen = _moved(monkeypatch, [
        ("foundry-slot status", (255, "ssh: connect to host 10.0.0.7 port 22: Connection "
                                      "timed out\r\n"))])
    box = _try(c, P)
    assert not router.calls and _cmds(seen) == [STATUS_CMD]
    words = ("the slot's scripts release could not be read (foundry-slot status as its "
             "administrator: ssh: connect to host 10.0.0.7 port 22: Connection timed out), so "
             "the Studio account was not reset: the next try reads it again")
    assert box["error"] == "foundry-slot reseed: rc 1: " + words
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "error" and words in rec["detail"] and rec["signout"] is True
    assert SP.scripts_read(c, P, "slot-w") is None                # nothing kept
    assert "status_read" not in box
    # the next try (after the error's wait) reads again and resets
    seen.clear()
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, STATUS_OK)),
                                             ("foundry-slot reseed", (0, KEY_OK)),
                                             ("foundry-slot doctor", RELAY_DOWN)], seen))
    _due_now(c)
    _try(c, P)
    assert _cmds(seen)[0] == STATUS_CMD and router.kinds() == ["stage", "key", "confirm"]
    assert SP.reseeds(c.store, "crash")["slot-w"]["signed_out"] == "abc123"


def test_the_upkeep_never_reads_a_moved_slot_while_it_waits(monkeypatch):
    """Why the reset reads it: the upkeep skips a slot in a reseed state (unless its lanes check
    is due), so without the reset's own read the move would wait for the lanes check to age."""
    from tests.coordinator.test_windows_w4_v349 import _world
    c, P = _world({"slot-w": dict(WIN)})
    SP.assigned(c, P, "slot-w", "victor", from_project="old", reseed=True, signin=dict(SIGNIN))
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, STATUS_OK))], seen))
    _quiet(monkeypatch)
    _round(c, P)
    assert STATUS_CMD not in _cmds(seen) and SP.scripts_read(c, P, "slot-w") is None


def test_the_read_is_kept_even_when_the_record_moved_on():
    """keep_status runs before _collect's own check (a slot released meanwhile)."""
    c, P = _c(dict(WIN))
    sts = SK.parse_status(STATUS_OK)
    sts.pop("lanes_check", None)
    assert SP._collect(c, P, "slot-w", {"status_read": sts, "error": "x"}) == []
    assert SP.scripts_read(c, P, "slot-w") == "0.181.354"


# ------------------------------------------------------------------ C354-6: stale lane-keys answers

def _held_lane_keys(monkeypatch, c, P, answer=(0, "account-setup: keys done\nlane-keys: done")):
    """An upkeep round that starts lane-keys and holds its worker (not run yet)."""
    seen = []
    monkeypatch.setattr(SK, "_run", _keys_runner(answer, seen))
    _quiet(monkeypatch)
    held = []
    SK.tick(c, P, start=lambda fn, args: held.append((fn, args)))
    assert len(held) == 1
    return held[0], seen


def _finish(c, P, held):
    fn, args = held
    fn(*args)
    SK.tick(c, P, start=lambda fn, args: None)        # collected


def test_a_matching_answer_is_applied_and_clears_its_id(monkeypatch):
    c, P = _keys_world(warnings=(KEY_WARN,))
    held, seen = _held_lane_keys(monkeypatch, c, P)
    req = SP.reseeds(c.store, "crash")["slot-w"]["lane_keys_req"]
    assert re.fullmatch(r"[0-9a-f]{16}", req)
    assert held[1][1]["lane_keys_req"] == req
    _finish(c, P, held)
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert not rec.get("setup_warnings") and not rec.get("lane_keys_req")
    ev = [d for k, d in c.store.events if k == "slot_lane_keys"]
    assert len(ev) == 1 and ev[0]["ok"] is True and "stale" not in ev[0]
    assert "lane_keys_req" not in SP.status(c.store, {"crash": None})["crash"]["slot-w"]


def test_an_answer_after_a_reseeds_setup_is_not_applied(monkeypatch):
    c, P = _keys_world(warnings=(KEY_WARN,))
    held, _ = _held_lane_keys(monkeypatch, c, P)
    # a reseed ends meanwhile: its setup warned with a new set (its notice is the only one)
    SP.set_reseed(c.store, "crash", "slot-w", state="reseeding")
    SP._collect(c, P, "slot-w", {"ok": True, "setup_warnings": [KEY_WARN, GIT_WARN]})
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "ready" and not rec.get("lane_keys_req")
    _finish(c, P, held)
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["setup_warnings"] == [KEY_WARN, GIT_WARN]          # the reseed's, untouched
    ev = [d for k, d in c.store.events if k == "slot_lane_keys"]
    assert len(ev) == 1 and ev[0]["stale"] is True and ev[0]["ok"] is True
    assert "not applied" in ev[0]["text"]
    notes = [d for k, d in c.store.events if k == "operator_notice"
             and d.get("kind") == "slot_setup_warning"]
    assert len(notes) == 1 and "setting them up again warned" in notes[0]["text"]


def test_an_answer_after_a_move_is_not_applied_to_the_new_record(monkeypatch):
    c, P = _keys_world(warnings=(KEY_WARN,))
    held, _ = _held_lane_keys(monkeypatch, c, P)
    SP.assigned(c, P, "slot-w", "victor", from_project="old", reseed=True, signin=dict(SIGNIN))
    # the move's reseed ended with its own missing key
    SP.set_reseed(c.store, "crash", "slot-w", state="ready", setup_warnings=[KEY_WARN])
    _finish(c, P, held)
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["setup_warnings"] == [KEY_WARN] and rec["signin_id"] == "abc123"
    ev = [d for k, d in c.store.events if k == "slot_lane_keys"]
    assert len(ev) == 1 and ev[0]["stale"] is True


def test_a_failed_stale_answer_only_writes_its_event(monkeypatch):
    c, P = _keys_world(warnings=(KEY_WARN,))
    held, _ = _held_lane_keys(monkeypatch, c, P, answer=(1, "lane-keys: FAIL the pull"))
    SP.set_reseed(c.store, "crash", "slot-w", lane_keys_req="0011223344556677")   # a later run
    _finish(c, P, held)
    assert SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"] == [KEY_WARN]
    ev = [d for k, d in c.store.events if k == "slot_lane_keys"]
    assert ev[0]["stale"] is True and ev[0]["ok"] is False and ev[0]["rc"] == 1


def test_a_by_hand_run_makes_the_upkeeps_run_stale(monkeypatch, capsys):
    from foundry_coordinator import cli
    c, P = _keys_world(warnings=(KEY_WARN,))
    held, seen = _held_lane_keys(monkeypatch, c, P)
    c.projects = {"crash": P}
    a = SimpleNamespace(project="crash", kcmd="lane-keys", slot="slot-w", yes=False, version="")
    assert cli._slot_keep_cmd(c, a) == 0
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert not rec.get("setup_warnings") and not rec.get("lane_keys_req")
    # a key warning comes back from a later setup; then the upkeep's older run answers
    SP.set_reseed(c.store, "crash", "slot-w", setup_warnings=[KEY_WARN])
    _finish(c, P, held)
    assert SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"] == [KEY_WARN]
    ev = [d for k, d in c.store.events if k == "slot_lane_keys"]
    assert [bool(d.get("stale")) for d in ev] == [False, True]
    assert len(_key_runs(seen)) == 2


# ------------------------------------------------------------------ R354-4: studio-reset's warnings

STORE_W = ("could not remove the Store app Microsoft.Foo_1.0_x64__abc for slotstudio (Access is "
           "denied)")
PROFILE_W = ("Windows could not remove slotlanes's profile entry (Generic failure): its keys are "
             "removed here")
FRESH_W = (KEY_OK + f"\nstudio-reset: warning: {STORE_W}\x07"
           f"\nstudio-reset: warning: {PROFILE_W}"
           "\nstudio-reset: profiles reset for slotstudio and slotlanes"
           "\naccount-setup: done\nreseed: slotstudio and slotlanes set up again (fresh profiles)")


def _plain_reseed(monkeypatch, c, P, out):
    """One reseed of the slot (no sign-in) through the worker, and its collect."""
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, out))], []))
    box = {}
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    SP.set_reseed(c.store, "crash", "slot-w", state="reseeding")
    SP._collect(c, P, "slot-w", box)
    return box


def test_the_resets_warnings_reach_the_record_and_the_lead(monkeypatch, quick):
    c, P, router, seen = _moved(monkeypatch, [("foundry-slot status", (0, STATUS_OK)),
                                              ("foundry-slot reseed", (0, FRESH_W)),
                                              ("foundry-slot doctor", RELAY_DOWN)])
    box = _try(c, P)
    want = ["studio-reset: " + STORE_W, "studio-reset: " + PROFILE_W]
    assert box["setup_warnings"] == want and "setup_clean" not in box
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["setup_warnings"] == want
    assert SP.status(c.store, {"crash": None})["crash"]["slot-w"]["setup_warnings"] == want
    ev = [d for k, d in c.store.events if k == "slot_setup_warning"]
    assert ev == [{"slot": "slot-w", "warnings": want}]
    notes = [d for k, d in c.store.events if k == "operator_notice"
             and d.get("kind") == "slot_setup_warning"]
    assert len(notes) == 1
    t = notes[0]["text"]
    assert "the reset or setting them up again warned" in t and STORE_W in t
    assert "Studio account was reset again" not in t                 # fix354 F2: a full reset
    assert "A studio-reset warning names what the reset could not remove" in t
    assert all("\x07" not in w for w in rec["setup_warnings"])
    # the same set again: an event, no second notice
    SP.set_reseed(c.store, "crash", "slot-w", state="reseeding")
    SP._collect(c, P, "slot-w", {"setup_warnings": want, "error": "x"})
    assert len([1 for k, d in c.store.events if k == "operator_notice"
                and d.get("kind") == "slot_setup_warning"]) == 1


def test_account_setups_and_the_resets_warnings_together(monkeypatch, quick):
    out = (RESET_OK + "".join(f"\nstudio-reset: warning: app {i} stays" for i in range(7))
           + "\naccount-setup: warning: no foundry_key_kilo.txt yet"
           + "\nstudio-reset: warning:    "                        # empty: dropped
           + "\naccount-setup: done")
    c, P = _c(dict(WIN))
    box = _plain_reseed(monkeypatch, c, P, out)
    assert box["setup_warnings"] == (["no foundry_key_kilo.txt yet"]
                                     + [f"studio-reset: app {i} stays" for i in range(5)])
    assert "setup_clean" not in box                     # "done" with warnings is no clean setup
    # lines of other programs that only mention it do not count
    box = _plain_reseed(monkeypatch, c, P, "reseed: ok\nlanes: studio-reset: warning: x\n"
                                           "account-setup: done")
    assert "setup_warnings" not in box and box["setup_clean"] is True


def test_a_later_clean_setup_clears_the_resets_warnings(monkeypatch, quick):
    c, P = _c(dict(WIN))
    SP.set_reseed(c.store, "crash", "slot-w", setup_warnings=["studio-reset: " + STORE_W])
    _plain_reseed(monkeypatch, c, P, "reseed: ok\naccount-setup: nothing due")
    assert SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"] == ["studio-reset: " + STORE_W]
    _plain_reseed(monkeypatch, c, P, "reseed: ok\naccount-setup: done")
    assert not SP.reseeds(c.store, "crash")["slot-w"].get("setup_warnings")


def test_lane_keys_never_clears_the_resets_warnings(monkeypatch):
    reset_w = "studio-reset: " + STORE_W
    c, P = _keys_world(warnings=(KEY_WARN, reset_w))
    seen = []
    monkeypatch.setattr(SK, "_run", _keys_runner(
        (0, "account-setup: keys done\nlane-keys: done"), seen))
    _quiet(monkeypatch)
    _round(c, P)
    assert len(_key_runs(seen)) == 1
    assert SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"] == [reset_w]
    # the reset's warning alone never makes lane-keys due
    seen.clear()
    c.now = 1000.0 + 2 * SK.LANE_KEYS_EVERY_S
    _round(c, P)
    assert not _key_runs(seen)
    assert SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"] == [reset_w]


def test_a_studio_only_resets_warnings_reach_the_record(monkeypatch, quick):
    """The same owner's reset again (another Roblox account found signed in): its reset's
    warnings join the record's too."""
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("--studio-only", (0, RESET_OK + f"\nstudio-reset: warning: {STORE_W}")),
        ("foundry-slot reseed", (0, "reseed: ok project=crash game=crash")),
        ("foundry-slot doctor", (1, "ok relay: answers\nok studio: running\nok mcp: answers\n"
                                    "FAIL account: Studio is signed in as Roblox user 99, not "
                                    "42"))], seen))
    box = {"acct": {"account": True, "roblox_user": 42, "owner": "son"}, "router": Router(),
           "signin_id": "abc123", "scripts_release": SK.WINDOWS_SCRIPTS_RELEASE}
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert box["signed_out"] is True and box.get("signin")
    assert box["setup_warnings"] == ["studio-reset: " + STORE_W]
    c, P = _c(dict(WIN))
    SP.set_reseed(c.store, "crash", "slot-w", state="reseeding", signin_id="abc123")
    SP._collect(c, P, "slot-w", box)
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["setup_warnings"] == ["studio-reset: " + STORE_W]
    assert rec["state"] == "needs_signin"
    # fix354 F2: a -StudioOnly reset gives no account a fresh profile: the notice says so
    notes = [d for k, d in c.store.events if k == "operator_notice"
             and d.get("kind") == "slot_setup_warning"]
    assert len(notes) == 1
    assert notes[0]["text"].startswith(
        "Slot slot-w's Studio account was reset again for crash (same owner), and the reset "
        "warned: studio-reset: " + STORE_W)
    assert "fresh profiles" not in notes[0]["text"]


# ------------------------------------------------------------------ fix354 F2: the notice's wording

def _setup_notes(c):
    return [d["text"] for k, d in c.store.events if k == "operator_notice"
            and d.get("kind") == "slot_setup_warning"]


def _studio_signout(monkeypatch, out):
    """A reseed that resets the Studio account only (signout_mode studio: the same owner's
    sign-in again), through the worker, and its collect."""
    monkeypatch.setattr(SK, "_run", _runner([("--studio-only", (0, out))], []))
    box = {"acct": {"signout": True, "signout_mode": "studio", "owner": "son"},
           "router": Router(), "signin_id": "abc123",
           "scripts_release": SK.WINDOWS_SCRIPTS_RELEASE}
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    c, P = _c(dict(WIN))
    SP.set_reseed(c.store, "crash", "slot-w", state="reseeding", signin_id="abc123")
    SP._collect(c, P, "slot-w", box)
    return c, box


def test_a_studio_mode_signouts_reset_warnings_say_the_studio_account_was_reset(monkeypatch,
                                                                                 quick):
    c, box = _studio_signout(monkeypatch, RESET_OK + f"\nstudio-reset: warning: {STORE_W}"
                                          "\naccount-setup: nothing due")
    assert box["signed_out"] is True and box["setup_studio_only"] is True
    assert SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"] == ["studio-reset: " + STORE_W]
    notes = _setup_notes(c)
    assert len(notes) == 1
    assert notes[0].startswith("Slot slot-w's Studio account was reset again for crash (same "
                               "owner), and the reset warned: studio-reset: " + STORE_W)
    assert "fresh profiles" not in notes[0]


def test_an_account_setup_warning_beside_a_studio_reset_keeps_the_setup_wording(monkeypatch,
                                                                                quick):
    """A setup still due (an earlier change of user's) ran in the same reseed and warned: that
    is the fresh profiles' setup, so the notice keeps its wording."""
    c, box = _studio_signout(monkeypatch, RESET_OK + f"\nstudio-reset: warning: {STORE_W}"
                                          "\naccount-setup: warning: no foundry_key_kilo.txt yet"
                                          "\naccount-setup: done")
    assert box["setup_studio_only"] is False
    notes = _setup_notes(c)
    assert len(notes) == 1
    assert notes[0].startswith("Slot slot-w's accounts got fresh profiles for crash, and the "
                               "reset or setting them up again warned: ")
    assert "Studio account was reset again" not in notes[0]


def test_a_full_resets_warnings_then_a_studio_only_ones_keep_the_fresh_profiles_wording(
        monkeypatch, quick):
    """One reseed: a change of user's reset warned, then the same owner's Studio-only reset
    warned too. Not every warning is the Studio-only reset's, so the fresh profiles' wording."""
    box = {}
    SP._setup_lines(box, f"studio-reset: warning: {PROFILE_W}\naccount-setup: done")
    assert box["setup_studio_only"] is False
    SP._setup_lines(box, f"studio-reset: warning: {STORE_W}", reset_only=True)
    assert box["setup_studio_only"] is False
    c, P = _c(dict(WIN))
    SP.set_reseed(c.store, "crash", "slot-w", state="reseeding")
    SP._collect(c, P, "slot-w", box)
    notes = _setup_notes(c)
    assert len(notes) == 1 and notes[0].startswith(
        "Slot slot-w's accounts got fresh profiles for crash, and the reset or setting them up "
        "again warned: ")
    # the other order: the Studio-only reset's warnings first, then account-setup's
    box = {}
    SP._setup_lines(box, f"studio-reset: warning: {STORE_W}", reset_only=True)
    assert box["setup_studio_only"] is True
    SP._setup_lines(box, "account-setup: warning: no foundry_key_kilo.txt yet")
    assert box["setup_studio_only"] is False


# ------------------------------------------------------------------ fix354 F3: the None wording

def test_the_scripts_refusal_for_an_unread_release_names_the_read_not_the_upkeep():
    """_win_signout reads the scripts itself (C354-1), so the upkeep is no longer what a refusal
    for an unread release waits for."""
    why = SP._scripts_refusal(None)
    assert "could not be read" in why and "the Studio account was not reset" in why
    assert "the next try reads it again" in why
    assert "upkeep" not in why and "never read" not in why
    assert SP._scripts_refusal(SK.WINDOWS_SCRIPTS_RELEASE) == ""


def test_the_reset_never_refuses_with_the_unread_wording(monkeypatch, quick):
    """Through the reset: a failed read refuses with that read's own error, never the unread
    wording (which no caller reaches now)."""
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (1, "ssh: timed out"))],
                                            seen))
    box = {"router": Router(), "signin_id": "abc123"}               # never read here
    rc, out = SP._win_signout(_slot(), "crash", "crash", box, studio_only=True)
    assert rc == 1 and "could not be read (foundry-slot status as its administrator" in out
    assert out != SP._scripts_refusal(None)
    assert _cmds(seen) == [STATUS_CMD]
