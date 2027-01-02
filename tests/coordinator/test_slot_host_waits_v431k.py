"""A slot's host asks the router every 5 minutes which PCs it lets in. A coordinator that is refused
meanwhile waits for it: the reseed after a move, the upkeep of a slot that needs no reseed, a gate at
its start, and the question before a forced move."""
import json
import subprocess
import types

import pytest

from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slotkeep as SK
from foundry_coordinator import slots as SL
from tests.coordinator.test_slot_reseed_v308 import REMOTE, _c

NO = "studio@h: Permission denied (publickey,password).\r\n"


class Host:
    """A router that lets the PC in from `allowed` on, and a slot host that reads its answer every
    5 minutes."""

    def __init__(self, monkeypatch, allowed):
        self.now, self.allowed, self.ran = 1000.0, allowed, []
        clock = types.ModuleType("time")
        clock.__dict__.update(__import__("time").__dict__)
        clock.time, clock.sleep = (lambda: self.now), self.sleep
        for m in (SP, SL):
            monkeypatch.setattr(m, "time", clock)
        monkeypatch.setattr(SK, "_run", self.run)
        monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
        monkeypatch.setattr(SK, "keep_fresh", lambda *a, **k: {"ok": True})

    def sleep(self, s):
        self.now += s

    def lets_in(self):
        return self.now // 300 * 300 >= self.allowed

    def run(self, argv, timeout=0, **kw):
        line = " ".join(str(a) for a in argv)
        self.ran.append((self.now, line))
        if not self.lets_in():
            return 255, NO
        if "slot-checkout" in line:
            return 0, "SLOT-CHECKOUT abc OK\n"
        return 0, "ok container: up\n"


def _tick(c, P):
    return SP.tick(c, P, start=lambda fn, args: fn(*args))


def test_a_moved_slot_waits_until_its_host_lets_the_pc_in(monkeypatch):
    h = Host(monkeypatch, 1700.0)
    c, P = _c(dict(REMOTE))
    SP.assigned(c, P, "slot-2", "admin", reseed=True)
    states = []
    while h.now < 3000 and (not states or states[-1] != "ready"):
        _tick(c, P)
        states.append(SP.reseeds(c.store, "crash")["slot-2"]["state"])
        if states[-1] == "busy":
            st = SP.reseeds(c.store, "crash")["slot-2"]
            assert st["tries"] == 0 and "lets this PC in" in st["detail"]
            assert "not ready" in SP.blocked(c.store, "crash", "slot-2")
        h.now += 30
    assert states[-1] == "ready" and "busy" in states and "error" not in states
    assert h.now < 1700 + 300 + SP.RETRY_BUSY_S + 100
    assert not [k for k, _ in c.store.events if k in ("slot_reseed_failed", "operator_notice")]
    assert SP.blocked(c.store, "crash", "slot-2") == ""
    assert not c.store.meta(SP.REFUSED + "crash:slot-2")


def test_a_host_that_never_lets_it_in_is_an_error_after_the_wait(monkeypatch):
    h = Host(monkeypatch, 1e12)
    c, P = _c(dict(REMOTE))
    SP.assigned(c, P, "slot-2", "admin", reseed=True)
    first = None
    while h.now < 1000 + 3 * 3600:
        _tick(c, P)
        if first is None and SP.reseeds(c.store, "crash")["slot-2"]["state"] == "error":
            first = h.now
            assert "Permission denied" in SP.reseeds(c.store, "crash")["slot-2"]["detail"]
        h.now += 60
    assert first and SL.KEY_WAIT_S <= first - 1000 <= SL.KEY_WAIT_S + SP.RETRY_BUSY_S + 120
    kinds = [k for k, _ in c.store.events]
    assert kinds.count("operator_notice") == 1 and kinds.count("slot_reseed_failed") >= SP.RESEED_ALERT_TRIES
    # the slot comes again with another move: a new wait
    SP.assigned(c, P, "slot-2", "admin", reseed=True)
    _tick(c, P)
    _tick(c, P)
    assert SP.reseeds(c.store, "crash")["slot-2"]["state"] == "busy"


def test_another_failure_is_no_wait(monkeypatch):
    h = Host(monkeypatch, 0)
    for rc, out in ((255, "ssh: connect to host h port 22: Connection timed out"),
                    (1, "git@git.example.com: Permission denied (publickey).\nreseed: failed"), (3, "BUSY: a gate")):
        c, P = _c(dict(REMOTE))
        monkeypatch.setattr(SK, "_run", lambda *a, rc=rc, out=out, **k: (rc, out))
        SP.assigned(c, P, "slot-2", "admin", reseed=True)
        _tick(c, P)
        _tick(c, P)
        st = SP.reseeds(c.store, "crash")["slot-2"]
        assert st["state"] == ("busy" if rc == 3 else "error") and not c.store.meta(SP.REFUSED + "crash:slot-2")
    assert h.now == 1000.0


def test_a_project_that_came_to_a_pc_takes_its_slot_once_it_is_let_in(tmp_path, monkeypatch):
    """No move, so no reseed: the upkeep is refused, the slot takes no track, and it is asked again soon."""
    from tests.coordinator.test_slotkeep import rounds, world
    c, P, clk, ran = world(tmp_path, monkeypatch)
    ok, refuse = SK._run, [True]
    monkeypatch.setattr(SK, "_run", lambda argv, *a, **k: (255, NO) if refuse[0] and "192.0.2.117" in " ".join(
        str(x) for x in argv) else ok(argv, *a, **k))
    assert SP.blocked(c.store, P.id, "slot-3") == ""
    rounds(c, P, clk)
    assert "does not let this PC in yet" in SP.blocked(c.store, P.id, "slot-3")
    assert SP.blocked(c.store, P.id, "slot-1") == "" and not ran["push"]
    from foundry_coordinator import slotfill
    assert slotfill.free_slots(c, P) == ["slot-1"]
    refuse[0] = False
    clk.advance(61)                                   # not the usual 10 minutes
    rounds(c, P, clk)
    assert SP.blocked(c.store, P.id, "slot-3") == "" and "slot-3" in slotfill.free_slots(c, P)
    assert SP.host_waits(c.store, P.id, "slot-3", False) is False


def _pushes(monkeypatch, h):
    def git(cwd, *args, timeout=300, env=None):
        h.ran.append((h.now, " ".join(args)))
        return subprocess.CompletedProcess(args, 0 if h.lets_in() else 128, NO.encode() + b"fatal: Could not read"
                                           if not h.lets_in() else b"", b"")
    monkeypatch.setattr(SL, "push_game", lambda slot, wt, head, ref, since=0: git(wt, "push", ref))
    return {"host": "studio@h", "container": "x", "ssh": "ssh", "game_push_url": "ssh://studio@h/srv/x/game.git"}


def test_a_gate_that_is_refused_waits_at_its_start(monkeypatch, capsys):
    h = Host(monkeypatch, 1100.0)
    slot = _pushes(monkeypatch, h)
    assert SL.push_sources(slot, "wt", "S-1", "a" * 40) == (True, "game aaaaaaaaaaaa -> slot/S-1")
    assert 1200 <= h.now <= 1230 and "does not let this PC in yet" in capsys.readouterr().out
    h = Host(monkeypatch, 1e12)
    ok, why = SL.push_sources(_pushes(monkeypatch, h), "wt", "S-1", "a" * 40)
    assert not ok and "Permission denied" in why and h.now <= 1000 + SL.GATE_KEY_WAIT_S + SL.GATE_KEY_TRY_S


def test_the_question_before_a_forced_move_says_that_it_was_refused(monkeypatch):
    h = Host(monkeypatch, 1500.0)
    slot = {"id": "slot-9", "host": "studio@h", "container": "x", "os": "linux", "foundry_host_dir": "/srv/x/foundry"}
    r = SP.ask_host(slot)
    assert r["state"] == "unknown" and r["refused"] is True and "ask again" in r["why"]
    h.now = 1500.0
    assert "refused" not in SP.ask_host(slot)


@pytest.mark.parametrize("text,want", [
    (NO, True), ("x@y: Permission denied (publickey).", True), ("x@y: Permission denied (publickey,gssapi-keyex).", True),
    ("open /srv/x: Permission denied", False), ("remote: Permission denied (read only)", False), ("", False), (None, False)])
def test_what_ssh_says_when_a_host_does_not_let_a_pc_in(text, want):
    assert SL.key_refused(text) is want


def test_an_unreadable_note_is_none():
    c, _ = _c(dict(REMOTE))
    for v in ("", "x", "[1]", json.dumps({"a": 1})):
        c.store.set_meta(SP.REFUSED + "crash:slot-2", v)
        assert SP.blocked(c.store, "crash", "slot-2") == ""
