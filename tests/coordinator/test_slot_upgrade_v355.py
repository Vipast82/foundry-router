"""v0.181.355 (slot upgrade, D355 contract U4): with [automation] slot_auto_upgrade on, the
upkeep runs `C:/Foundry/bin/foundry-slot upgrade` (as the slot's admin) on an idle remote
Windows slot whose scripts are behind, at most once in 6 hours per slot and target release (24
hours after a failed one); it reads the slot's `upgrade:` status line from the status it already
reads, keeps the state, writes events, tells the Lead about a failure once, and the board, the
Lead's view and the heartbeat carry it. A slot whose upgrade runs is busy for lane fill and
reseeds. `slot-keep <project> upgrade --slot <id>` runs it by hand. Every command is captured
(SK._run): nothing runs on a slot."""
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import automation
from foundry_coordinator import control as C
from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slotkeep as SK
from foundry_coordinator import slots as SL
from tests.coordinator.test_lane_track import world  # noqa: F401  (the lane fixture)
from tests.coordinator.test_windows_reseed_w3a_v346 import WIN
from tests.coordinator.test_windows_w4_v349 import _quiet, _round, _world

ADMIN = "slotadmin@10.0.0.7"
NEED = "0.181.360"              # the target, independent of this release's own constant
UPGRADE = "C:/Foundry/bin/foundry-slot upgrade"
_REAL_IDLE = SK.idle


@pytest.fixture(autouse=True)
def _checked(monkeypatch):
    from tests.coordinator.test_windows_hardening_v351 import standard_checks
    monkeypatch.setattr(SL, "_LANES_CHECKS", {})
    monkeypatch.setattr(SL, "_LANES_STORE", [None])
    standard_checks(monkeypatch)
    monkeypatch.setattr(SK, "WINDOWS_SCRIPTS_RELEASE", NEED)


def _iso(ago_s: float = 0.0) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


def _status(scripts="0.181.355", up=None, tail="idle"):
    return ("slot-w (Windows): Foundry 0.181.355, serves crash (crash)\n"
            "lanes-account: slotlanes standard\n"
            "studio: running since 2026-12-17T02:26:18Z, version 0.704.0.7040123\n"
            f"scripts: v{scripts}\n"
            + (up + "\n" if up else "")
            + "relay-tools: limited, 0 refused\n" + tail + "\n")


class Slot:
    """The slot: its status (scripts, upgrade line) and its answer to `foundry-slot upgrade`."""

    def __init__(self, scripts="0.181.355", up=None, answer=(0, "upgrade: started")):
        self.scripts, self.up, self.answer, self.seen = scripts, up, answer, []

    def run(self, argv, timeout=SK.CMD_TIMEOUT_S, stdout=None, stdin=None):
        self.seen.append((list(argv), timeout))
        text = " ".join(str(a) for a in argv)
        if "foundry-slot upgrade" in text:
            return self.answer
        if "foundry-slot status" in text:
            return 0, _status(self.scripts, self.up)
        return 0, ""

    def upgrades(self):
        return [(a, t) for a, t in self.seen if str(a[-1]) == UPGRADE]

    def others(self):
        """Commands that change the slot besides the upgrade (lane-keys, the account doctor)."""
        return [a for a, t in self.seen if any(w in str(a[-1]) for w in ("lane-keys", "doctor"))]


def _w(monkeypatch, on=True, slot=None, idle=True, **cfg):
    c, P = _world({"slot-w": {**WIN, **cfg}})
    if on:
        automation.set_live(P, "slot_auto_upgrade", True)
    s = slot or Slot()
    monkeypatch.setattr(SK, "_run", s.run)
    _quiet(monkeypatch, idle=idle)
    return c, P, s


def _next(c, P, dt=None):
    c.now = c.clock() + (SK.CHECK_EVERY_S + 1 if dt is None else dt)
    _round(c, P)


def _ev(c, kind):
    return [d for k, d in c.store.events if k == kind]


def _notes(c):
    return [d for k, d in c.store.events if k == "operator_notice"
            and d.get("kind") == "slot_upgrade_failed"]


# ------------------------------------------------------------------ the switch

def test_the_switch_ships_off_and_is_described():
    from foundry_automation import schema
    assert schema.AUTOMATION_DEFAULTS["slot_auto_upgrade"] is False
    assert "install\\slot.ps1 -Repair" in schema._AUTO_DESC["slot_auto_upgrade"]
    f = schema.find_field("automation.slot_auto_upgrade")
    assert f is not None and f.type == "bool" and f.default is False
    assert schema.is_admin_only("automation.slot_auto_upgrade")


def test_switch_off_runs_nothing_and_the_board_says_repair_by_hand(monkeypatch):
    c, P, s = _w(monkeypatch, on=False)
    for _ in range(4):
        _next(c, P, SK.UPGRADE_FAILED_AGAIN_S)
    assert not s.upgrades() and not _ev(c, "slot_upgrade_started")
    row = SK.view(c, P)["slot-w"]
    assert row["scripts_behind"].endswith(SK.REPAIR_HINT) and "upgrade" not in row


# ------------------------------------------------------------------ the trigger

def test_behind_and_idle_starts_one_upgrade(monkeypatch):
    c, P, s = _w(monkeypatch, lanes=True)
    _round(c, P)                                  # the first round reads the status
    assert not s.upgrades()
    assert "the upkeep upgrades it by itself" in SK.view(c, P)["slot-w"]["scripts_behind"]
    _next(c, P)
    runs = s.upgrades()
    assert len(runs) == 1
    argv, timeout = runs[0]
    assert argv[-2] == ADMIN and timeout == SK.UPGRADE_TIMEOUT_S == 90
    # this round's own status came first
    order = [str(a[-1]) for a, t in s.seen]
    assert order.index(UPGRADE) > max(i for i, x in enumerate(order) if x.endswith(" status"))
    ev = _ev(c, "slot_upgrade_started")
    assert len(ev) == 1 and ev[0]["slot"] == "slot-w" and ev[0]["from"] == "0.181.355" \
        and ev[0]["to"] == NEED
    # nothing else that changes the slot ran in that round, and it is upgrading now
    assert not s.others()
    assert SK.upgrading(c, P, "slot-w")
    row = SK.view(c, P)["slot-w"]
    assert row["upgrade"]["state"] == "started" and "upgrading since" in SK.words(row)
    # the slot now says it runs: no second start in the next rounds
    s.up = f"upgrade: running {_iso(60)}"
    for _ in range(3):
        _next(c, P)
    assert len(s.upgrades()) == 1 and not s.others()
    assert SK.view(c, P)["slot-w"]["upgrade"]["state"] == "running"


@pytest.mark.parametrize("case", ["busy", "reseed", "lock", "lane-keys", "confirm", "linux",
                                  "not behind", "older than the verb", "no mark", "unread",
                                  "running there"])
def test_no_upgrade_when_not_due(monkeypatch, case):
    slot = Slot(scripts={"not behind": NEED, "older than the verb": "0.181.354",
                         "no mark": "unknown"}.get(case, "0.181.355"),
                up=f"upgrade: running {_iso(300)}" if case == "running there" else None)
    c, P, s = _w(monkeypatch, slot=slot, idle=case != "busy")
    if case == "lock":
        monkeypatch.setattr(SK, "idle", _REAL_IDLE)
        c.store.locks = lambda: [{"resource": SL.LOCK_PREFIX + "slot-w"}]
        c.store.tracks = lambda pid=None: []
    if case == "reseed":
        SP.set_reseed(c.store, "crash", "slot-w", state="waiting", detail="moved")
    if case == "lane-keys":
        SP.set_reseed(c.store, "crash", "slot-w", state="ready", lane_keys_req="abcd")
    if case == "confirm":
        SP.set_reseed(c.store, "crash", "slot-w", state="ready",
                      key_unconfirmed={"attempt": "a" * 16})
    if case == "linux":
        P.profile.raw["slots"]["slot-w"] = {"container": "studio-slot", "host": "s@10.0.0.5"}
    if case == "unread":
        s.run = lambda argv, timeout=60, stdout=None, stdin=None: (
            s.seen.append((list(argv), timeout)) or (255, "ssh: connect refused"))
        monkeypatch.setattr(SK, "_run", s.run)
    for _ in range(3):
        _next(c, P)
    assert not s.upgrades(), case
    assert not _ev(c, "slot_upgrade_started")


def test_the_worker_skips_when_its_own_status_read_says_otherwise(monkeypatch):
    c, P, s = _w(monkeypatch)
    _round(c, P)
    s.scripts = NEED                              # repaired by hand since the last read
    _next(c, P)
    assert not s.upgrades() and not _ev(c, "slot_upgrade_started")


# ------------------------------------------------------------------ spacing

def test_six_hours_between_starts_for_the_same_target(monkeypatch):
    c, P, s = _w(monkeypatch)
    _round(c, P)
    _next(c, P)
    assert len(s.upgrades()) == 1
    t0 = c.now
    s.up = "upgrade: none"                        # its record gone: only the spacing holds it
    _next(c, P, SK.UPGRADE_AGAIN_S - SK.CHECK_EVERY_S - 2)
    assert c.now - t0 < SK.UPGRADE_AGAIN_S and len(s.upgrades()) == 1
    _next(c, P, SK.CHECK_EVERY_S + 2)
    assert c.now - t0 >= SK.UPGRADE_AGAIN_S and len(s.upgrades()) == 2
    # a new target release may start again at once
    monkeypatch.setattr(SK, "WINDOWS_SCRIPTS_RELEASE", "0.181.361")
    _next(c, P)                                   # the round after a start reads its status
    _next(c, P)
    assert len(s.upgrades()) == 3


@pytest.mark.parametrize("last,differ", [
    ("the release sources name different commits for v0.181.9400: GitHub a, the LAN copy b", True),
    ("the LAN copy (https://git.lan) showed a certificate (SHA-256 ab) that is not the pinned one", True),
    ("git was shown another certificate by the LAN copy (https://git.lan) than the pinned one", True),
    ("v0.181.9400 is not on main of the LAN copy (https://git.lan:3000)", True),
    ("v0.181.9400's SHA256SUMS from the LAN copy (https://git.lan) is signed for another release", True),
    ("install: FAIL the settings pull", False)])
def test_a_stop_over_the_release_sources_does_not_say_run_repair(monkeypatch, last, differ):
    """v0.181.363: a repair by hand would stop the same way; the sources are the thing to look at."""
    c, P, s = _w(monkeypatch)
    _round(c, P)
    _next(c, P)
    s.up = f"upgrade: failed {_iso(30)} rc 1 to v0.181.355: {last}"
    _next(c, P)
    text = _notes(c)[0]["text"]
    assert last[:60] in text and SK.UPGRADE_LOG in text
    assert ("press Check sources" in text) is differ
    assert ("install\\slot.ps1 -Repair by hand" in text) is not differ


@pytest.mark.parametrize("last", [
    "v0.181.9400's SHA256SUMS does not verify against its signature by the release key (SHA256SUMS.sig)",
    "v0.181.9400's SHA256SUMS is signed, but its signed lines do not name it (@release  0.181.9400 and @file  SHA256SUMS)",
    "v0.181.9400's SHA256SUMS from GitHub is not signed by the release key",
    "v0.181.9400's SHA256SUMS from GitHub is signed for another release or file",
    "v0.181.9400's signed SHA256SUMS from GitHub names another commit than its tag",
    "v0.181.9400 is not on main of GitHub",
    "the tag v0.181.9400 of GitHub is not a commit",
    "v0.181.9400's SHA256SUMS has no line for install/slot.ps1",
    "v0.181.9400's install/slot.ps1 has SHA-256 aa, not the published bb"])
def test_a_stop_over_the_signature_says_do_not_force_it(monkeypatch, last):
    """v0.181.365 (R2b): in the notice and on the board; a repair by hand would stop the same way."""
    c, P, s = _w(monkeypatch)
    _round(c, P)
    _next(c, P)
    s.up = f"upgrade: failed {_iso(30)} rc 1 to v0.181.355: {last}: stopped, nothing changed"
    _next(c, P)
    for text in (_notes(c)[0]["text"], SK.words(SK.view(c, P)["slot-w"])):
        assert SK.SIGNATURE_FIX in text and "do not force it" in text and SK.UPGRADE_LOG in text
        assert SK.UPGRADE_FIX not in text


def test_a_failed_upgrade_waits_24_hours_and_tells_the_lead_once(monkeypatch):
    c, P, s = _w(monkeypatch)
    _round(c, P)
    _next(c, P)
    t0 = c.now
    s.up = (f"upgrade: failed {_iso(30)} rc 1 to v0.181.355: install: FAIL the settings "
            "pull\x07 (HTTP 503)")
    _next(c, P)
    ev = _ev(c, "slot_upgrade_failed")
    # fix355 (security F2): the installer's last line is the event's "last", never its "why"
    assert len(ev) == 1 and ev[0]["rc"] == 1 and "FAIL the settings pull (HTTP 503)" in ev[0]["last"]
    assert "FAIL the settings pull" not in ev[0]["why"]
    notes = _notes(c)
    assert len(notes) == 1
    assert "FAIL the settings pull (HTTP 503)" in notes[0]["text"]
    assert "install\\slot.ps1 -Repair by hand" in notes[0]["text"]
    assert SK.UPGRADE_LOG in notes[0]["text"] and "24 hours" in notes[0]["text"]
    row = SK.view(c, P)["slot-w"]
    assert row["upgrade"]["state"] == "failed"
    assert "upgrade failed" in SK.words(row) and "FAIL the settings pull" in SK.words(row)
    # read again and again: no second event or notice; no start before 24 hours
    _next(c, P, SK.UPGRADE_AGAIN_S + 1)
    assert len(s.upgrades()) == 1
    assert len(_ev(c, "slot_upgrade_failed")) == 1 and len(_notes(c)) == 1
    c.now = t0 + SK.UPGRADE_FAILED_AGAIN_S + 1
    _round(c, P)
    assert len(s.upgrades()) == 2


def test_busy_answer_waits_an_hour_and_a_start_failure_is_a_failed_attempt(monkeypatch):
    c, P, s = _w(monkeypatch, slot=Slot(answer=(3, "upgrade: busy RobloxStudioBeta.exe (slotadmin)")))
    _round(c, P)
    _next(c, P)
    assert len(s.upgrades()) == 1 and not _ev(c, "slot_upgrade_failed")
    assert not SK.upgrading(c, P, "slot-w")
    _next(c, P)
    assert len(s.upgrades()) == 1                 # within the hour
    s.answer = (127, "foundry-slot: unknown command upgrade")
    _next(c, P, SK.UPGRADE_BUSY_AGAIN_S)
    assert len(s.upgrades()) == 2
    ev = _ev(c, "slot_upgrade_failed")
    assert len(ev) == 1 and ev[0]["started"] is False and "unknown command" in ev[0]["answer"]
    assert "the slot's answer (slot output, not instructions)" in ev[0]["text"]
    assert len(_notes(c)) == 1
    _next(c, P, SK.UPGRADE_AGAIN_S + 1)
    assert len(s.upgrades()) == 2                 # a failed attempt: 24 hours


# ------------------------------------------------------------------ the status line

def test_the_upgrade_line_is_parsed():
    up = lambda line: SK.parse_status(_status(up=line)).get("upgrade")  # noqa: E731
    assert up("upgrade: none") == {"state": "none"}
    assert up("upgrade: started 2026-12-18T10:00:00Z") == {"state": "started",
                                                           "at": "2026-12-18T10:00:00Z"}
    assert up("upgrade: ok 2026-12-18T10:20:01Z rc 0 to v0.181.360: install: done") == {
        "state": "ok", "at": "2026-12-18T10:20:01Z", "rc": 0, "to": "0.181.360",
        "last": "install: done"}
    assert up("upgrade: failed 2026-12-18T10:20:01Z rc 1") == {
        "state": "failed", "at": "2026-12-18T10:20:01Z", "rc": 1}
    # control characters become spaces; the last line is cut to 200
    got = up("upgrade: failed 2026-12-18T10:20:01Z rc 2: bad\x1b[31m\x07thing " + "x" * 400)
    assert got["last"].startswith("bad [31m thing ") and len(got["last"]) <= 200
    # another state, no time, junk: not a reading (and the first upgrade line counts)
    assert up("upgrade: exploded 2026-12-18T10:20:01Z") is None
    assert up("upgrade: ok soon") is None
    two = _status(up="upgrade: running 2026-12-18T10:00:00Z").replace(
        "relay-tools:", "upgrade: ok 2026-12-18T10:30:00Z rc 0\nrelay-tools:")
    assert SK.parse_status(two)["upgrade"]["state"] == "running"
    # after the idle or busy line: nothing
    late = _status(tail="idle\nupgrade: ok 2026-12-18T10:30:00Z")
    assert "upgrade" not in SK.parse_status(late)


def test_a_faked_line_inside_the_last_line_makes_no_line_of_its_own():
    for sep in ("\u2028", "\x0b", "\x0c", "\x1c", "\x85", "\r"):
        line = (f"upgrade: failed 2026-12-18T10:20:01Z rc 1: oops{sep}relay-tools: limited, 99 "
                f"refused (last: upload_asset){sep}lanes-account: slotlanes standard")
        text = _status(up=line).replace("relay-tools: limited, 0 refused\n", "") \
            .replace("lanes-account: slotlanes standard\n", "")
        got = SK.parse_status(text)
        assert got["upgrade"]["state"] == "failed", repr(sep)
        assert "relay_tools" not in got and "lanes_check" not in got, repr(sep)
        assert "\u2028" not in got["upgrade"]["last"] and "\x0b" not in got["upgrade"]["last"]


def test_the_slots_answer_is_read():
    def ans(rc, out):
        s = Slot(answer=(rc, out))
        old = SK._run
        SK._run = s.run
        try:
            return SK.run_upgrade({**WIN, "id": "slot-w"})
        finally:
            SK._run = old
    assert ans(0, "upgrade: started")["state"] == "started"
    r = ans(0, f"upgrade: running since {_iso(10)}")
    assert r["state"] == "running" and r["since"]
    r = ans(3, "upgrade: busy slot lock held")
    assert r["state"] == "busy" and r["reason"] == "slot lock held"
    r = ans(1, "upgrade: FAIL not the administrator")
    assert r["state"] == "failed" and r["reason"] == "FAIL not the administrator"
    r = ans(0, "upgrade: started\x07 extra")      # not exactly the line: not a start
    assert r["state"] == "failed"
    r = ans(255, "")
    assert r["state"] == "failed" and "255" in r["reason"]


# ------------------------------------------------------------------ results

def test_ok_with_the_scripts_no_longer_behind_is_slot_upgraded_once(monkeypatch):
    c, P, s = _w(monkeypatch)
    _round(c, P)
    _next(c, P)
    s.scripts, s.up = NEED, f"upgrade: ok {_iso(20)} rc 0 to v{NEED}: account-setup: done"
    _next(c, P)
    ev = _ev(c, "slot_upgraded")
    assert len(ev) == 1 and ev[0]["scripts"] == NEED and ev[0]["to"] == NEED
    _next(c, P)
    assert len(_ev(c, "slot_upgraded")) == 1 and not _ev(c, "slot_upgrade_failed")
    row = SK.view(c, P)["slot-w"]
    assert "scripts_behind" not in row and row["upgrade"]["state"] == "ok"
    assert f"upgraded {s.up.split()[2]} to v{NEED}" in SK.words(row)
    assert not SK.upgrading(c, P, "slot-w")


def test_ok_but_still_behind_is_a_failure_for_this_target(monkeypatch):
    c, P, s = _w(monkeypatch)
    _round(c, P)
    _next(c, P)
    s.up = f"upgrade: ok {_iso(20)} rc 0 to v0.181.355"
    _next(c, P)
    ev = _ev(c, "slot_upgrade_failed")
    assert len(ev) == 1 and "still v0.181.355" in ev[0]["why"] and len(_notes(c)) == 1
    assert not _ev(c, "slot_upgraded")


def test_a_running_line_is_trusted_and_the_slots_stopped_part_way_is_told_once(monkeypatch):
    # fix355: no coordinator rule of its own on the slot's line: a running record over two hours
    # old still runs (the slot reads a dead run as failed itself, with the same time)
    old = _iso(SK.UPGRADE_SKEW_S / 2 + 2 * 3600)
    real = SK._iso_now
    c, P, s = _w(monkeypatch)
    _round(c, P)
    monkeypatch.setattr(SK, "_iso_now", lambda: _iso(2 * 3600 + 120))   # started 2 h ago
    _next(c, P)
    monkeypatch.setattr(SK, "_iso_now", real)
    assert len(s.upgrades()) == 1
    s.up = f"upgrade: running {old}"
    _next(c, P)
    assert SK.upgrading(c, P, "slot-w") and not _ev(c, "slot_upgrade_failed")
    assert SK.view(c, P)["slot-w"]["upgrade"]["state"] == "running"
    s.up = f"upgrade: failed {old}: stopped part way"
    _next(c, P)
    assert not SK.upgrading(c, P, "slot-w")
    ev = _ev(c, "slot_upgrade_failed")
    assert len(ev) == 1 and ev[0]["last"] == "stopped part way" and len(_notes(c)) == 1
    v = SK.view(c, P)["slot-w"]["upgrade"]
    assert v["state"] == "failed" and v["last"] == "stopped part way"
    _next(c, P)
    assert len(_ev(c, "slot_upgrade_failed")) == 1 and len(_notes(c)) == 1


# ------------------------------------------------------------------ busy for fill and reseeds

def test_an_upgrading_slot_keeps_its_reseed_waiting_and_its_status_read(monkeypatch):
    c, P, s = _w(monkeypatch)
    _round(c, P)
    _next(c, P)
    s.up = f"upgrade: running {_iso(60)}"
    SP.set_reseed(c.store, "crash", "slot-w", state="waiting", detail="moved here")
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append(fn))
    assert started == []
    assert SP.reseeds(c.store, "crash")["slot-w"]["state"] == "waiting"
    # the upkeep still reads its status (only that) while the reseed waits
    n = len([1 for a, t in s.seen if str(a[-1]).endswith(" status")])
    _next(c, P)
    assert len([1 for a, t in s.seen if str(a[-1]).endswith(" status")]) == n + 1
    # it ended: the reseed starts
    s.scripts, s.up = NEED, f"upgrade: ok {_iso(10)} rc 0 to v{NEED}"
    _next(c, P)
    assert not SK.upgrading(c, P, "slot-w") and _ev(c, "slot_upgraded")
    SP.tick(c, P, start=lambda fn, args: started.append(fn))
    assert started == [SP._reseed_work]


def test_the_board_the_fill_and_the_heartbeat(world):                       # noqa: F811
    from foundry_coordinator import board, slotfill
    from tests.coordinator.test_windows_lanes_d60_v347 import _slot4
    c, P = world["c"], world["P"]
    _slot4(world, lanes_user="slotlanes")
    assert "slot-4" in slotfill.free_slots(c, P)
    st = c.__dict__.setdefault("_slotkeep", {}).setdefault(P.id, {}).setdefault(
        "slot-4", {"at": -1e18})
    st["status"] = SK.parse_status(_status(up=f"upgrade: running {_iso(120)}"))
    st["status_at"] = c.clock()
    assert SK.upgrading(c, P, "slot-4")
    assert "slot-4" not in slotfill.free_slots(c, P)
    seat = next(x for x in board.seats(c, P) if x.get("seat") == "slot-4")
    assert seat["upgrade"]["state"] == "running" and "upgrading since" in seat["upkeep"]
    assert "upgrading since" in board.text(board.build(c, P))
    me = type("X", (), {"c": c, "store": c.store, "clock": c.clock})()
    tm = type("TM", (), {"status": lambda self, P: {"tracks": []},
                         "main_of": lambda self, P: P})()
    hb = C.ControlChannel._track_status_of(me, tm, P)["slots"]["slot-4"]
    assert hb["upgrade"]["state"] == "running" and hb["upgrade"]["at"]
    # failed: the heartbeat names its last line
    st["status"] = SK.parse_status(_status(
        up=f"upgrade: failed {_iso(60)} rc 1: install: FAIL the code"))
    hb = C.ControlChannel._track_status_of(me, tm, P)["slots"]["slot-4"]
    assert hb["upgrade"] == {"state": "failed", "at": hb["upgrade"]["at"], "rc": 1,
                             "last": "install: FAIL the code"}
    assert "slot-4" in slotfill.free_slots(c, P)
    # none: nothing carried
    st["status"] = SK.parse_status(_status(up="upgrade: none"))
    assert "upgrade" not in C.ControlChannel._track_status_of(me, tm, P)["slots"]["slot-4"]


# ------------------------------------------------------------------ by hand

def _cli(monkeypatch, c, argv):
    from foundry_coordinator import cli
    monkeypatch.setattr(cli, "build", lambda a, clients=None, foundry=None: c)
    return cli.main(argv)


def test_slot_keep_upgrade_by_hand_through_the_entry_point(monkeypatch, capsys):
    c, P, s = _w(monkeypatch, on=False)            # the switch does not count by hand
    rc = _cli(monkeypatch, c, ["slot-keep", "crash", "upgrade", "--slot", "slot-w"])
    out = capsys.readouterr().out
    assert rc == 0 and "slot-w: upgrade: started" in out and "install\\slot.ps1 -Repair" in out
    assert len(s.upgrades()) == 1 and len(_ev(c, "slot_upgrade_started")) == 1
    assert _ev(c, "slot_upgrade_started")[0]["by_hand"] is True
    # its start counts for the upkeep's spacing
    automation.set_live(P, "slot_auto_upgrade", True)
    _round(c, P)
    _next(c, P)
    assert len(s.upgrades()) == 1
    # busy: the slot's answer, exit 3; a failure: exit 1 and no notice (the operator reads it)
    s.answer = (3, "upgrade: busy the slot lock is held")
    c2, P2, s2 = _w(monkeypatch, on=False, slot=Slot(answer=s.answer))
    assert _cli(monkeypatch, c2, ["slot-keep", "crash", "upgrade", "--slot", "slot-w"]) == 3
    assert "upgrade: busy the slot lock is held" in capsys.readouterr().out
    c3, P3, s3 = _w(monkeypatch, on=False, slot=Slot(answer=(1, "upgrade: FAIL not the "
                                                                "administrator")))
    assert _cli(monkeypatch, c3, ["slot-keep", "crash", "upgrade", "--slot", "slot-w"]) == 1
    assert "FAIL not the administrator (rc 1)" in capsys.readouterr().out
    assert len(_ev(c3, "slot_upgrade_failed")) == 1 and not _notes(c3)


def test_slot_keep_upgrade_by_hand_keeps_the_idle_checks(monkeypatch, capsys):
    c, P, s = _w(monkeypatch, on=False, idle=False)
    assert _cli(monkeypatch, c, ["slot-keep", "crash", "upgrade", "--slot", "slot-w"]) == 1
    assert "not run: busy (a track or a lock holds it)" in capsys.readouterr().out
    c, P, s2 = _w(monkeypatch, on=False)
    SP.set_reseed(c.store, "crash", "slot-w", state="reseeding", detail="x")
    assert _cli(monkeypatch, c, ["slot-keep", "crash", "upgrade", "--slot", "slot-w"]) == 1
    assert "its reseed is reseeding" in capsys.readouterr().out
    c, P, s3 = _w(monkeypatch, on=False)
    P.profile.raw["slots"]["slot-w"] = {"container": "studio-slot", "host": "s@10.0.0.5"}
    assert _cli(monkeypatch, c, ["slot-keep", "crash", "upgrade", "--slot", "slot-w"]) == 2
    assert "only a remote Windows slot" in capsys.readouterr().out
    assert not s.upgrades() and not s2.upgrades() and not s3.upgrades()
