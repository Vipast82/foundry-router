"""v0.181.354 (D62 part 2): the coordinator's side.

- Contract 1: on a change of user the router answers the slot's new key with the password's
  stage ("slot_key"). The full reset sends three lines on standard input (the password, the
  attempt id, the key or "-"; always "-" with --studio-only). After "reseed: slot key written"
  the coordinator posts the key confirm (3 tries); a lost confirm is kept as its attempt id
  (box/record "key_unconfirmed") and sent first by the next try; 409 stale and 404/409
  no_delivery count as done. The key goes nowhere else.
- Contract 2 (C-5): the password line counts only with this reset's attempt id; the reset counts
  as done (signed out) once the router confirmed that line and "reseed: <account> signed out"
  followed it (and "reseed: slot key written" when a key was sent), whatever the exit (fix354;
  tests/coordinator/test_windows_studio_reset_d61_v348.py too). No reset at all on a slot whose
  scripts the upkeep read as older than v0.181.354, or never read (fix354).
- Contract 3: the heartbeat declares "profile_reset".
- Contract 4: the upkeep runs `C:/Foundry/bin/foundry-slot lane-keys` as the admin on an idle
  remote Windows slot whose reseed record holds account-setup's warnings, with Lanes on and its
  lanes account checked standard, at most once an hour; "keys done" with no warning clears them.
- C-10: no fallback to the checkout's foundry-slot with standard input. C-13: a missing script
  only for exit 127 with the shell's "not found" naming it.
- A Windows slot never serves a project whose studio_sync is manual (D64): tracks create
  --slot, set-slot, slot fill and the slot pool's assigned refuse it (slots.sync_refusal), and
  the board, the Lead's view and the heartbeat say why.
Every command is captured (SK._run): nothing runs on a slot.
"""
import json
import re
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import control as C
from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slotkeep as SK
from foundry_coordinator import slots as SL
from foundry_coordinator.tracks.manager import TrackError
from tests.coordinator.test_control_bridge import env  # noqa: F401  (the heartbeat's channel)
from tests.coordinator.test_lane_track import world  # noqa: F401  (the lane fixture)
from tests.coordinator.test_windows_hardening_v351 import _chk, _fresh, _status  # noqa: F401
from tests.coordinator.test_windows_reseed_w3a_v346 import WIN, _c, _slot
from tests.coordinator.test_windows_studio_reset_d61_v348 import (  # noqa: F401
    RELAY_DOWN, RESET_OK, _bound, quick)
from tests.coordinator.test_windows_w4_v349 import _quiet, _round, _world

KEY = "k" * 20 + "_New-Slot-Key-0123456789"
KEY_OK = RESET_OK + "\nreseed: slot key written"
ADMIN = "slotadmin@10.0.0.7"
_REAL_SCRIPTS_READ = SP.scripts_read          # fix354: the autouse fixture stands it in


@pytest.fixture(autouse=True)
def _checked(monkeypatch):
    """The upkeep checked the lanes account just now: a standard account."""
    from tests.coordinator.test_windows_hardening_v351 import standard_checks
    standard_checks(monkeypatch)
    # fix354: and read the slot's scripts as this release's (the refusal is tested below)
    monkeypatch.setattr(SP, "scripts_read", lambda c, P, sid: SK.WINDOWS_SCRIPTS_RELEASE)


class Router:
    """The router client: the stage answers `key` (none: no key held); key confirms fail with
    `key_errors` first, one each."""

    def __init__(self, key=None, key_errors=(), pw_fail=0):
        self.calls, self.key, self.key_errors, self.pw_fail = [], key, list(key_errors), pw_fail

    def _req(self, method, path, body=None, timeout=None, **kw):
        body = dict(body or {})
        self.calls.append((method, path, body))
        if body.get("slot_key_confirm"):
            if self.key_errors:
                raise RuntimeError(self.key_errors.pop(0))
            return {"ok": True}, {}
        if body.get("confirm"):
            if self.pw_fail:
                self.pw_fail -= 1
                raise RuntimeError("HTTP 503 the router is down")
            return {"ok": True}, {}
        ans = {"ok": True}
        if self.key is not None:
            ans["slot_key"] = self.key
        return ans, {"cache-control": "no-store"}

    def kinds(self):
        return ["key" if b.get("slot_key_confirm") else "confirm" if b.get("confirm")
                else "stage" for _, _, b in self.calls]


def _runner(answers, seen):
    def run(argv, timeout=60, stdout=None, stdin=None):
        seen.append((list(argv), timeout, stdin))
        text = " ".join(str(a) for a in argv)
        for key, ans in answers:
            if key in text:
                return _bound(ans, stdin)
        return 0, ""
    return run


def _box(router, mode=None):
    acct = {"signout": True, "account": True, "roblox_user": 42, "owner": "son"}
    if mode:
        acct["signout_mode"] = mode
    return {"acct": acct, "router": router, "signin_id": "abc123",
            "scripts_release": SK.WINDOWS_SCRIPTS_RELEASE}      # fix354: the tick puts it there


def _one_try(monkeypatch, router, answer, c=None, P=None):
    """A tick that starts the reseed, the worker, and the tick that collects it."""
    if c is None:
        c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = router
    seen, started = [], []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", answer),
                                             ("foundry-slot doctor", RELAY_DOWN)], seen))
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    fn(*args)
    SP.tick(c, P, start=lambda fn, args: None)
    return c, P, args[-1], seen


# ------------------------------------------------------------------ contract 1: the slot key

def test_the_new_slot_key_goes_on_the_third_line_and_is_confirmed(monkeypatch, quick):
    router = Router(key=KEY)
    c, P, box, seen = _one_try(monkeypatch, router, (0, KEY_OK))
    assert router.kinds() == ["stage", "key", "confirm"]
    stage, keyc, pwc = (b for _, _, b in router.calls)
    att = stage["attempt"]
    assert re.fullmatch(r"[0-9a-f]{16}", att)
    resets = [(a, s) for a, _, s in seen if "--signout" in " ".join(map(str, a))]
    assert len(resets) == 1
    argv, stdin = resets[0]
    assert stdin == f"{stage['password']}\n{att}\n{KEY}\n".encode()
    assert "--studio-only" not in argv[-1]
    assert keyc == {"project": "crash", "slot": "slot-w", "signin_id": "abc123",
                    "attempt": att, "slot_key_confirm": True}
    assert pwc["confirm"] is True and pwc["attempt"] == att
    # the key goes nowhere else: no argv, no box, no record, no event, no heartbeat
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["signed_out"] == "abc123" and not rec.get("key_unconfirmed")
    kept = (json.dumps(rec) + json.dumps(c.store.events) + json.dumps(c.store._meta)
            + json.dumps({k: v for k, v in box.items() if k != "router"})
            + json.dumps(SP.status(c.store, {"crash": None})))
    assert KEY not in kept and stage["password"] not in kept
    assert all(KEY not in " ".join(map(str, a)) for a, _, _ in seen)
    assert all(s is None for a, _, s in seen if "--signout" not in " ".join(map(str, a)))


def test_no_key_held_sends_a_dash_and_confirms_no_key(monkeypatch, quick):
    router = Router(key=None)
    c, P, box, seen = _one_try(monkeypatch, router, (0, KEY_OK))   # even if a line says so
    stage = router.calls[0][2]
    stdin = next(s for a, _, s in seen if "--signout" in " ".join(map(str, a)))
    assert stdin == f"{stage['password']}\n{stage['attempt']}\n-\n".encode()
    assert router.kinds() == ["stage", "confirm"]


def test_a_key_the_slot_did_not_write_is_not_confirmed(monkeypatch, quick):
    router = Router(key=KEY)
    c, P, box, seen = _one_try(monkeypatch, router, (0, RESET_OK))
    assert router.kinds() == ["stage", "confirm"] and not box.get("key_unconfirmed")


def test_a_studio_only_reset_always_sends_a_dash(monkeypatch, quick):
    router = Router(key=KEY)
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, KEY_OK))], seen))
    box = _box(router, mode="studio")
    rc, out = SP._win_signout(_slot(), "crash", "crash", box, studio_only=True)
    stage = router.calls[0][2]
    argv, _, stdin = seen[0]
    assert "--studio-only" in argv[-1]
    assert stdin == f"{stage['password']}\n{stage['attempt']}\n-\n".encode()
    assert "key" not in router.kinds() and box["pw_confirmed"] is True


def test_a_key_in_a_form_the_slot_refuses_runs_no_reset(monkeypatch, quick):
    for bad in ("short", "has space " + "x" * 20, "x" * 201, 12345678901234567890123):
        seen = []
        monkeypatch.setattr(SK, "_run", _runner([], seen))
        box = _box(Router(key=bad))
        SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
        assert not seen and "slot key the slot would refuse" in box["error"]
        assert "signed_out" not in box and str(bad) not in box["error"]


def test_a_lost_key_confirm_is_kept_and_sent_first_next_time(monkeypatch, quick):
    router = Router(key=KEY, key_errors=["HTTP 503 down"] * 3)
    c, P, box, _ = _one_try(monkeypatch, router, (0, KEY_OK))
    att = router.calls[0][2]["attempt"]
    assert router.kinds() == ["stage", "key", "key", "key", "confirm"]
    assert box["key_unconfirmed"] == {"attempt": att}
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["key_unconfirmed"] == {"attempt": att} and KEY not in json.dumps(rec)
    # the password was confirmed and the slot signed out: the lost key confirm alone rides on
    assert rec["signed_out"] == "abc123"
    # a later reseed (Check again): the key confirm goes first, then it is forgotten
    router.calls.clear()
    SP.set_reseed(c.store, "crash", "slot-w", state="waiting", ts=0)
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (3, "busy: a gate runs"))],
                                            []))
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    # (the tick's own retry of the key confirm starts too, fix354: left unrun here)
    fn, args = next((f, a) for f, a in started if f is SP._reseed_work)
    assert args[-1]["key_unconfirmed"] == {"attempt": att}
    fn(*args)
    SP.tick(c, P, start=lambda fn, args: None)
    assert router.calls[0][2] == {"project": "crash", "slot": "slot-w", "signin_id": "abc123",
                                  "attempt": att, "slot_key_confirm": True}
    assert SP.reseeds(c.store, "crash")["slot-w"].get("key_unconfirmed") is None


@pytest.mark.parametrize("err", [
    "POST /v1/foundry/control/studio-password: HTTP 409 no_delivery no slot key is held",
    "POST /v1/foundry/control/studio-password: HTTP 404 no_delivery ",
    "POST /v1/foundry/control/studio-password: HTTP 409 stale another sign-in"])
def test_no_delivery_or_stale_counts_as_done(err, quick):
    router = Router(key_errors=[err])
    box = {**_box(router), "key_unconfirmed": {"attempt": "a1b2c3d4e5f60718"}}
    SP._confirm_lost(_slot(), "crash", box)
    assert box["key_unconfirmed"] is None and router.kinds() == ["key"]
    # any other answer keeps it
    router = Router(key_errors=["HTTP 500 boom"])
    box = {**_box(router), "key_unconfirmed": {"attempt": "a1b2c3d4e5f60718"}}
    SP._confirm_lost(_slot(), "crash", box)
    assert box["key_unconfirmed"] == {"attempt": "a1b2c3d4e5f60718"}


def test_a_lost_key_confirm_survives_a_new_move():
    assert "key_unconfirmed" in SP.ACCOUNT_KEYS


# ------------------------------------------------------------------ contract 2: bound to the attempt

def test_a_password_line_for_another_attempt_is_never_confirmed(monkeypatch, quick):
    seen = []
    other = RESET_OK.replace("{attempt}", "0123456789abcdef")
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, other))], seen))
    router = Router()
    box = _box(router)
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert router.kinds() == ["stage"] and "another attempt" in box["error"]
    assert "signed_out" not in box and "pw_confirmed" not in box


def test_a_reset_older_than_this_release_says_to_repair(monkeypatch, quick):
    seen = []
    old = RESET_OK.replace(" (attempt {attempt})", "")
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, old))], seen))
    router = Router()
    box = _box(router)
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert router.kinds() == ["stage"] and "older than v0.181.354" in box["error"]
    assert "install\\slot.ps1 -Repair" in box["error"] and "signed_out" not in box


FAILED_LATER = "\nfoundry-slot: slotstudio and slotlanes were not set up again (account-setup rc 1)"


@pytest.mark.parametrize("key,out,done", [
    # no key sent: the confirmed line, then "signed out" (a later step failed)
    (None, RESET_OK + FAILED_LATER, True),
    # a key sent and written, then a later step failed (the lanes key, -PlaceOnly)
    (KEY, KEY_OK + FAILED_LATER, True),
    # a key sent and never written: the reset runs again next time
    (KEY, RESET_OK + "\nfoundry-slot: the slot's new key was not written", False),
    # "signed out" only before this attempt's line, or naming another account: not done
    (None, "reseed: slotstudio signed out (x)\nstudio password: set for slotstudio (attempt "
           "{attempt})\nfoundry-slot: boom", False),
    (None, "studio password: set for slotstudio (attempt {attempt})\nreseed: other signed out "
           "(x)\nfoundry-slot: boom", False)])
def test_signed_out_counts_once_confirmed_whatever_the_exit(monkeypatch, quick, key, out, done):
    """fix354 (v0.181.353's rule again): rc 1 after a confirmed reset still counts it done, so
    the next try is a plain reseed (account-setup -IfDue finishes the setup), not a second
    destructive reset; the reseed itself fails with its own error."""
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (1, out))], seen))
    box = _box(Router(key=key))
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert box["pw_confirmed"] and box["error"].startswith("foundry-slot reseed: rc 1: ")
    assert bool(box.get("signed_out")) is done and box["signout_done"] is done
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    SP.set_reseed(c.store, "crash", "slot-w", state="reseeding", signin_id="abc123",
                  signout=True)
    SP._collect(c, P, "slot-w", box)
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "error" and bool(rec.get("signout")) is not done
    assert (rec.get("signed_out") == "abc123") is done


def test_the_next_try_after_a_counted_reset_is_a_plain_reseed(monkeypatch, quick):
    """fix354: the reset counted (rc 1 after it): the next tick reseeds without --signout and
    stages no new password."""
    router = Router()
    c, P, box, seen = _one_try(monkeypatch, router, (1, RESET_OK + FAILED_LATER))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "error" and rec["signed_out"] == "abc123" and not rec["signout"]
    router.calls.clear()
    c.store._meta[SP.RESEED + "crash"] = json.dumps({"slot-w": {**rec, "ts": 0}})   # due now
    c, P, box, seen = _one_try(monkeypatch, router, (0, "reseed: ok project=crash game=crash"),
                               c=c, P=P)
    resets = [a for a, _, _ in seen if "reseed" in " ".join(map(str, a))]
    assert resets and not any("--signout" in " ".join(map(str, a)) for a in resets)
    assert not router.calls


# ------------------------------------------------------------------ fix354: the slot's scripts

def _scripts_world(status):
    """A slot whose scripts the upkeep read as `status` (slotkeep keeps parse_status's answer
    in c._slotkeep[project][slot]["status"]; None: never read in this process)."""
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    if status is not None:
        c._slotkeep = {"crash": {"slot-w": {"status": SK.parse_status(status),
                                            "status_at": time.time()}}}
    return c, P


@pytest.mark.parametrize("status,words", [
    # (never read: the reset reads the status itself first, tests/coordinator/
    # test_fix354_movepath.py)
    ("studio: running since 1, version 0.650.0\nscripts: unknown",
     "the slot's scripts carry no release mark (older than v0.181.354), so the Studio account "
     "was not reset: run install\\slot.ps1 -Repair on it as its administrator, then Check again"),
    ("scripts: v0.181.353",
     "the slot's scripts are v0.181.353, older than v0.181.354 (their reset's answer names no "
     "attempt: its new password could never be confirmed), so the Studio account was not "
     "reset: run install\\slot.ps1 -Repair on it as its administrator, then Check again")])
def test_a_reset_on_older_or_unread_scripts_is_refused_before_anything(monkeypatch, quick,
                                                                       status, words):
    """fix354: an older slot's reset would set a password the router holds only as pending
    (its line names no attempt), and each retry would change it again: nothing is staged or
    run, and the reseed record (the Lead's view) names the fix. (fix354, C354-1: a refused
    reading is read again first, in case the owner ran -Repair since: the slot still answers
    the same here.)"""
    monkeypatch.setattr(SP, "scripts_read", _REAL_SCRIPTS_READ)
    router = Router(key=KEY)
    c, P = _scripts_world(status)
    P.foundry = router
    seen, started = [], []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, status)),
                                             ("foundry-slot reseed", (0, KEY_OK))], seen))
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    fn(*args)
    SP.tick(c, P, start=lambda fn, args: None)
    box = args[-1]
    assert not router.calls
    assert [a[-1] for a, _, _ in seen] == ["C:/Foundry/bin/foundry-slot status"]
    assert box["error"] == "foundry-slot reseed: rc 1: " + words
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "error" and rec["signout"] is True and not rec.get("signed_out")
    assert words in rec["detail"]
    assert [d for k, d in c.store.events if k == "slot_reseed_failed"]


@pytest.mark.parametrize("ver", ["0.181.354", "0.181.360", "0.182.0"])
def test_a_reset_on_this_releases_scripts_runs(monkeypatch, quick, ver):
    monkeypatch.setattr(SP, "scripts_read", _REAL_SCRIPTS_READ)
    router = Router(key=KEY)
    c, P = _scripts_world(f"scripts: v{ver}")
    c, P, box, seen = _one_try(monkeypatch, router, (0, KEY_OK), c=c, P=P)
    assert box["scripts_release"] == ver and router.kinds() == ["stage", "key", "confirm"]
    assert SP.reseeds(c.store, "crash")["slot-w"]["signed_out"] == "abc123"


def test_a_studio_only_reset_on_older_scripts_is_refused_too(monkeypatch, quick):
    """fix354: the same owner's reset again (another Roblox account found signed in; the move
    gate on the router covers only moves) is refused the same way, and tried again later."""
    monkeypatch.setattr(SP, "scripts_read", _REAL_SCRIPTS_READ)
    c, P = _scripts_world("scripts: v0.181.353")
    P.foundry = router = Router()
    SP.set_reseed(c.store, "crash", "slot-w", state="needs_signin", signin_id="abc123",
                  owner="son", roblox_user=42, account=True, signed_out="abc123", tries=0)
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    c.store._meta[SP.RESEED + "crash"] = json.dumps({"slot-w": {**rec, "ts": 0}})   # due now
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot status", (0, "scripts: v0.181.353")),      # read again (C354-1)
        ("foundry-slot reseed", (0, "reseed: ok project=crash game=crash")),
        ("foundry-slot doctor", (1, "ok relay: answers\nok studio: running\nok mcp: answers\n"
                                    "FAIL account: Studio is signed in as Roblox user 99, not "
                                    "42"))], seen))
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    fn(*args)
    SP.tick(c, P, start=lambda fn, args: None)
    assert not router.calls and not [a for a, _, _ in seen if "--signout" in " ".join(map(str, a))]
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "error" and rec["signout"] is True and rec["signout_mode"] == "studio"
    assert "could not be signed out: rc 1: the slot's scripts are v0.181.353" in rec["detail"]
    # straight through the reset as well: nothing staged, only the status read again (C354-1)
    status_only = ["C:/Foundry/bin/foundry-slot status"]
    seen.clear()
    box = {**_box(router, mode="studio"), "scripts_release": "0.181.353"}
    rc, out = SP._win_signout(_slot(), "crash", "crash", box, studio_only=True)
    assert rc == 1 and "install\\slot.ps1 -Repair" in out and not router.calls
    assert [a[-1] for a, _, _ in seen] == status_only
    # never read (fix354, C354-1): the reset reads `foundry-slot status` itself first
    seen.clear()
    box.pop("scripts_release")
    rc, out = SP._win_signout(_slot(), "crash", "crash", box, studio_only=True)
    assert rc == 1 and "the slot's scripts are v0.181.353" in out and not router.calls
    assert [a[-1] for a, _, _ in seen] == status_only and box["scripts_release"] == "0.181.353"


def test_scripts_read_reads_the_upkeeps_status():
    """fix354: the real reader (the autouse fixture stands SP.scripts_read in)."""
    assert _REAL_SCRIPTS_READ.__module__ == SP.__name__
    c, P = _scripts_world(None)
    assert _REAL_SCRIPTS_READ(c, P, "slot-w") is None
    c._slotkeep = {"crash": {"slot-w": {"disk": {"pct": 3}}}}            # status never read
    assert _REAL_SCRIPTS_READ(c, P, "slot-w") is None
    c._slotkeep["crash"]["slot-w"]["status"] = SK.parse_status("scripts: v0.181.354")
    assert _REAL_SCRIPTS_READ(c, P, "slot-w") == "0.181.354"
    c._slotkeep["crash"]["slot-w"]["status"] = {"scripts": "0.181.354; rm"}
    assert _REAL_SCRIPTS_READ(c, P, "slot-w") == ""
    assert _REAL_SCRIPTS_READ(c, P, "other") is None


# ------------------------------------------------------------------ contract 3: the feature

def test_the_heartbeat_declares_profile_reset(env):                       # noqa: F811
    assert SP.PROFILE_RESET_FEATURE == "profile_reset"
    feats = env["ch"]._beat()["features"]
    assert {"studio_reset", "profile_reset", "slot_signin"} <= set(feats)


# ------------------------------------------------------------------ C-10 and C-13

def test_no_fallback_to_the_checkouts_foundry_slot_with_standard_input(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("bash C:/Foundry/studio-slot/foundry/contrib/studio-slot/windows/foundry-slot",
         (0, "fallback ran")),
        ("C:/Foundry/bin/foundry-slot", (127, "bash: C:/Foundry/bin/foundry-slot: No such file "
                                              "or directory"))], seen))
    rc, out = SP._foundry_slot(_slot(), ["reseed", "--signout"], 60, stdin=b"pw\nab\n-\n")
    assert rc == 127 and len(seen) == 1 and "fallback" not in out
    assert "install\\slot.ps1" in SP._host_error(rc, out, _slot())
    # without standard input (status, doctor) the older slot's copy still answers
    seen.clear()
    assert SP._foundry_slot(_slot(), ["idle"], 60) == (0, "fallback ran") and len(seen) == 2


def test_a_missing_file_named_by_a_tool_is_not_a_missing_foundry_slot():
    win, lin = {"os": "windows"}, {"os": "linux"}
    tool = "lune: /home/x/.rokit/bin/lune: No such file or directory\nrojo: command not found"
    assert SP._host_error(1, tool, win).startswith("rc 1: ")
    assert SP._host_error(127, tool, win).startswith("rc 127: ")
    assert "install\\slot.ps1" in SP._host_error(
        127, "bash: C:/Foundry/bin/foundry-slot: No such file or directory", win)
    assert "setup-host.sh" in SP._host_error(127, "sh: 1: foundry-slot: not found", lin)
    # the checkout names its own script
    co = "bash: C:/Foundry/bin/slot-checkout: No such file or directory"
    assert SP._host_error(127, co, win, script=SL.checkout_cmd(win)) == (
        "the Windows slot has no slot-checkout: run install\\slot.ps1 on it again")
    assert "update its image" in SP._host_error(127, "slot-checkout: command not found", lin,
                                                script="slot-checkout")
    assert SP._host_error(127, co, win).startswith("rc 127: ")       # not foundry-slot's


def test_the_reseeds_checkout_error_names_its_script(monkeypatch, quick):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: ok")),
        ("slot-checkout", (127, "bash: C:/Foundry/bin/slot-checkout: No such file or directory")),
    ], seen))
    box = {}
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert box["error"] == ("slot-checkout: the Windows slot has no slot-checkout: run "
                            "install\\slot.ps1 on it again")


# ------------------------------------------------------------------ contract 4: lane-keys

def _keys_world(lanes=True, warnings=("no foundry_key_kilo.txt yet",), state="ready"):
    c, P = _world({"slot-w": {**WIN, "lanes": lanes}})
    SP.set_reseed(c.store, "crash", "slot-w", state=state, setup_warnings=list(warnings)
                  if warnings else None)
    return c, P


def _keys_runner(answer, seen):
    def run(argv, timeout=SK.CMD_TIMEOUT_S, stdout=None, stdin=None):
        seen.append((list(argv), timeout))
        text = " ".join(str(a) for a in argv)
        if "foundry-slot lane-keys" in text:
            return answer
        if "foundry-slot status" in text:
            return 0, _status()
        return 0, ""
    return run


def _key_runs(seen):
    return [(a, t) for a, t in seen if str(a[-1]).endswith("foundry-slot lane-keys")]


def test_the_upkeep_sets_the_lane_keys_again_and_clears_the_warnings(monkeypatch):
    c, P = _keys_world()
    seen = []
    monkeypatch.setattr(SK, "_run", _keys_runner(
        (0, "pulled\naccount-setup: keys done\nlane-keys: done"), seen))
    _quiet(monkeypatch)
    _round(c, P)
    runs = _key_runs(seen)
    assert len(runs) == 1
    argv, timeout = runs[0]
    assert argv[-2] == ADMIN and argv[-1] == "C:/Foundry/bin/foundry-slot lane-keys"
    assert timeout == 120
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert not rec.get("setup_warnings")
    assert "setup_warnings" not in SP.status(c.store, {"crash": None})["crash"]["slot-w"]
    ev = [d for k, d in c.store.events if k == "slot_lane_keys"]
    assert len(ev) == 1 and ev[0]["ok"] is True and ev[0]["warnings"] == []
    # cleared: never run again
    seen.clear()
    c.now = 1000.0 + 2 * SK.LANE_KEYS_EVERY_S
    _round(c, P)
    assert not _key_runs(seen)


def test_new_warnings_replace_the_old_set_with_one_notice(monkeypatch):
    c, P = _keys_world()
    seen = []
    out = (0, "account-setup: warning: no foundry_key_opencode.txt yet\x07\n"
              "account-setup: keys done\nlane-keys: done")
    monkeypatch.setattr(SK, "_run", _keys_runner(out, seen))
    _quiet(monkeypatch)
    _round(c, P)
    w = SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"]
    assert w == ["no foundry_key_opencode.txt yet"]
    notes = [d for k, d in c.store.events if k == "operator_notice"
             and d.get("kind") == "slot_setup_warning"]
    assert len(notes) == 1 and "lane keys were set again" in notes[0]["text"]
    assert "Lanes: on" in notes[0]["text"] and "install\\slot.ps1 -Repair" in notes[0]["text"]
    # within the hour: not again; after it: the same set again, no second notice
    seen.clear()
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert not _key_runs(seen)
    c.now = 1000.0 + SK.LANE_KEYS_EVERY_S + 1
    _round(c, P)
    assert len(_key_runs(seen)) == 1
    assert len([1 for k, d in c.store.events if k == "operator_notice"
                and d.get("kind") == "slot_setup_warning"]) == 1
    assert len([1 for k, d in c.store.events if k == "slot_lane_keys"]) == 2


def test_a_failed_lane_keys_keeps_the_warnings_and_waits_an_hour(monkeypatch):
    c, P = _keys_world()
    seen = []
    monkeypatch.setattr(SK, "_run", _keys_runner((1, "lane-keys: FAIL the settings pull"), seen))
    _quiet(monkeypatch)
    _round(c, P)
    assert SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"] == [
        "no foundry_key_kilo.txt yet"]
    ev = [d for k, d in c.store.events if k == "slot_lane_keys"]
    assert ev[0]["ok"] is False and ev[0]["rc"] == 1 and "settings pull" in ev[0]["text"]
    # keys done printed with a failing exit is no success either
    monkeypatch.setattr(SK, "_run", _keys_runner((3, "account-setup: keys done"), seen))
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len(_key_runs(seen)) == 1                                  # the hour holds
    c.now = 1000.0 + SK.LANE_KEYS_EVERY_S + 1
    _round(c, P)
    assert len(_key_runs(seen)) == 2
    assert SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"]


@pytest.mark.parametrize("case", ["lanes off", "no warnings", "busy", "refused", "linux",
                                  "reseeding"])
def test_lane_keys_runs_only_when_due(monkeypatch, case):
    c, P = _keys_world(lanes=case != "lanes off", warnings=() if case == "no warnings" else
                       ("no foundry_key_kilo.txt yet",),
                       state="reseeding" if case == "reseeding" else "ready")
    if case == "linux":
        P.profile.raw["slots"]["slot-w"] = {"container": "studio-slot", "host": "s@10.0.0.5",
                                            "lanes": True}
    if case == "refused":
        monkeypatch.setattr(SL, "lanes_check_of", lambda sid: {
            "user": "slotlanes", "verdict": "admin: Administrators", "at": time.time(),
            "host": ""})
    seen = []
    monkeypatch.setattr(SK, "_run", _keys_runner((0, "account-setup: keys done"), seen))
    _quiet(monkeypatch, idle=case != "busy")
    _round(c, P)
    assert not _key_runs(seen)


def test_slot_keep_lane_keys_by_hand(monkeypatch, capsys):
    from foundry_coordinator import cli
    c, P = _keys_world()
    seen = []
    monkeypatch.setattr(SK, "_run", _keys_runner(
        (0, "account-setup: warning: no foundry_key_kilo.txt yet\naccount-setup: keys done"),
        seen))
    _quiet(monkeypatch)
    c.projects = {"crash": P}
    a = SimpleNamespace(project="crash", kcmd="lane-keys", slot="slot-w", yes=False,
                        version="")
    assert cli._slot_keep_cmd(c, a) == 0
    out = capsys.readouterr().out
    assert "lane keys written again" in out and "warning: no foundry_key_kilo.txt yet" in out
    assert len(_key_runs(seen)) == 1
    # lanes off: not run
    P.profile.raw["slots"]["slot-w"]["lanes"] = False
    assert cli._slot_keep_cmd(c, a) == 2 and "Lanes: on" in capsys.readouterr().out
    assert len(_key_runs(seen)) == 1


# ------------------------------------------------------------------ studio_sync manual (D64)

MANUAL = "syncs Studio by hand ([roblox] studio_sync = manual)"


def _manual(P, mode="manual"):
    P.profile.raw.setdefault("roblox", {})["studio_sync"] = mode


def test_sync_refusal_names_why_and_the_fix():
    c, P = _c(dict(WIN))
    s = {**SL.configured(P.profile)["slot-w"], "id": "slot-w"}
    assert SL.sync_refusal(s, P.profile) == ""
    for mode in ("rojo", "mcp_push"):
        _manual(P, mode)
        assert SL.sync_refusal(s, P.profile) == ""
    _manual(P)
    why = SL.sync_refusal(s, P.profile)
    assert why.startswith("slot slot-w is a Windows slot and crash " + MANUAL)
    assert "refuses the script-edit tools" in why and "(D64)" in why
    assert "set studio_sync to rojo or mcp_push" in why
    assert SL.sync_refusal(s, P) == why                                # a project works too
    # a Linux slot is never refused
    assert SL.sync_refusal({"container": "studio-slot", "id": "x"}, P.profile) == ""


def test_tracks_refuse_a_windows_slot_of_a_manual_project(world):          # noqa: F811
    from foundry_coordinator import automation
    from tests.coordinator.test_windows_lanes_d60_v347 import _slot4
    c, P = world["c"], world["P"]
    _slot4(world, lanes_user="slotlanes")
    SL.remember_lanes_check("slot-4", _chk())
    automation.set_live(P, "remote_lanes", False)
    _manual(P)
    with pytest.raises(TrackError, match=re.escape(MANUAL)):
        c.tracks.create(P, "bound1", ["T1"], actor="victor", slot="slot-4")
    row = c.tracks.create(P, "bound2", ["T1"], actor="victor")
    with pytest.raises(TrackError, match="set studio_sync to rojo or mcp_push"):
        c.tracks.set_slot(P, row["name"], "slot-4", actor="victor")
    # remote lanes on: the lane path refuses it too
    automation.set_live(P, "remote_lanes", True)
    with pytest.raises(TrackError, match=re.escape(MANUAL)):
        c.tracks.create(P, "lane1", ["T1"], actor="victor", slot="slot-4")


def test_slot_fill_and_the_board_pass_over_it(world):                      # noqa: F811
    from foundry_coordinator import board, slotfill
    from tests.coordinator.test_windows_lanes_d60_v347 import _slot4
    c, P = world["c"], world["P"]
    _slot4(world, lanes_user="slotlanes")
    SL.remember_lanes_check("slot-4", _chk())
    assert slotfill._slot_for(c, P, ["slot-4"], "T1", {"needs": ["backend"]}) == "slot-4"
    _manual(P)
    assert slotfill._slot_for(c, P, ["slot-4"], "T1", {"needs": ["backend"]}) == ""
    assert "slot-4" not in slotfill.free_slots(c, P)
    seat = next(s for s in board.seats(c, P) if s.get("seat") == "slot-4")
    assert seat["why"].startswith("no lane is bound to it; it takes no track: slot slot-4 is a "
                                  "Windows slot") and seat["could_run"] == []
    assert MANUAL in seat["sync_refused"]
    row = SK.view(c, P)["slot-4"]
    assert MANUAL in row["sync_refused"]
    assert "takes no track: studio_sync is manual" in SK.words(row)
    # the heartbeat's slots block
    me = type("X", (), {"c": c, "store": c.store, "clock": c.clock})()
    tm = type("TM", (), {"status": lambda self, P: {"tracks": []},
                         "main_of": lambda self, P: P})()
    assert MANUAL in C.ControlChannel._track_status_of(me, tm, P)["slots"]["slot-4"][
        "sync_refused"]


def _action(kind="slot_assigned", **payload):
    return {"action_id": "a1", "kind": kind, "project_id": "crash",
            "payload": {"slot": "slot-w", **payload}}


def _channel(c):
    reports = []
    me = SimpleNamespace(c=c, _report=lambda a, st, detail, res=None: reports.append(
        (st, detail)) or (st, detail))
    return me, reports


def test_the_slot_pools_assigned_refuses_it(monkeypatch):
    c, P = _c(dict(WIN))
    _manual(P)
    me, reports = _channel(c)
    # Use anyway and a move with no sign-in: refused, nothing recorded
    C.ControlChannel._slot_action(me, _action(accept=True), "victor")
    C.ControlChannel._slot_action(me, _action(reseed=True), "victor")
    assert [st for st, _ in reports] == ["rejected", "rejected"]
    assert all(MANUAL in d for _, d in reports)
    assert "slot-w" not in SP.reseeds(c.store, "crash")
    assert [d["slot"] for k, d in c.store.events if k == "slot_sync_refused"] == ["slot-w"] * 2
    # a move to another user still signs the old owner out; the answer says it takes no track
    reports.clear()
    C.ControlChannel._slot_action(me, _action(reseed=True, signin_id="abc123", owner="son",
                                              roblox_user=42), "victor")
    st, detail = reports[0]
    assert st == "applied" and "it takes no track" in detail
    assert SP.reseeds(c.store, "crash")["slot-w"]["signout"] is True
    # rojo: as before
    _manual(P, "rojo")
    reports.clear()
    C.ControlChannel._slot_action(me, _action(reseed=True), "victor")
    assert reports[0][0] == "applied" and "takes no track" not in reports[0][1]


# ------------------------------------------------------------------ the router's refusals (C-9)

class Refusing(Router):
    def __init__(self, err):
        super().__init__()
        self.err = err

    def _req(self, method, path, body=None, timeout=None, **kw):
        self.calls.append((method, path, dict(body or {})))
        raise self.err


@pytest.mark.parametrize("err,words", [
    (RuntimeError("POST /v1/foundry/control/studio-password: HTTP 403 forbidden not this key"),
     "403 forbidden"),
    (RuntimeError("POST /v1/foundry/control/studio-password: HTTP 409 not_due no reset due"),
     "409 not_due")])
def test_a_stage_the_router_refuses_runs_no_reset(monkeypatch, quick, err, words):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([], seen))
    box = _box(Refusing(err))
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert not seen and words in box["error"] and "was not reset" in box["error"]
    assert "signed_out" not in box and "pw_confirmed" not in box


def test_a_denied_key_confirm_code_is_read_too():
    from foundry_coordinator.adapters.foundry import FoundryDenied
    assert SP._key_done(FoundryDenied("slot", "no_delivery", "none held", None))
    assert SP._key_done(FoundryDenied("slot", "stale", "another sign-in", None))
    assert not SP._key_done(FoundryDenied("slot", "forbidden", "no", None))
    assert not SP._key_done(RuntimeError("HTTP 503 down"))


def test_the_reset_posts_with_the_heartbeats_client(monkeypatch, quick):
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = Router()                       # the project's own client
    beat = Router(key=KEY)                     # the one the control channel heart-beats with
    c.control_foundry = beat
    started = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, KEY_OK)),
                                             ("foundry-slot doctor", RELAY_DOWN)], []))
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    assert args[-1]["router"] is beat
    fn(*args)
    assert beat.kinds() == ["stage", "key", "confirm"] and not P.foundry.calls
    # the control channel names its client on the coordinator
    me = SimpleNamespace(projects={"crash": SimpleNamespace(foundry=beat)}, store=c.store)
    ch = C.ControlChannel(me)
    assert me.control_foundry is ch.foundry is beat


# ------------------------------------------------------------------ fix round 1 (fix354)

GIT_WARN = ("slotlanes's git did not trust C:/Foundry/* (exit 1: a broken .gitconfig of "
            "slotlanes, or Task Scheduler cannot run as it): its checkouts fail until it is fixed")
KEY_WARN = ("no foundry_key_kilo.txt in C:\\Foundry\\studio-slot\\admin-secrets yet (press Lanes: "
            "on for the slot on Access -> Machines): the lanes account's client has no "
            "FOUNDRY_KEY_KILO")


def test_only_the_missing_key_warnings_make_lane_keys_due(monkeypatch):
    """Fix 1: a setup warning lane-keys cannot fix (git's trust) never runs it."""
    assert SP.key_warnings([GIT_WARN, KEY_WARN, "no foundry_key_opencode.txt yet", 3]) == [
        KEY_WARN, "no foundry_key_opencode.txt yet"]
    c, P = _keys_world(warnings=(GIT_WARN,))
    seen = []
    monkeypatch.setattr(SK, "_run", _keys_runner((0, "account-setup: keys done"), seen))
    _quiet(monkeypatch)
    _round(c, P)
    assert not _key_runs(seen)
    assert SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"] == [GIT_WARN]


def test_lane_keys_clears_only_its_own_warnings(monkeypatch):
    """Fix 1: "keys done" with no key warning takes the key warnings away; git's stays (and
    then never runs lane-keys again). A warning of lane-keys that is not a key's (a server
    password written again) goes to the event only."""
    c, P = _keys_world(warnings=(KEY_WARN, GIT_WARN))
    seen = []
    pwnote = ("KILO_SERVER_PASSWORD in C:\\Foundry\\secrets\\lane\\client-secrets.json was "
              "missing or not a password: a new one is written")
    monkeypatch.setattr(SK, "_run", _keys_runner(
        (0, f"account-setup: warning: {pwnote}\naccount-setup: keys done\nlane-keys: done"),
        seen))
    _quiet(monkeypatch)
    _round(c, P)
    assert len(_key_runs(seen)) == 1
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["setup_warnings"] == [GIT_WARN]
    assert SP.status(c.store, {"crash": None})["crash"]["slot-w"]["setup_warnings"] == [GIT_WARN]
    ev = [d for k, d in c.store.events if k == "slot_lane_keys"]
    assert len(ev) == 1 and ev[0]["ok"] is True and ev[0]["warnings"] == [pwnote[:200]]
    assert "key warnings cleared" in ev[0]["text"] and "still standing" in ev[0]["text"]
    assert not [d for k, d in c.store.events if k == "operator_notice"
                and d.get("kind") == "slot_setup_warning"]
    # git's warning alone: never due again
    seen.clear()
    c.now = 1000.0 + 2 * SK.LANE_KEYS_EVERY_S
    _round(c, P)
    assert not _key_runs(seen)


def test_a_key_still_missing_keeps_the_other_warnings(monkeypatch):
    c, P = _keys_world(warnings=(KEY_WARN, GIT_WARN))
    seen = []
    monkeypatch.setattr(SK, "_run", _keys_runner(
        (0, f"account-setup: warning: {KEY_WARN}\naccount-setup: keys done"), seen))
    _quiet(monkeypatch)
    _round(c, P)
    w = SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"]
    assert sorted(w) == sorted([GIT_WARN, KEY_WARN[:200]])
    # the same set (the key warning cut to 200 by the reader): one notice for the change only
    notes = [d for k, d in c.store.events if k == "operator_notice"
             and d.get("kind") == "slot_setup_warning"]
    assert len(notes) <= 1
    c.now = 1000.0 + SK.LANE_KEYS_EVERY_S + 1
    _round(c, P)
    assert len(_key_runs(seen)) == 2
    assert len([d for k, d in c.store.events if k == "operator_notice"
                and d.get("kind") == "slot_setup_warning"]) == len(notes)


PLACE_WARN = ("the slot's router settings (C:/Users/a/.config/foundry-slot/slot.env) name no "
              "place yet: slotstudio's Studio reopen and Studio gates stay off")


def _place_out(warn=True, place="no place", setup="account-setup: done"):
    return (RESET_OK + "\n" + setup
            + (f"\naccount-setup: place warning: {PLACE_WARN}\x07" if warn else "")
            + f"\naccount-setup: studio place written for slotstudio ({place})")


def _reseed_collect(monkeypatch, c, P, out):
    """One reseed of the slot (no sign-in) and its collect, through the worker."""
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, out))], []))
    box = {}
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    SP.set_reseed(c.store, "crash", "slot-w", state="reseeding")
    SP._collect(c, P, "slot-w", box)
    return box


def test_a_place_warning_is_its_own_and_reaches_the_lead_once(monkeypatch, quick):
    """Fix 2: -PlaceOnly's "account-setup: place warning:" is kept as place_warning (never in
    setup_warnings), with an event and a notice when its text changes; a place write without
    one clears it."""
    c, P, box, _ = _one_try(monkeypatch, Router(), (0, _place_out()))
    assert box["place_warning"] == PLACE_WARN and "setup_warnings" not in box
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["place_warning"] == PLACE_WARN and not rec.get("setup_warnings")
    assert SP.status(c.store, {"crash": None})["crash"]["slot-w"]["place_warning"] == PLACE_WARN
    ev = [d for k, d in c.store.events if k == "slot_place_warning"]
    assert ev == [{"slot": "slot-w", "warning": PLACE_WARN}]
    notes = [d for k, d in c.store.events if k == "operator_notice"
             and d.get("kind") == "slot_place_warning"]
    assert len(notes) == 1
    t = notes[0]["text"]
    assert "the Studio account's place could not be set from crash's settings" in t
    assert "the Studio reopen will be refused" in t
    assert "set the slot's place in the project's Roblox settings, then reseed" in t
    assert not [d for k, d in c.store.events if k == "operator_notice"
                and d.get("kind") == "slot_setup_warning"]
    # the same text again: no new event or notice
    _reseed_collect(monkeypatch, c, P, _place_out())
    assert len([1 for k, d in c.store.events if k == "slot_place_warning"]) == 1
    assert len([1 for k, d in c.store.events if k == "operator_notice"
                and d.get("kind") == "slot_place_warning"]) == 1
    # a reseed with no place write (an older slot, or the setup failed first): kept
    _reseed_collect(monkeypatch, c, P, RESET_OK)
    assert SP.reseeds(c.store, "crash")["slot-w"]["place_warning"] == PLACE_WARN
    # a place write without a warning clears it
    box = _reseed_collect(monkeypatch, c, P, _place_out(warn=False, place="place 333"))
    assert box.get("place_clean") is True
    assert not SP.reseeds(c.store, "crash")["slot-w"].get("place_warning")
    assert "place_warning" not in SP.status(c.store, {"crash": None})["crash"]["slot-w"]
    # a new text later: a new event and notice
    _reseed_collect(monkeypatch, c, P, _place_out())
    assert len([1 for k, d in c.store.events if k == "slot_place_warning"]) == 2


def test_a_place_warning_never_touches_the_setup_warnings(monkeypatch, quick):
    c, P = _c(dict(WIN))
    SP.set_reseed(c.store, "crash", "slot-w", setup_warnings=[KEY_WARN])
    _reseed_collect(monkeypatch, c, P, _place_out(setup="account-setup: nothing due"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["setup_warnings"] == [KEY_WARN] and rec["place_warning"] == PLACE_WARN
    # a done setup with a place warning is still a clean setup
    _reseed_collect(monkeypatch, c, P, _place_out())
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert not rec.get("setup_warnings") and rec["place_warning"] == PLACE_WARN


def test_a_slot_given_back_is_taken_even_by_a_manual_project(monkeypatch):
    """Fix 3: the router's _give_back after a move that did not finish sends a plain
    slot_assigned (no reseed): the slot was the project's already, never refused."""
    c, P = _c(dict(WIN))
    _manual(P)
    me, reports = _channel(c)
    C.ControlChannel._slot_action(me, _action(**{"from": "other"}), "victor")
    assert reports[0][0] == "applied" and "slot-w is now crash's" in reports[0][1]
    assert not [d for k, d in c.store.events if k == "slot_sync_refused"]
    # Use anyway, a move without a sign-in and Check again without one stay refused
    for kw in ({"accept": True}, {"reseed": True}, {"retry": True}):
        reports.clear()
        C.ControlChannel._slot_action(me, _action(**kw), "victor")
        assert reports[0][0] == "rejected" and MANUAL in reports[0][1]


class KeyTrouble(Router):
    """The stage answers slot_key_missing or slot_key_withheld (fix354, the router side)."""

    def __init__(self, **extra):
        super().__init__()
        self.extra = extra

    def _req(self, method, path, body=None, timeout=None, **kw):
        ans = super()._req(method, path, body, timeout, **kw)
        if not (body or {}).get("confirm") and not (body or {}).get("slot_key_confirm"):
            return {**ans[0], **self.extra}, ans[1]
        return ans


@pytest.mark.parametrize("extra,words", [
    ({"slot_key_missing": "the delivery could not be stored\x07"},
     "the slot's new key was lost at the move (the delivery could not be stored): make a new "
     "code for the slot on Access → Machines and run install\\slot.ps1 on it again, then Check "
     "again"),
    ({"slot_key_withheld": "http"},
     "the router sends the slot's new key only over https: use the router's https address for "
     "this coordinator, or allow http on Access → Secrets, then Check again")])
def test_a_key_the_router_could_not_send_stops_before_the_reset(monkeypatch, quick, extra,
                                                                 words):
    """Fix 4: nothing is disabled or wiped; the Lead reads why in the reseed record."""
    router = KeyTrouble(**extra)
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = router
    seen, started = [], []
    monkeypatch.setattr(SK, "_run", _runner([], seen))
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    fn(*args)
    SP.tick(c, P, start=lambda fn, args: None)
    assert not seen and router.kinds() == ["stage"]
    box = args[-1]
    assert box["error"] == "foundry-slot reseed: rc 1: " + words
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "error" and words in rec["detail"] and rec["signout"] is True
    assert "signed_out" not in box and not rec.get("signed_out")
    # a Studio-only reset (the same owner: the key stays) is not stopped by it
    seen.clear()
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, RESET_OK))], seen))
    box = _box(KeyTrouble(**extra), mode="studio")
    rc, out = SP._win_signout(_slot(), "crash", "crash", box, studio_only=True)
    assert rc == 0 and len(seen) == 1 and box["pw_confirmed"] is True


@pytest.mark.parametrize("err", [
    None,
    "POST /v1/foundry/control/studio-password: HTTP 409 stale another sign-in",
    "POST /v1/foundry/control/studio-password: HTTP 409 no_delivery no slot key is held"])
def test_the_tick_sends_a_lost_key_confirm_again(monkeypatch, err):
    """Fix 5: a key confirm lost after a reseed that ended (rc 0, the slot ready) is sent from
    the slot pool's tick, not only by the next reseed; stale and no_delivery count as done."""
    c, P = _c(dict(WIN))
    P.foundry = router = Router(key_errors=[err] if err else [])
    SP.set_reseed(c.store, "crash", "slot-w", state="ready", signin_id="abc123",
                  signed_out="abc123", key_unconfirmed={"attempt": "a1b2c3d4e5f60718"})
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append(fn) or fn(*args))
    assert started == [SP._key_retry_work]                    # no reseed of a ready slot
    assert router.calls[0][2] == {"project": "crash", "slot": "slot-w", "signin_id": "abc123",
                                  "attempt": "a1b2c3d4e5f60718", "slot_key_confirm": True}
    assert SP.reseeds(c.store, "crash")["slot-w"].get("key_unconfirmed") is None
    assert [d for k, d in c.store.events if k == "slot_key_confirmed"] == [{"slot": "slot-w"}]
    SP.tick(c, P, start=lambda fn, args: started.append(fn) or fn(*args))
    assert len(router.calls) == 1                              # done: not sent again


def test_a_failed_tick_retry_is_sent_once_a_tick_and_waits_for_its_worker(monkeypatch):
    c, P = _c(dict(WIN))
    beat = Router(key_errors=["HTTP 503 down", "HTTP 503 down"])
    c.control_foundry = beat                                   # the heartbeat's client (C-9)
    P.foundry = Router()
    SP.set_reseed(c.store, "crash", "slot-w", state="ready", signin_id="abc123",
                  key_unconfirmed={"attempt": "a1b2c3d4e5f60718"})
    run = lambda fn, args: fn(*args)                           # noqa: E731
    SP.tick(c, P, start=run)
    SP.tick(c, P, start=run)
    assert beat.kinds() == ["key", "key"] and not P.foundry.calls
    assert SP.reseeds(c.store, "crash")["slot-w"]["key_unconfirmed"] == {
        "attempt": "a1b2c3d4e5f60718"}
    # a worker still sending: no second one; its answer is read by a later tick
    held = []
    SP.tick(c, P, start=lambda fn, args: held.append((fn, args)))
    SP.tick(c, P, start=lambda fn, args: held.append((fn, args)))
    assert len(held) == 1
    held[0][0](*held[0][1])
    SP.tick(c, P, start=run)
    assert SP.reseeds(c.store, "crash")["slot-w"].get("key_unconfirmed") is None
    assert beat.kinds() == ["key"] * 3
    # no sign-in id in the record: nothing to confirm against, nothing sent
    SP.set_reseed(c.store, "crash", "slot-w", signin_id=None,
                  key_unconfirmed={"attempt": "0011223344556677"})
    SP.tick(c, P, start=run)
    assert beat.kinds() == ["key"] * 3
