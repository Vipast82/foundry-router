"""v0.181.349 (D49 W4): the coordinator's upkeep of a Windows slot.

read_specs is lifted for a remote Windows slot: the hourly upkeep runs the check there
(`C:/Foundry/bin/foundry-slot spec-check --json` as its admin, 120 s; exit 0, or 4 below a
minimum, with the result JSON on its output) and falls back to the file the last check wrote
(C:/Foundry/specs-result.json, the slot root's parent) on any other exit or output that is no
result; Fleet gets it. A Linux slot's read is unchanged. Each CHECK_EVERY_S round an idle remote
Windows slot's `foundry-slot status` is run (as its admin, 60 s) and its Studio version and
scripts release go into the Fleet row, with scripts_behind when the slot's scripts are older
than the last release that changed them or the installer (WINDOWS_SCRIPTS_RELEASE).
A busy slot is not asked; a Linux slot never is. `slot-keep image` stays refused for a Windows
slot, with a text naming install\\slot.ps1. Every command is captured (SK._run): nothing runs.

ASSUMED INTERFACE (the spec leaves these names open):
- The upkeep runs `C:/Foundry/bin/foundry-slot status` through host_argv (the admin's ssh
  login, slot["host"]) with timeout 60, at most once per CHECK_EVERY_S round, only when the
  slot is remote, Windows and idle (slotkeep.idle); with or without the Studio gate.
- It parses "studio: running since <t>, version <v>" -> studio_version "<v>" and
  "scripts: v<X.Y.Z>" -> scripts "X.Y.Z" (no "v"); slotkeep.view's row then carries
  studio_version, scripts and, only when scripts is older than slotkeep.WINDOWS_SCRIPTS_RELEASE
  (the last release that changed contrib/studio-slot/windows, install/slot.ps1 or
  install/slot-keys-win.py, not every Foundry release), scripts_behind = "slot scripts v<X>,
  these need v<W>: run install\\slot.ps1 -Repair on it as its administrator when it is idle
  (with -StudioUser again if it runs Studio gates)"; a good read with no release mark
  ("scripts: unknown" or no scripts line) gets "slot scripts older than v<W> (no release mark):
  ..." (review fix).
- The first studio and scripts lines count, and nothing from the busy/idle line on (a line that
  is exactly "idle" or starts with "busy:"; a slot id starting with either word reads). The row
  carries status_at (the last good read) and status_stale ("status not read since <time>")
  once the last good read is older than STATUS_STALE_ROUNDS rounds, or none came, after a
  failed one; a failed read keeps the last reading (review fixes).
- control.ControlChannel._track_status_of passes studio_version, scripts and scripts_behind
  from slotkeep.view into st["slots"][sid] (only when present).
- cli._slot_keep_cmd(image) on a Windows slot: exit 2, printing "a Windows slot has no image:
  its tools' pins move when install\\slot.ps1 runs again on it (as its administrator)".
"""
import json
import shlex
from types import SimpleNamespace

import pytest

from foundry_coordinator import __version__ as MINE
from foundry_coordinator import slotkeep as SK
from foundry_coordinator import slots as SL
from tests.coordinator.test_slot_reseed_v308 import REMOTE
from tests.coordinator.test_windows_reseed_w3a_v346 import WIN, Store

STATUS = ("slot-w (Windows): Foundry 0.181.340, serves crash (crash)\ncaps: account push\n"
          "studio: running since 2026-12-16T02:26:18Z, version 0.704.0.7040123\n"
          "scripts: v{scripts}\nidle\n")
LOW = {"slot": {"min_cores": 1, "rec_cores": 1, "min_ram_gb": 1, "rec_ram_gb": 1,
                "min_disk_gb": 1, "rec_disk_gb": 1}, "slot_host_extra": {}}


@pytest.fixture(autouse=True)
def _lanes_checked(monkeypatch):
    """v0.181.351: the upkeep checked the slot's lanes account just now and read a standard
    account (tests/coordinator/test_windows_hardening_v351.py tests the check itself)."""
    from tests.coordinator.test_windows_hardening_v351 import standard_checks
    standard_checks(monkeypatch)


def _world(slots: dict):
    P = SimpleNamespace(id="crash", profile=SimpleNamespace(
        id="crash", raw={"slots": slots}, workspace="C:/w", branch="main"))
    c = SimpleNamespace(store=Store(), studio_calls=None, projects={"crash": P},
                        tracks=SimpleNamespace(main_of=lambda P: P, is_track=lambda P: False),
                        log=lambda *a: None)
    c.clock = lambda: c.__dict__.setdefault("now", 1000.0)
    return c, P


def _runner(answers, seen):
    def run(argv, timeout=SK.CMD_TIMEOUT_S, stdout=None, stdin=None):
        seen.append((list(argv), timeout))
        text = " ".join(str(a) for a in argv)
        for key, ans in answers:
            if key in text:
                return ans
        return 0, ""
    return run


def _quiet(monkeypatch, idle=True):
    """Nothing pushed; the slot idle (or busy)."""
    monkeypatch.setattr(SK, "keep_fresh", lambda slot, ws, br, since=0: {"ok": True, "head": "", "seconds": 0,
                                                                 "detail": ""})
    monkeypatch.setattr(SL, "push_foundry", lambda slot, guard=True: (False, "busy: a test"))
    monkeypatch.setattr(SK, "idle", lambda c, P, sid: idle)


def _round(c, P):
    SK.tick(c, P, start=lambda fn, args: fn(*args))       # the worker runs at once
    SK.tick(c, P, start=lambda fn, args: fn(*args))       # its results are collected


def _status_runs(seen):
    return [(a, t) for a, t in seen
            if "foundry-slot" in str(a[-1]) and "status" in str(a[-1]).split()]


# ------------------------------------------------------------------ read_specs (Windows)

def _specs_file(tmp_path):
    from foundry_client import slot_specs
    base = tmp_path / "Foundry"
    base.mkdir()
    (base / "specs.json").write_text(json.dumps(LOW), encoding="utf-8")
    try:
        slot_specs.main(["--root", str(base), "--slots", "1"])
    except SystemExit:
        pass
    return (base / "specs-result.json").read_text(encoding="utf-8")


SPEC_CHECK = "C:/Foundry/bin/foundry-slot spec-check --json"


def _spec_runs(seen):
    return [(a, t) for a, t in seen if "spec-check" in str(a[-1])]


def _cat_runs(seen):
    return [(a, t) for a, t in seen if "specs-result.json" in str(a[-1])]


def test_the_upkeep_runs_a_windows_slots_spec_check(tmp_path, monkeypatch):
    """The hourly read runs the check on the slot (as its admin) and takes its JSON output; the
    file is not read when that answers."""
    text = _specs_file(tmp_path)
    want = json.loads(text)
    c, P = _world({"slot-w": dict(WIN)})
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("spec-check", (0, text)),
                                             ("specs-result.json", (0, "{}"))], seen))
    _quiet(monkeypatch)
    _round(c, P)
    runs = _spec_runs(seen)
    assert len(runs) == 1, seen
    argv, timeout = runs[0]
    assert argv[-1] == SPEC_CHECK and timeout == SK.SPEC_CHECK_TIMEOUT_S == 120
    assert "slotadmin@10.0.0.7" in argv and "slotlanes@10.0.0.7" not in argv
    assert not _cat_runs(seen)
    row = SK.view(c, P)["slot-w"]
    assert row["specs"]["level"] == want["level"]
    assert [r["label"] for r in row["specs"]["rows"]] == [r["label"] for r in want["rows"]]
    assert row["specs"]["ts"] == want["ts"]
    # read directly too: the same cut as a Linux slot's
    seen.clear()
    s = {**SL.configured(P.profile)["slot-w"], "id": "slot-w"}
    assert SK.read_specs(s) == row["specs"]
    # hourly: the next round (ten minutes on) does not run it again
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    seen.clear()
    _round(c, P)
    assert not _spec_runs(seen) and not _cat_runs(seen)


def test_a_spec_check_below_the_minimum_exits_4_and_reads_as_red(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("spec-check", (4, json.dumps(RED, indent=1))),
                                             ("specs-result.json", (0, "{}"))], seen))
    _quiet(monkeypatch)
    _round(c, P)
    assert len(_spec_runs(seen)) == 1 and not _cat_runs(seen)
    row = SK.view(c, P)["slot-w"]
    assert row["specs"]["level"] == "red" and row["specs"]["ts"] == 5.0
    assert [r["label"] for r in row["specs"]["rows"]] == ["CPU cores", "RAM", "Disk size", "GPU"]
    assert "specs red: RAM, Disk size" in SK.words(row)


def test_a_spec_check_that_does_not_run_falls_back_to_the_last_file(tmp_path, monkeypatch):
    """An older foundry-slot (no spec-check: exit 127 in its words), any other exit, or output
    that is no result: the file the last check wrote, as before."""
    text = _specs_file(tmp_path)
    want = json.loads(text)
    for ans in ((127, "bash: C:/Foundry/bin/foundry-slot: No such file or directory"),
                (1, "foundry-slot: spec-check runs as the admin account"),
                (2, "foundry-slot: say what to do: status, idle, reseed or doctor (see --help)"),
                (-1, "timed out after 120 s"),
                (0, "slot_specs: cannot write C:/Foundry/specs-result.json: denied\n{"),
                (0, '{"level": "purple"}'), (4, "")):
        c, P = _world({"slot-w": dict(WIN)})
        seen = []
        monkeypatch.setattr(SK, "_run", _runner([("spec-check", ans),
                                                 ("specs-result.json", (0, text))], seen))
        _quiet(monkeypatch)
        _round(c, P)
        assert len(_spec_runs(seen)) == 1, ans
        cat = _cat_runs(seen)
        assert len(cat) == 1, ans
        assert cat[0][0][-1] == shlex.join(["sh", "-c",
                                            "cat C:/Foundry/specs-result.json 2>/dev/null || true"])
        assert "slotadmin@10.0.0.7" in cat[0][0]
        assert seen.index(cat[0]) > seen.index(_spec_runs(seen)[0])     # after the check
        row = SK.view(c, P)["slot-w"]
        assert row["specs"]["level"] == want["level"], ans
        assert row["specs"]["ts"] == want["ts"]
    # neither answers: none
    s = {**SL.configured(P.profile)["slot-w"], "id": "slot-w"}
    monkeypatch.setattr(SK, "_run", _runner([("spec-check", (127, "")),
                                             ("specs-result.json", (0, ""))], []))
    assert SK.read_specs(s) == {}


def test_a_garbage_result_reads_as_none(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    s = {**SL.configured(P.profile)["slot-w"], "id": "slot-w"}
    for out in ((0, "not json at all"), (0, '{"level": "purple"}'), (1, ""), (0, "[1, 2]")):
        seen = []
        monkeypatch.setattr(SK, "_run", _runner([("spec-check", out),
                                                 ("specs-result.json", out)], seen))
        assert SK.read_specs(s) == {}
        # it was asked (Windows is no longer skipped): the check, then the file
        assert len(_spec_runs(seen)) == 1 and len(_cat_runs(seen)) == 1


def test_a_linux_slot_is_measured_too_and_falls_back_to_its_file(monkeypatch):
    """v0.181.424: the check itself, with a short limit; the file when it does not run."""
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("spec-check", (0, json.dumps({**RED, "level": "ok"})))], seen))
    assert SK.read_specs({**REMOTE, "id": "slot-2"})["level"] == "ok" and len(seen) == 1
    seen.clear()
    monkeypatch.setattr(SK, "_run", _runner([("spec-check", (-1, "timed out after 15 s")),
                                             ("specs-result.json", (0, json.dumps(RED)))], seen))
    got = SK.read_specs({**REMOTE, "id": "slot-2"})
    assert got["level"] == "red" and got["ts"] == 5.0 and "timed out" in got["failed"]
    assert len(seen) == 2 and SK.SPEC_LINUX_TIMEOUT_S <= 15


# ------------------------------------------------------------------ the status read

def test_an_idle_windows_slots_status_goes_into_its_fleet_row(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot status", (0, STATUS.format(scripts="0.181.340")))], seen))
    _quiet(monkeypatch)
    _round(c, P)
    runs = _status_runs(seen)
    assert len(runs) == 1, seen                          # once in the round
    argv, timeout = runs[0]
    # v0.181.351: 90 s (account-check.ps1 runs first)
    assert "C:/Foundry/bin/foundry-slot" in argv[-1] and timeout == SK.STATUS_TIMEOUT_S == 90
    assert "slotadmin@10.0.0.7" in argv and "slotlanes@10.0.0.7" not in argv
    row = SK.view(c, P)["slot-w"]
    assert row["studio_version"] == "0.704.0.7040123"
    assert row["scripts"] == "0.181.340"
    assert row["scripts_behind"] == (f"slot scripts v0.181.340, these need "
                                     f"v{SK.WINDOWS_SCRIPTS_RELEASE}: run install\\slot.ps1 "
                                     "-Repair on it as its administrator when it is idle "
                                     "(with -StudioUser again if it runs Studio gates)")
    assert row["status_at"] == 1000.0 and "status_stale" not in row
    # the next round (CHECK_EVERY_S later) asks again
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len(_status_runs(seen)) == 2


def test_scripts_of_this_release_or_newer_are_not_behind(monkeypatch):
    for ver in (SK.WINDOWS_SCRIPTS_RELEASE, "0.999.0"):
        c, P = _world({"slot-w": dict(WIN)})
        monkeypatch.setattr(SK, "_run", _runner([
            ("foundry-slot status", (0, STATUS.format(scripts=ver)))], []))
        _quiet(monkeypatch)
        _round(c, P)
        row = SK.view(c, P)["slot-w"]
        assert row["scripts"] == ver and "scripts_behind" not in row


def test_behind_follows_the_scripts_release_not_every_foundry_release(monkeypatch):
    """Review fix: scripts older than this coordinator but not older than the last release that
    changed them are not behind (a Foundry release that leaves them alone flags nothing)."""
    monkeypatch.setattr(SK, "WINDOWS_SCRIPTS_RELEASE", "0.181.300")
    old = "0.181.340"
    assert SK._older(old, MINE)
    c, P = _world({"slot-w": dict(WIN)})
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot status", (0, STATUS.format(scripts=old)))], []))
    _quiet(monkeypatch)
    _round(c, P)
    row = SK.view(c, P)["slot-w"]
    assert row["scripts"] == old and "scripts_behind" not in row
    assert "scripts v0.181.340" in SK.words(row) and "Repair" not in SK.words(row)
    # older than the scripts release: behind, naming it
    monkeypatch.setattr(SK, "WINDOWS_SCRIPTS_RELEASE", "0.181.341")
    row = SK.view(c, P)["slot-w"]
    assert row["scripts_behind"].startswith("slot scripts v0.181.340, these need v0.181.341: ")
    assert f"scripts v0.181.340 ({row['scripts_behind']})" in SK.words(row)


def test_a_slot_with_no_release_mark_is_flagged(monkeypatch):
    """Review fix: a good read with "scripts: unknown", or with no scripts line at all, is a
    slot installed before the mark: behind, with the fix."""
    want = (f"slot scripts older than v{SK.WINDOWS_SCRIPTS_RELEASE} (no release mark): run "
            "install\\slot.ps1 -Repair on it as its administrator when it is idle (with "
            "-StudioUser again if it runs Studio gates)")
    assert SK.REPAIR_HINT == ("run install\\slot.ps1 -Repair on it as its administrator when "
                              "it is idle (with -StudioUser again if it runs Studio gates)")
    unknown = STATUS.replace("scripts: v{scripts}", "scripts: unknown")
    none = STATUS.replace("scripts: v{scripts}\n", "")
    assert "scripts" not in none
    for text in (unknown, none):
        c, P = _world({"slot-w": dict(WIN)})
        monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, text))], []))
        _quiet(monkeypatch)
        _round(c, P)
        row = SK.view(c, P)["slot-w"]
        assert "scripts" not in row and row["scripts_behind"] == want
        assert row["studio_version"] == "0.704.0.7040123"
        assert want in SK.words(row)
    # a read that failed is not a missing mark: nothing said about the scripts
    c, P = _world({"slot-w": dict(WIN)})
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (1, "ssh: refused"))], []))
    _quiet(monkeypatch)
    _round(c, P)
    row = SK.view(c, P).get("slot-w") or {}
    assert "scripts_behind" not in row and "scripts" not in row


def test_the_status_read_keeps_its_time_and_says_when_it_is_old(monkeypatch):
    """Review fix: status_at is the last good read; a failed read keeps the last reading; once
    the last good read is older than STATUS_STALE_ROUNDS rounds, the row says since when."""
    import time as _t
    c, P = _world({"slot-w": dict(WIN)})
    good = _runner([("foundry-slot status", (0, STATUS.format(scripts="0.181.340")))], [])
    bad = _runner([("foundry-slot status", (255, "ssh: connect to host 10.0.0.7: timed out"))], [])
    monkeypatch.setattr(SK, "_run", good)
    _quiet(monkeypatch)
    _round(c, P)
    assert SK.view(c, P)["slot-w"]["status_at"] == 1000.0
    monkeypatch.setattr(SK, "_run", bad)
    step = SK.CHECK_EVERY_S + 1
    for n in range(1, SK.STATUS_STALE_ROUNDS + 1):
        c.now = 1000.0 + n * step
        _round(c, P)
        row = SK.view(c, P)["slot-w"]
        # the last reading stays, with the time it was read
        assert row["scripts"] == "0.181.340" and row["studio_version"] == "0.704.0.7040123"
        assert row["status_at"] == 1000.0
        if c.now - 1000.0 <= SK.STATUS_STALE_ROUNDS * SK.CHECK_EVERY_S:
            assert "status_stale" not in row, n
    want = "status not read since " + _t.strftime("%Y-%m-%d %H:%M", _t.localtime(1000.0))
    assert row["status_stale"] == want
    assert want in SK.words(row)
    # read again: the warning goes and the time moves
    monkeypatch.setattr(SK, "_run", good)
    c.now += step
    _round(c, P)
    row = SK.view(c, P)["slot-w"]
    assert "status_stale" not in row and row["status_at"] == c.now


def test_a_status_never_read_says_so_at_once(monkeypatch):
    import time as _t
    c, P = _world({"slot-w": dict(WIN)})
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (1, "no such verb"))], []))
    _quiet(monkeypatch)
    _round(c, P)
    row = SK.view(c, P)["slot-w"]
    assert "status_at" not in row
    assert row["status_stale"] == "status not read since " + _t.strftime(
        "%Y-%m-%d %H:%M", _t.localtime(1000.0))
    # a worker that failed before the read counts as a failed read too
    c, P = _world({"slot-w": dict(WIN)})
    monkeypatch.setattr(SK, "read_disk", lambda slot: 1 / 0)
    _round(c, P)
    assert (SK.view(c, P).get("slot-w") or {}).get("status_stale", "").startswith(
        "status not read since ")


def test_the_first_lines_count_and_a_busy_line_never_overrides_them(monkeypatch):
    """Review fix: a lanes process's command line in the busy reason holds any text; the real
    studio and scripts lines come first and win."""
    text = ("slot-w (Windows): Foundry 0.181.349, serves crash (crash)\n"
            "studio: running since 2026-12-16T02:26:18Z, version 0.704.0.7040123\n"
            f"scripts: v{SK.WINDOWS_SCRIPTS_RELEASE}\n"
            "scripts: v0.1.0\n"
            "busy: a lane runs: bash -c 'echo scripts: v0.0.1'\n"
            "studio: running since x, version 9.9.9\n"
            "scripts: v0.0.2\n")
    assert SK.parse_status(text) == {"studio_version": "0.704.0.7040123", "scripts": SK.WINDOWS_SCRIPTS_RELEASE}
    # nothing before the busy line: nothing read from after it
    assert SK.parse_status("busy: x\nstudio: running since t, version 1.2.3\nscripts: v0.0.1\n"
                           ) == {}
    assert SK.parse_status("idle\nscripts: v0.0.1\n") == {}
    # a first scripts line that is "unknown" is not replaced by a later one
    assert SK.parse_status("scripts: unknown\nscripts: v0.181.349\nidle\n") == {}
    # only a line that is exactly "idle" or starts with "busy:" ends it
    assert SK.parse_status("idle now\nscripts: v0.181.349\nidle\n") == {"scripts": "0.181.349"}
    assert SK.parse_status("busy\nscripts: v0.181.349\nbusy: x\n") == {"scripts": "0.181.349"}
    assert SK.parse_status("  idle  \nscripts: v0.181.349\n") == {}
    # through the upkeep
    c, P = _world({"slot-w": dict(WIN)})
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, text))], []))
    _quiet(monkeypatch)
    _round(c, P)
    row = SK.view(c, P)["slot-w"]
    assert row["scripts"] == SK.WINDOWS_SCRIPTS_RELEASE and row["studio_version"] == "0.704.0.7040123"
    assert "scripts_behind" not in row


def test_a_slot_id_starting_with_idle_or_busy_still_parses(monkeypatch):
    """Review fix: status's first line names the slot; an id such as idle-1 or busybox ended
    the read there (nothing read, the slot flagged as having no release mark)."""
    for sid in ("idle-1", "busybox", "idle", "busy"):
        text = STATUS.format(scripts="0.181.349").replace("slot-w (Windows)", f"{sid} (Windows)")
        assert text.startswith(f"{sid} (Windows): ")
        assert SK.parse_status(text) == {"studio_version": "0.704.0.7040123",
                                         "scripts": "0.181.349"}, sid
        busy = text.replace("\nidle\n", "\nbusy: a gate runs (scripts: v0.0.1)\n")
        assert SK.parse_status(busy + "scripts: v0.0.2\n")["scripts"] == "0.181.349"
    # through the upkeep: a slot named idle-1
    c, P = _world({"idle-1": dict(WIN)})
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, STATUS.format(
        scripts=SK.WINDOWS_SCRIPTS_RELEASE).replace("slot-w (Windows)", "idle-1 (Windows)")))],
        []))
    _quiet(monkeypatch)
    _round(c, P)
    row = SK.view(c, P)["idle-1"]
    assert row["scripts"] == SK.WINDOWS_SCRIPTS_RELEASE and "scripts_behind" not in row
    assert row["studio_version"] == "0.704.0.7040123"


RED = {"level": "red", "ts": 5.0,
       "rows": [{"label": "CPU cores", "have": "8", "level": "ok", "text": ""},
                {"label": "RAM", "have": "8 GB", "level": "red", "text": "below the minimum"},
                {"label": "Disk size", "have": "100 GB", "level": "red", "text": "below"},
                {"label": "GPU", "have": "none found", "level": "yellow", "text": ""}]}


def test_words_name_the_low_spec_rows(monkeypatch):
    """Review fix: the board and the Lead see a red or yellow spec check by its rows."""
    c, P = _world({"slot-w": dict(WIN)})
    monkeypatch.setattr(SK, "_run", _runner([
        ("specs-result.json", (0, json.dumps(RED))),
        ("foundry-slot status", (0, STATUS.format(scripts=SK.WINDOWS_SCRIPTS_RELEASE)))], []))
    _quiet(monkeypatch)
    _round(c, P)
    w = SK.words(SK.view(c, P)["slot-w"])
    assert w.endswith("specs red: RAM, Disk size"), w
    yellow = {"level": "yellow", "rows": [{"label": "RAM", "level": "yellow"},
                                          {"label": "GPU", "level": "ok"}]}
    assert SK.words({"specs": yellow}) == "specs yellow: RAM"
    assert SK.words({"specs": {"level": "ok", "rows": RED["rows"]}}) == ""


def test_the_windows_scripts_release_moves_when_the_scripts_change():
    """What a Windows slot gets from its installer, hashed: its scripts (contrib/studio-slot/
    windows, copied by install\\slot.ps1) and the installer itself (install/slot.ps1,
    install/slot-keys-win.py: rerunning it is the fix for a change there too). When any of them
    changes, slotkeep.WINDOWS_SCRIPTS_RELEASE moves to the release that changes it (every slot
    with an older mark is then told to run the installer's -Repair)."""
    import hashlib
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    files = [x for x in (root / "contrib" / "studio-slot" / "windows").rglob("*") if x.is_file()]
    files += [root / "install" / "slot.ps1", root / "install" / "slot-keys-win.py"]
    assert all(p.is_file() for p in files)
    h = hashlib.sha256()
    for rel, p in sorted((p.relative_to(root).as_posix(), p) for p in files):
        h.update(rel.encode() + b"\0" + p.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    got = h.hexdigest()
    assert got == WINDOWS_SCRIPTS_SHA256, (
        "contrib/studio-slot/windows, install/slot.ps1 or install/slot-keys-win.py changed: "
        "move WINDOWS_SCRIPTS_RELEASE and update this hash (foundry_coordinator/slotkeep.py "
        "WINDOWS_SCRIPTS_RELEASE and WINDOWS_SCRIPTS_INPUTS_RELEASE here to this release, "
        f"WINDOWS_SCRIPTS_SHA256 to {got})")
    assert SK.WINDOWS_SCRIPTS_RELEASE == WINDOWS_SCRIPTS_INPUTS_RELEASE


# the inputs' hash at v0.181.351 (the test prints the new one when they change)
WINDOWS_SCRIPTS_SHA256 = "f00d28f7ffe601481ed11177ea40b11267df5f7cd880733e460d7261e9417c09"
WINDOWS_SCRIPTS_INPUTS_RELEASE = "0.181.388"


def test_the_board_keeps_a_busy_seats_sprint_line_under_its_upkeep():
    """Review fix (board.text): the upkeep line is its own; a busy seat keeps its sprint line
    and an idle seat without a reading prints no "None None" line."""
    from foundry_coordinator import board
    b = {"project": "crash", "ts": 0, "seats": [
        {"seat": "slot-w", "kind": "slot", "idle": False, "sprint": "FIN-4a", "state": "running",
         "phase": "gate", "minutes": 12, "doing": "the gate runs",
         "upkeep": "disk 41%, specs red: RAM"},
        {"seat": "slot-3", "kind": "slot", "idle": True, "why": "no lane is bound to it"},
        {"seat": "slot-4", "kind": "slot", "idle": True, "why": "nothing is ready",
         "auto": "automatic start is off", "upkeep": "disk 12%"}]}
    out = board.text(b)
    lines = out.splitlines()
    i = next(n for n, x in enumerate(lines) if x.strip().startswith("slot-w"))
    assert "FIN-4a  running/gate  for 12 min  the gate runs" in lines[i]
    assert lines[i + 1].strip() == "disk 41%, specs red: RAM"
    assert "None" not in out
    j = next(n for n, x in enumerate(lines) if x.strip().startswith("slot-3"))
    assert lines[j].strip() == "slot-3        idle: no lane is bound to it"
    assert lines[j + 1].strip().startswith("slot-4")        # nothing printed under it
    k = next(n for n, x in enumerate(lines) if x.strip().startswith("slot-4"))
    assert [x.strip() for x in lines[k + 1:k + 3]] == ["automatic start is off", "disk 12%"]


def test_a_windows_slot_without_the_studio_gate_is_read_too(monkeypatch):
    c, P = _world({"slot-w": {**WIN, "studio_gate": False}})
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot status", (0, STATUS.format(scripts="0.181.340")))], seen))
    _quiet(monkeypatch)
    _round(c, P)
    assert len(_status_runs(seen)) == 1
    assert SK.view(c, P)["slot-w"]["scripts"] == "0.181.340"


def test_a_busy_windows_slot_and_a_linux_slot_are_not_asked(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot status", (0, STATUS.format(scripts="0.181.340")))], seen))
    _quiet(monkeypatch, idle=False)
    _round(c, P)
    assert not _status_runs(seen)
    assert "studio_version" not in (SK.view(c, P).get("slot-w") or {})
    # a Linux slot, idle: never (its image and Foundry are read as before)
    c, P = _world({"slot-2": dict(REMOTE)})
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, "x"))], seen))
    _quiet(monkeypatch)
    _round(c, P)
    assert seen and not _status_runs(seen)
    row = SK.view(c, P).get("slot-2") or {}
    assert not {"studio_version", "scripts", "scripts_behind"} & set(row)
    # a Windows slot on this PC (no host): not remote, not asked
    c, P = _world({"slot-w": {**WIN, "host": ""}})
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, "x"))], seen))
    _round(c, P)
    assert not _status_runs(seen)
    # ... and never told its scripts have no release mark (review fix: it was asked, read {})
    assert not {"scripts_behind", "status_at", "status_stale"} & set(SK.view(c, P).get("slot-w") or {})


# ------------------------------------------------------------------ control.py's slot keys

def test_the_heartbeats_slots_block_carries_the_new_keys_for_windows_only(monkeypatch):
    c, P = _world({"slot-w": dict(WIN), "slot-2": dict(REMOTE)})
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot status", (0, STATUS.format(scripts="0.181.340")))], []))
    _quiet(monkeypatch)
    _round(c, P)
    from foundry_coordinator.control import ControlChannel
    me = type("X", (), {"c": c, "store": c.store, "clock": c.clock})()
    tm = type("TM", (), {"status": lambda self, P: {"tracks": []},
                         "main_of": lambda self, P: P})()
    st = ControlChannel._track_status_of(me, tm, P)
    w = st["slots"]["slot-w"]
    assert w["studio_version"] == "0.704.0.7040123" and w["scripts"] == "0.181.340"
    assert w["scripts_behind"].startswith("slot scripts v0.181.340, these need v")
    assert w["os"] == "windows"
    lin = st["slots"]["slot-2"]
    assert not {"studio_version", "scripts", "scripts_behind"} & set(lin)


# ------------------------------------------------------------------ slot-keep image

def test_slot_keep_image_refuses_a_windows_slot_naming_the_installer(monkeypatch, capsys):
    from foundry_coordinator import cli
    import subprocess as real_sp
    monkeypatch.setattr(real_sp, "run", lambda *a, **k: pytest.fail("nothing runs"))
    monkeypatch.setattr(SK, "_run", lambda *a, **k: pytest.fail("nothing runs"))
    c, P = _world({"slot-w": dict(WIN)})
    args = type("A", (), {"project": "crash", "kcmd": "image", "slot": "slot-w", "yes": True,
                          "version": ""})()
    assert cli._slot_keep_cmd(c, args) == 2
    out = capsys.readouterr().out
    assert ("a Windows slot has no image: its tools' pins move when install\\slot.ps1 "
            "runs again on it (as its administrator)") in out
    assert out.startswith("slot-w: ")
    assert "only a remote Linux slot" not in out
    # a slot on this PC (Linux, a container): the text as before
    c, P = _world({"slot-1": {"container": "au-slot-1"}})
    args.slot = "slot-1"
    assert cli._slot_keep_cmd(c, args) == 2
    assert "slot-1: image: only a remote Linux slot (setup-host.sh) has one" in capsys.readouterr().out


def test_nothing_reaches_the_lanes_account(monkeypatch):
    """The status and the spec read are the admin's upkeep (D60): never as the lanes account."""
    c, P = _world({"slot-w": dict(WIN)})
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot status", (0, STATUS.format(scripts="0.181.340")))], seen))
    _quiet(monkeypatch)
    _round(c, P)
    assert _status_runs(seen)
    assert not [a for a, _ in seen if "slotlanes@10.0.0.7" in a]
