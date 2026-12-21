"""v0.181.356 (sums): the slot's self-upgrade stops with exit code 12, before anything changes,
when the release's SHA256SUMS cannot be read yet (a release's files appear minutes after its
tag). The coordinator reads that record from the slot's `upgrade:` status line: an event
slot_upgrade_sums_wait, no notice to the Lead, the next start an hour later (not the 24 hours
after a failure), and the board says it waits. Any other exit code is a failure, as before.
Every command is captured (SK._run): nothing runs on a slot."""
import pytest

from foundry_coordinator import slotkeep as SK
from tests.coordinator.test_slot_upgrade_v355 import (  # noqa: F401  (_checked is autouse)
    _checked, _ev, _iso, _next, _notes, _round, _w)


# v0.181.359: each new record in the loops below is written at "now + n" seconds (n counts the
# starts), so every record's time is later than the one before, whatever the machine's speed.
# With "now - n" a loop step that took a second of real time could write the time an earlier
# record already had, and the coordinator (which tells records apart by their time) read the
# new wait as the old record: the counts came up short on a loaded machine (.359's gate).


def _sums_wait(c, P, s):
    _round(c, P)
    _next(c, P)                                  # started; the next round reads its status
    assert len(s.upgrades()) == 1
    s.up = (f"upgrade: failed {_iso(30)} rc 12: install: FAIL v0.181.360's SHA256SUMS could "
            "not be read yet")
    _next(c, P)


def test_a_sums_wait_is_an_event_no_notice_and_the_board_says_it_waits(monkeypatch):
    c, P, s = _w(monkeypatch)
    _sums_wait(c, P, s)
    ev = _ev(c, "slot_upgrade_sums_wait")
    assert len(ev) == 1 and ev[0]["rc"] == 12 and ev[0]["slot"] == "slot-w"
    assert "code, SHA256SUMS or signature could not be read yet" in ev[0]["text"]
    assert "tried again in an hour" in ev[0]["text"]
    assert not _ev(c, "slot_upgrade_failed") and not _notes(c)
    words = SK.words(SK.view(c, P)["slot-w"])
    assert "upgrade waits since" in words and "upgrade failed" not in words
    assert "code, SHA256SUMS or signature could not be read yet" in words      # v0.181.358 (D66)
    # read again: no second event
    _next(c, P)
    assert len(_ev(c, "slot_upgrade_sums_wait")) == 1


def test_a_sums_wait_starts_again_after_an_hour_not_24_hours(monkeypatch):
    c, P, s = _w(monkeypatch)
    _sums_wait(c, P, s)
    t0 = c.now
    assert len(s.upgrades()) == 1
    assert "code, SHA256SUMS or signature could not be read less than an hour ago" in SK.upgrade_refusal(
        c, P, "slot-w", P.profile.raw["slots"]["slot-w"], now=c.now)
    c.now = t0 + SK.UPGRADE_BUSY_AGAIN_S + 1
    _round(c, P)
    assert len(s.upgrades()) == 2
    # the new start clears the wait: a later ordinary failure waits 24 hours again
    m = SK._upgrade_meta(c, P.id, "slot-w")
    assert m.get("sums_wait_at") is None and not m.get("failed")


@pytest.mark.parametrize("rc", [1, 3, 13])
def test_other_exit_codes_stay_failures(monkeypatch, rc):
    c, P, s = _w(monkeypatch)
    _round(c, P)
    _next(c, P)
    s.up = f"upgrade: failed {_iso(30)} rc {rc}: install: FAIL something else"
    _next(c, P)
    assert len(_ev(c, "slot_upgrade_failed")) == 1 and len(_notes(c)) == 1
    assert not _ev(c, "slot_upgrade_sums_wait")
    assert "upgrade failed" in SK.words(SK.view(c, P)["slot-w"])


def test_sums_waits_for_24_hours_become_one_failure_told_to_the_lead(monkeypatch):
    """A release whose SHA256SUMS never appears (its CI failed): hourly waits, then after 24
    hours one failure and one notice, and the next start 24 hours later."""
    c, P, s = _w(monkeypatch)
    _sums_wait(c, P, s)
    t0 = c.now
    n = 1
    while c.now - t0 < SK.UPGRADE_FAILED_AGAIN_S + 2 * SK.UPGRADE_BUSY_AGAIN_S:
        c.now += SK.UPGRADE_BUSY_AGAIN_S + 1
        _round(c, P)                             # a start, if due
        if len(s.upgrades()) > n:
            n = len(s.upgrades())
            s.up = (f"upgrade: failed {_iso(-n)} rc 12: install: FAIL v0.181.360's SHA256SUMS "
                    "could not be read yet")
            _next(c, P)
        if _ev(c, "slot_upgrade_failed"):
            break
    ev = _ev(c, "slot_upgrade_failed")
    assert len(ev) == 1 and "code, SHA256SUMS or signature could not be read for 24 hours" in ev[0]["why"]
    assert len(_notes(c)) == 1
    # v0.181.365 (R2b): a repair by hand stops the same way: the release's own files are missing
    for text in (_notes(c)[0]["text"], SK.words(SK.view(c, P)["slot-w"])):
        assert SK.SUMS_FIX in text and "sums job" in text and SK.UPGRADE_FIX not in text
    assert 20 <= len(_ev(c, "slot_upgrade_sums_wait")) <= 26
    # now a failure: no start for 24 hours
    starts = len(s.upgrades())
    _next(c, P, SK.UPGRADE_AGAIN_S + 1)
    assert len(s.upgrades()) == starts
    m = SK._upgrade_meta(c, P.id, "slot-w")
    assert m.get("sums_wait_at") is None and m.get("sums_wait_since") is None and m.get("failed")


def test_the_24_hours_count_for_one_target_release_only(monkeypatch):
    """Check of the fixes F1: an old wait for another release (repaired by hand since, or the
    switch turned off) does not make a new release's first rc 12 a failure."""
    c, P, s = _w(monkeypatch)
    _sums_wait(c, P, s)
    m = SK._upgrade_meta(c, P.id, "slot-w")
    assert m["sums_wait_to"] == SK.WINDOWS_SCRIPTS_RELEASE and m["sums_wait_since"] is not None
    # weeks later, a newer release; its first attempt gets rc 12 too
    monkeypatch.setattr(SK, "WINDOWS_SCRIPTS_RELEASE", "0.181.361")
    c.now += 30 * 86400
    _round(c, P)
    _next(c, P)
    assert len(s.upgrades()) == 2
    s.up = f"upgrade: failed {_iso(5)} rc 12: install: FAIL SHA256SUMS could not be read yet"
    _next(c, P)
    assert len(_ev(c, "slot_upgrade_sums_wait")) == 2
    assert not _ev(c, "slot_upgrade_failed") and not _notes(c)
    m = SK._upgrade_meta(c, P.id, "slot-w")
    assert m["sums_wait_to"] == "0.181.361" and m["sums_wait_since"] >= c.now - SK.CHECK_EVERY_S - 2


def test_an_rc_12_record_this_project_did_not_start_is_a_wait_too(monkeypatch):
    """Check of the fixes F3: `foundry-slot upgrade` run on the slot itself, or a record another
    project left: a recent rc 12 is an event, no notice, as for an own attempt."""
    c, P, s = _w(monkeypatch, on=False)
    s.up = f"upgrade: failed {_iso(60)} rc 12: install: FAIL SHA256SUMS could not be read yet"
    _round(c, P)
    _next(c, P)
    assert len(_ev(c, "slot_upgrade_sums_wait")) == 1
    assert not _ev(c, "slot_upgrade_failed") and not _notes(c)


def test_after_24_hours_the_board_and_the_view_say_failed(monkeypatch):
    """Check of the fixes F2: once 24 hours of waits became a failure, the board says failed and
    the view (the heartbeat's, Fleet's source) carries sums_failed."""
    c, P, s = _w(monkeypatch)
    _sums_wait(c, P, s)
    assert "sums_failed" not in (SK.upgrade_view(c, P, "slot-w") or {})
    t0 = c.now
    n = 1
    while c.now - t0 < SK.UPGRADE_FAILED_AGAIN_S + 2 * SK.UPGRADE_BUSY_AGAIN_S:
        c.now += SK.UPGRADE_BUSY_AGAIN_S + 1
        _round(c, P)
        if len(s.upgrades()) > n:
            n = len(s.upgrades())
            s.up = (f"upgrade: failed {_iso(-n)} rc 12: install: FAIL SHA256SUMS could not be "
                    "read yet")
            _next(c, P)
        if _ev(c, "slot_upgrade_failed"):
            break
    assert SK.upgrade_view(c, P, "slot-w").get("sums_failed") is True
    words = SK.words(SK.view(c, P)["slot-w"])
    assert "upgrade failed" in words and "upgrade waits" not in words
