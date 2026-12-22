"""v0.181.353 (D62 part 1): a Windows slot's change of user gives both accounts fresh profiles.

The slot does it (studio-reset.ps1 and account-setup.ps1, tested in tests/test_windows_profile_
reset_d62_v353.py and tests/client/test_account_setup_d62_v353.py). The coordinator keeps it in
the reseed record and an event, from the reseed's own line, also when a later step fails; a
Studio-only reset of the same owner (no profiles) records nothing."""
import json

from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slotkeep as SK
from tests.coordinator.test_windows_reseed_w3a_v346 import WIN, _c
from tests.coordinator.test_windows_studio_reset_d61_v348 import (  # noqa: F401
    RELAY_DOWN, RESET_OK, Router, _lanes_checked, _runner, quick)

FRESH = RESET_OK + ("\nstudio-reset: profiles reset for slotstudio and slotlanes"
                    "\naccount-setup: done\nreseed: slotstudio and slotlanes set up again "
                    "(fresh profiles)")


def _run_once(monkeypatch, out, doctor=RELAY_DOWN):
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    P.foundry = Router()
    seen, started = [], []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot reseed", out),
                                             ("foundry-slot doctor", doctor)], seen))
    SP.tick(c, P, start=lambda fn, args: started.append((fn, args)))
    fn, args = started[0]
    fn(*args)
    SP.tick(c, P, start=lambda fn, args: None)
    return c, args[-1], P.foundry


def test_the_reseed_record_keeps_the_profile_reset(monkeypatch, quick):
    c, box, router = _run_once(monkeypatch, (0, FRESH))
    assert box["profiles_reset"] == {"studio": "slotstudio", "lanes": "slotlanes"}
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["profiles_reset"]["studio"] == "slotstudio"
    assert rec["profiles_reset"]["lanes"] == "slotlanes" and rec["profiles_reset"]["at"] > 0
    ev = [d for k, d in c.store.events if k == "slot_profiles_reset"]
    assert ev and ev[0]["slot"] == "slot-w" and ev[0]["lanes"] == "slotlanes"
    # no password anywhere in what is kept
    pw = router.calls[0][2]["password"]
    assert pw not in json.dumps(rec) + json.dumps(c.store.events)


def test_a_later_failure_still_records_it(monkeypatch, quick):
    """The reseed set both accounts up again, the owner signed in, and a later step failed (the
    push to the slot's game mirror): the record still says the profiles were reset."""
    monkeypatch.setattr(SK, "keep_fresh",
                        lambda slot, ws, br, since=0: {"ok": False, "detail": "the push failed (exit 128)"})
    c, box, _ = _run_once(monkeypatch, (0, FRESH), doctor=(0, "ok account: signed in as 42"))
    assert box.get("error") and box["profiles_reset"]["lanes"] == "slotlanes"
    assert SP.reseeds(c.store, "crash")["slot-w"]["profiles_reset"]["studio"] == "slotstudio"


def test_account_setup_warnings_reach_the_record_and_an_event(monkeypatch, quick):
    out = (0, FRESH.replace("account-setup: done", "account-setup: warning: no foundry_key_kilo"
                            ".txt yet: press Lanes: on, then run install\\slot.ps1 again\x07\n"
                            "account-setup: done"))
    c, box, _ = _run_once(monkeypatch, out)
    w = SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"]
    assert len(w) == 1 and w[0].startswith("no foundry_key_kilo.txt yet") and "\x07" not in w[0]
    ev = [d for k, d in c.store.events if k == "slot_setup_warning"]
    assert ev and ev[0]["warnings"] == w
    notes = [d for k, d in c.store.events if k == "operator_notice"
             and d.get("kind") == "slot_setup_warning"]
    assert len(notes) == 1 and "Lanes: on" in notes[0]["text"]
    hb = SP.status(c.store, {"crash": None})["crash"]["slot-w"]
    assert hb["setup_warnings"] == w and hb["profiles_reset"]["lanes"] == "slotlanes"
    assert "install\\slot.ps1 -Repair" in notes[0]["text"]


def test_a_later_clean_setup_clears_the_warnings(monkeypatch, quick):
    """Code review: the warnings were kept after a setup that had none (the heartbeat and the
    Lead kept a stale line); a clean setup clears them, a reseed with nothing due keeps them."""
    c, P = _c({**WIN, "signin_id": "abc123", "roblox_user": 42, "signin_owner": "son"})
    SP.set_reseed(c.store, "crash", "slot-w", setup_warnings=["no foundry_key_kilo.txt yet"])
    box = {"setup_clean": True}
    SP.set_reseed(c.store, "crash", "slot-w", state="reseeding")
    SP._collect(c, P, "slot-w", {**box, "error": "x"})
    assert not SP.reseeds(c.store, "crash")["slot-w"].get("setup_warnings")
    assert "setup_warnings" not in SP.status(c.store, {"crash": None})["crash"]["slot-w"]
    # nothing due (no "done" line): the warnings stay
    SP.set_reseed(c.store, "crash", "slot-w", setup_warnings=["w"], state="reseeding")
    SP._collect(c, P, "slot-w", {"error": "x"})
    assert SP.reseeds(c.store, "crash")["slot-w"]["setup_warnings"] == ["w"]


def test_the_reseed_line_marks_a_clean_setup(monkeypatch, quick):
    c, box, _ = _run_once(monkeypatch, (0, FRESH))
    assert box.get("setup_clean") is True and "setup_warnings" not in box
    c, box, _ = _run_once(monkeypatch, (0, RESET_OK + "\naccount-setup: nothing due"))
    assert "setup_clean" not in box


def test_no_line_no_record(monkeypatch, quick):
    """A reset without the line (a Studio-only reset, or scripts older than this release)
    records nothing; a made-up line from a game tool cannot pass for it."""
    c, box, _ = _run_once(monkeypatch, (0, RESET_OK + "\nlanes says: reseed: x and y set up again "
                                         "(fresh profiles) and more"))
    assert "profiles_reset" not in box
    assert "profiles_reset" not in SP.reseeds(c.store, "crash")["slot-w"]
    assert not [k for k, d in c.store.events if k == "slot_profiles_reset"]


def test_the_scripts_release_is_this_one():
    assert not SK._older(SK.WINDOWS_SCRIPTS_RELEASE, "0.181.353")
