"""v0.181.348 (D61): a Windows slot that changes users has its Studio account reset.

The coordinator's slot pool makes a fresh random password, stages it on the router (POST
/v1/foundry/control/studio-password), sends it to `foundry-slot reseed --signout` on standard
input (never a command line) and confirms it once the slot printed "studio password: set for
<account>". The password goes nowhere else: not into the reseed record, an event, an argv or
the box. A reset that is not confirmed is not counted as a sign-out (the next try resets it
again). After the reset the Studio account is signed out, so the relay not answering is the
owner's Remote Desktop sign-in, never an error; without a reset it stays a host error."""
import inspect
import json
import re
from types import SimpleNamespace

import pytest

from foundry_coordinator import control as C
from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slotkeep as SK
from tests.coordinator.test_windows_reseed_w3a_v346 import WIN, _c, _slot


@pytest.fixture(autouse=True)
def _lanes_checked(monkeypatch):
    """v0.181.351: the upkeep checked the slot's lanes account just now and read a standard
    account (tests/coordinator/test_windows_hardening_v351.py tests the check itself)."""
    from tests.coordinator.test_windows_hardening_v351 import standard_checks
    standard_checks(monkeypatch)
    # v0.181.354 (fix354): and read the slot's scripts as this release's (a reset is refused
    # on older or unread scripts: tests/coordinator/test_d62b_v354.py tests that refusal)
    monkeypatch.setattr(SP, "scripts_read", lambda c, P, sid: SK.WINDOWS_SCRIPTS_RELEASE)


class Router:
    """The router client: records each call (the test reads the password from it)."""

    def __init__(self, fail_stage=False, fail_confirm=0):
        self.calls, self.fail_stage, self.fail_confirm = [], fail_stage, fail_confirm

    def _req(self, method, path, body=None, timeout=None, **kw):
        self.calls.append((method, path, dict(body or {})))
        if body and body.get("confirm"):
            if self.fail_confirm:
                self.fail_confirm -= 1
                raise RuntimeError("HTTP 503 the router is down")
        elif self.fail_stage:
            raise RuntimeError("HTTP 503 locked the secret store is locked")
        return {"ok": True}, {}


def _bound(ans, stdin):
    """v0.181.354 (C-5): the slot's answer names the attempt the coordinator sent (line 2 of
    the reset's standard input) where the answer says {attempt}."""
    lines = (stdin or b"").decode("ascii").split("\n")
    rc, out = ans
    return rc, out.replace("{attempt}", lines[1] if len(lines) > 1 else "")


def _runner(answers, seen):
    def run(argv, timeout=60, stdout=None, stdin=None):
        seen.append((list(argv), timeout, stdin))
        text = " ".join(str(a) for a in argv)
        for key, ans in answers:
            if key in text:
                return _bound(ans, stdin)
        return 0, ""
    return run


RESET_OK = ("studio-reset: disabled slotstudio\nstudio password: set for slotstudio (attempt "
            "{attempt})\n"
            "studio-reset: signed out\nreseed: slotstudio signed out (its password reset, its "
            "Roblox sign-in removed)\nreseed: ok project=crash game=crash")
RELAY_DOWN = (1, "FAIL relay: the Studio account's Foundry Client does not answer (no relay)")


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    monkeypatch.setattr(SK, "keep_fresh", lambda slot, ws, br, since=0: {"ok": True, "detail": ""})
    monkeypatch.setattr(SP.time, "sleep", lambda s: None)


def _box(router, sid="abc123"):
    return {"acct": {"signout": True, "account": True, "roblox_user": 42, "owner": "son"},
            "router": router, "signin_id": sid,
            "scripts_release": SK.WINDOWS_SCRIPTS_RELEASE}    # v0.181.354 (fix354): the tick's


def test_the_password_is_staged_sent_on_stdin_and_confirmed(monkeypatch, quick):
    seen, router = [], Router()
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, RESET_OK)),
                                             ("foundry-slot doctor", RELAY_DOWN)], seen))
    box = _box(router)
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    stage, confirm = router.calls
    pw = stage[2]["password"]
    assert stage[1] == confirm[1] == "/v1/foundry/control/studio-password"
    assert {k: stage[2][k] for k in ("project", "slot", "signin_id")} == {
        "project": "crash", "slot": "slot-w", "signin_id": "abc123"}
    assert confirm[2] == {"project": "crash", "slot": "slot-w", "signin_id": "abc123",
                          "attempt": stage[2]["attempt"], "account": "slotstudio",
                          "confirm": True}
    assert "password" not in confirm[2]
    # the reset ran as the admin, the password on its standard input and nowhere in its argv
    argv, timeout, stdin = seen[0]
    assert argv[-1] == ("C:/Foundry/bin/foundry-slot reseed --slot slot-w --project crash --game "
                        "crash --signout") and argv[-2] == "slotadmin@10.0.0.7"
    # v0.181.354: the password, the attempt it was staged with, and "-" (no new slot key)
    assert stdin == f"{pw}\n{stage[2]['attempt']}\n-\n".encode()
    assert timeout == SP.STEP_TIMEOUT_S["reseed"] + 1500  # 10 min of it: an earlier reset
    assert all(pw not in " ".join(map(str, a)) for a, _, _ in seen)
    assert all(s is None for _, _, s in seen[1:])        # nothing else gets it
    # signed out; the relay not answering after the reset is the owner's Remote Desktop sign-in
    assert box["signed_out"] is True and "error" not in box
    assert "Remote Desktop to the slot as its Studio account" in box["signin"]
    assert pw not in json.dumps({k: v for k, v in box.items() if k != "router"})


def test_the_collected_record_keeps_no_password(monkeypatch, quick):
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = router = Router()
    seen, started = [], []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, RESET_OK)),
                                             ("foundry-slot doctor", RELAY_DOWN)], seen))
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    box = args[-1]
    assert box["router"] is router and box["signin_id"] == "abc123" and box["acct"]["signout"]
    fn(*args)
    SP.tick(c, P, start=lambda fn, args: None)
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    pw = router.calls[0][2]["password"]
    assert rec["state"] == "needs_signin" and rec["signed_out"] == "abc123" and not rec["signout"]
    dump = json.dumps(rec) + json.dumps(c.store.events) + json.dumps(c.store._meta)
    assert pw not in dump
    # the next try (the owner not signed in yet): no second reset, and still the sign-in
    started.clear()
    rec["ts"] = 0
    c.store._meta[SP.RESEED + "crash"] = json.dumps({"slot-w": {**rec, "ts": 0}})
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    assert args[-1].get("reset_done") is True     # the router client rides along, unused
    seen.clear()
    fn(*args)
    assert not any("--signout" in " ".join(a) for a, _, _ in seen) and len(router.calls) == 2
    assert "Remote Desktop" in args[-1]["signin"]


def test_a_locked_store_runs_no_reset(monkeypatch, quick):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([], seen))
    box = _box(Router(fail_stage=True))
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert not seen and "unlock Access → Secrets" in box["error"] and "signed_out" not in box


def test_a_password_the_router_never_confirmed_is_reset_again(monkeypatch, quick):
    seen, router = [], Router(fail_confirm=3)
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, RESET_OK))], seen))
    box = _box(router)
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert len(router.calls) == 4 and "did not confirm it" in box["error"]
    assert "signed_out" not in box and "pw_confirmed" not in box


def test_a_reset_that_failed_before_the_password_confirms_nothing(monkeypatch, quick):
    seen, router = [], Router()
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (
        1, "studio-reset: disabled slotstudio\nstudio-reset: FAIL 2 process(es) of slotstudio "
           "still run\nfoundry-slot: the Studio account slotstudio was not reset"))], seen))
    box = _box(router)
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert len(router.calls) == 1 and "was not reset" in box["error"]
    # set but failed later: confirmed (the account has it now), still not signed out
    router2 = Router()
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (
        1, "studio password: set for slotstudio (attempt {attempt})\nstudio-reset: FAIL "
           "icacls exited 5"))], seen))
    box = _box(router2)
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert router2.calls[1][2]["confirm"] is True and "signed_out" not in box
    assert "icacls exited 5" in box["error"]


def test_an_older_foundry_slot_says_to_run_the_installer(monkeypatch, quick):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (
        1, "foundry-slot: a Windows slot is not signed out by Foundry yet: a move to another "
           "user's project stays refused"))], seen))
    box = _box(Router())
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert "older than v0.181.348" in box["error"] and "signed_out" not in box


def test_another_account_signed_in_is_reset_again(monkeypatch, quick):
    # a later tick (the first reset long done, the hourly check found another Roblox account)
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = router = Router()
    SP.set_reseed(c.store, "crash", "slot-w", state="needs_signin", signin_id="abc123",
                  owner="son", roblox_user=42, account=True, signed_out="abc123", tries=0)
    seen = []

    def run(argv, timeout=60, stdout=None, stdin=None):
        seen.append((list(argv), timeout, stdin))
        text = " ".join(map(str, argv))
        if "reseed" in text:
            return _bound((0, RESET_OK), stdin)
        return 1, "ok relay: answers\nok studio: running\nok mcp: answers\nFAIL account: Studio is signed in as Roblox user 99, not 42"
    monkeypatch.setattr(SK, "_run", run)
    started = []
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    c.store._meta[SP.RESEED + "crash"] = json.dumps({"slot-w": {**rec, "ts": 0}})
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    box = args[-1]
    assert box["router"] is router and box["signin_id"] == "abc123"
    fn(*args)
    assert [c[2].get("confirm") for c in router.calls] == [None, True]      # one reset
    resets = [s for a, _, s in seen if "--signout" in " ".join(map(str, a))]
    assert len(resets) == 1 and resets[0] and box["signed_out"] is True
    assert "signed out again" in box["signin"] and "Remote Desktop" in box["signin"]
    # the same owner's sign-in again: the Studio account only (their lanes and copies stay)
    again = [a for a, _, _ in seen if "--signout" in " ".join(map(str, a))]
    assert "--studio-only" in " ".join(map(str, again[0]))


def test_new_passwords():
    seen = set()
    for _ in range(200):
        pw = SP.new_studio_password()
        assert re.match(r"^([A-Za-z0-9]{4}-){4}[A-Za-z0-9]{4}$", pw)
        assert not set(pw) & set("0O1lI")
        assert all(any(ch in cs for ch in pw) for cs in SP.PW_SETS)
        seen.add(pw)
    assert len(seen) == 200


def test_a_windows_slot_without_its_lanes_account_waits_for_the_installer():
    c, P = _c({**WIN, "lanes_user": "", "signin_id": "abc123", "roblox_user": 42,
               "signin_owner": "son"})
    SP.tick(c, P, start=lambda fn, args: pytest.fail("no reset without a lanes account"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "needs_signin" and "-StudioUser and -LanesUser" in rec["detail"]


def test_the_coordinator_declares_studio_reset():
    assert SP.STUDIO_RESET_FEATURE == "studio_reset"
    from foundry_router import slot_pool as RSP
    assert RSP.STUDIO_RESET_FEATURE == SP.STUDIO_RESET_FEATURE
    assert "SP.STUDIO_RESET_FEATURE" in inspect.getsource(C.ControlChannel._beat)


def test_slotkeep_run_passes_stdin(tmp_path):
    import sys
    rc, out = SK._run([sys.executable, "-c", "import sys; print(sys.stdin.readline().strip()[::-1])"],
                      timeout=60, stdin=b"abc\n")
    assert rc == 0 and out.strip() == "cba"
    rc, out = SK._run([sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"], timeout=60)
    assert rc == 0 and out.strip() == "''"                # no stdin: nothing to read


def test_once_the_owner_was_seen_signed_in_a_relay_failure_is_a_host_error(monkeypatch, quick):
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = Router()
    SP.set_reseed(c.store, "crash", "slot-w", state="needs_signin", signin_id="abc123",
                  owner="son", roblox_user=42, account=True, signed_out="abc123", tries=0)
    ok = (0, "ok relay: answers\nok studio: running\nok mcp: answers\nok account: 42")
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, "reseed: ok")),
                                             ("slot-checkout", (0, "SLOT-CHECKOUT abc OK")),
                                             ("foundry-slot doctor", ok)], []))

    def once():
        started = []
        rec = SP.reseeds(c.store, "crash")["slot-w"]
        c.store._meta[SP.RESEED + "crash"] = json.dumps({"slot-w": {**rec, "ts": 0}})
        SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
        fn, args = started[0]
        fn(*args)
        SP.tick(c, P, start=lambda fn, args: None)
        return args[-1]
    box = once()
    assert box.get("reset_done") is True and box.get("ok"), box
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "ready" and rec["signed_in"] == "abc123"
    # later the Studio account's client stops answering: an error, not the owner's sign-in
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, "reseed: ok")),
                                             ("foundry-slot doctor", RELAY_DOWN)], []))
    rec["state"] = "needs_signin"
    SP.set_reseed(c.store, "crash", "slot-w", state="needs_signin", account=True)
    box = once()
    assert "reset_done" not in box and "signin" not in box and "does not answer" in box["error"]


def test_a_lost_confirm_is_confirmed_before_the_next_password(monkeypatch, quick):
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = router = Router(fail_confirm=3)
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, RESET_OK))], []))
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    fn(*args)
    SP.tick(c, P, start=lambda fn, args: None)
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    first = router.calls[0][2]["attempt"]
    assert rec["state"] == "error" and rec["pw_unconfirmed"] == {"attempt": first,
                                                                 "account": "slotstudio"}
    assert router.calls[0][2]["password"] not in json.dumps(rec)
    # the next try: the lost one confirmed first, then a new password staged
    router.calls.clear()
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (3, "busy: a gate runs"))], []))
    c.store._meta[SP.RESEED + "crash"] = json.dumps({"slot-w": {**rec, "ts": 0}})
    started.clear()
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    assert args[-1]["pw_unconfirmed"]["attempt"] == first
    fn(*args)
    SP.tick(c, P, start=lambda fn, args: None)
    assert router.calls[0][2] == {"project": "crash", "slot": "slot-w", "signin_id": "abc123",
                                  "attempt": first, "account": "slotstudio", "confirm": True}
    assert "password" in router.calls[1][2] and router.calls[1][2]["attempt"] != first
    assert SP.reseeds(c.store, "crash")["slot-w"].get("pw_unconfirmed") is None


def test_the_hourly_check_on_a_windows_slot_names_remote_desktop():
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    rec = SP.account_failed(c, P, "slot-w", ["relay: no answer"], 42, "son")
    assert "Remote Desktop" in rec["detail"]


def _again(monkeypatch, c, P, answer):
    """A later tick: the hourly check found another Roblox account; the reset answers `answer`."""
    seen = []

    def run(argv, timeout=60, stdout=None, stdin=None):
        seen.append((list(argv), timeout, stdin))
        text = " ".join(map(str, argv))
        if "--signout" in text:
            from tests.coordinator.test_windows_studio_reset_d61_v348 import _bound
            return _bound(answer, stdin)
        if "reseed" in text:
            return 0, "reseed: ok project=crash game=crash"
        return 1, ("ok relay: answers\nok studio: running\nok mcp: answers\nFAIL account: "
                   "Studio is signed in as Roblox user 99, not 42")
    monkeypatch.setattr(SK, "_run", run)
    started = []
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    c.store._meta[SP.RESEED + "crash"] = json.dumps({"slot-w": {**rec, "ts": 0}})
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    fn(*args)
    SP.tick(c, P, start=lambda fn, args: None)
    return seen


def test_a_failed_reset_of_the_same_sign_in_is_tried_again_studio_only(monkeypatch, quick):
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = router = Router()
    SP.set_reseed(c.store, "crash", "slot-w", state="needs_signin", signin_id="abc123",
                  owner="son", roblox_user=42, account=True, signed_out="abc123", tries=0)
    _again(monkeypatch, c, P, (1, "studio-reset: disabled slotstudio\nstudio-reset: FAIL "
                                  "2 process(es) of slotstudio still run after its logoff"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "error" and rec["signout"] is True and rec["signout_mode"] == "studio"
    # the next reseed resets the Studio account again first (only it), before anything else
    router.calls.clear()
    seen = _again(monkeypatch, c, P, (0, RESET_OK))
    first = " ".join(map(str, seen[0][0]))
    assert "reseed" in first and "--signout --studio-only" in first and seen[0][2]
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert not rec.get("signout") and not rec.get("signout_mode")


def test_a_reset_of_the_same_sign_in_whose_confirm_was_lost_is_confirmed_next(monkeypatch, quick):
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = router = Router(fail_confirm=3)
    SP.set_reseed(c.store, "crash", "slot-w", state="needs_signin", signin_id="abc123",
                  owner="son", roblox_user=42, account=True, signed_out="abc123", tries=0)
    _again(monkeypatch, c, P, (0, RESET_OK))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    lost = rec["pw_unconfirmed"]
    assert lost and rec["signout_mode"] == "studio"
    # the next reseed, whatever it does, confirms the lost one first
    router.calls.clear()
    _again(monkeypatch, c, P, (3, "busy: a gate runs"))
    assert router.calls[0][2] == {"project": "crash", "slot": "slot-w", "signin_id": "abc123",
                                  "attempt": lost["attempt"], "account": "slotstudio",
                                  "confirm": True}


def test_a_reset_confirmed_whose_reseed_failed_later_is_signed_out_and_fails(monkeypatch, quick):
    """v0.181.354 (fix354, v0.181.353's rule again): a reset whose attempt-bound password line
    the router confirmed, followed by "reseed: <account> signed out", counts as done whatever
    the exit (the next try is a plain reseed whose account-setup -IfDue finishes the setup,
    never a second destructive reset); the reseed itself still fails with its error."""
    seen, router = [], Router()
    box = _box(router)
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (1, RESET_OK + "\nfoundry-slot: the settings pull failed"))], seen))
    SP._reseed_work(_slot(), "crash", "w", "b", box)
    assert box["pw_confirmed"] and box["signout_done"] is True and box["signed_out"] is True
    assert box["error"] == "foundry-slot reseed: rc 1: foundry-slot: the settings pull failed"
    # the record: signed out for this sign-in (no second reset), and the reseed failed
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    SP.set_reseed(c.store, "crash", "slot-w", state="reseeding", signin_id="abc123",
                  signout=True)
    SP._collect(c, P, "slot-w", box)
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "error" and rec["signed_out"] == "abc123" and not rec["signout"]
    assert "settings pull failed" in rec["detail"]


def test_a_reset_of_the_same_sign_in_whose_reseed_failed_later_is_not_reset_again(
        monkeypatch, quick):
    """v0.181.354 (fix354): the same rule for the Studio-only reset: counted as done (no second
    reset by the next try), and the reseed fails naming the later step's error."""
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = Router()
    SP.set_reseed(c.store, "crash", "slot-w", state="needs_signin", signin_id="abc123",
                  owner="son", roblox_user=42, account=True, signed_out="abc123", tries=0)
    _again(monkeypatch, c, P, (1, RESET_OK + "\nfoundry-slot: the settings pull failed"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert not rec.get("signout") and not rec.get("signout_mode")
    assert rec["state"] == "error" and rec["signed_out"] == "abc123"
    assert "Studio account was reset" in rec["detail"] and "settings pull failed" in rec["detail"]
    # a reset that stopped before its "signed out" line is still tried again (Studio only)
    SP.set_reseed(c.store, "crash", "slot-w", state="needs_signin", signout=False, tries=0)
    _again(monkeypatch, c, P, (1, "studio password: set for slotstudio (attempt {attempt})\n"
                                  "studio-reset: FAIL icacls exited 5"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["signout"] is True and rec["signout_mode"] == "studio" and rec["state"] == "error"


def test_no_new_password_over_one_whose_confirm_is_still_lost(monkeypatch, quick):
    seen, router = [], Router(fail_confirm=2)
    box = {**_box(router), "pw_unconfirmed": {"attempt": "a1b2c3d4e5f60718", "account": "slotstudio"}}
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", (0, RESET_OK))], seen))
    SP._reseed_work(_slot(), "crash", "w", "b", box)
    # the confirm failed: nothing staged, nothing reset, the lost one kept for the next try
    assert [c[2].get("confirm") for c in router.calls] == [True, True]   # main path, then signout
    assert not any("password" in c[2] for c in router.calls)
    assert not [a for a, _, _ in seen if "--signout" in " ".join(map(str, a))]
    assert box["pw_unconfirmed"]["attempt"] == "a1b2c3d4e5f60718" and box.get("error")


def test_a_lost_confirm_the_router_calls_stale_is_forgotten():
    class Stale(Router):
        def _req(self, method, path, body=None, timeout=None, **kw):
            self.calls.append((method, path, dict(body or {})))
            raise RuntimeError("POST /v1/foundry/control/studio-password: HTTP 409 stale no such staged password")
    box = {"router": Stale(), "signin_id": "abc123",
           "pw_unconfirmed": {"attempt": "a1b2c3d4", "account": "slotstudio"}}
    SP._confirm_lost(_slot(), "crash", box)
    assert box["pw_unconfirmed"] is None


def test_another_account_on_a_slot_without_a_router_sign_in_is_signed_out_by_hand(
        monkeypatch, quick):
    seen = []
    box = {"acct": {"account": True, "roblox_user": 42, "owner": "son"}}
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: ok project=crash game=crash")),
        ("foundry-slot doctor", (1, "ok relay: answers\nok studio: running\nFAIL account: "
                                    "Studio is signed in as Roblox user 99, not 42"))], seen))
    SP._reseed_work(_slot(), "crash", "w", "b", box)
    assert "by hand" in box["error"] and not box.get("resignout")
    assert not [a for a, _, _ in seen if "--signout" in " ".join(map(str, a))]
