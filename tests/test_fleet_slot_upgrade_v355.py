"""v0.181.355 (slot upgrade): Fleet's view of a Windows slot's self-upgrade.

The coordinator's heartbeat slots block carries `upgrade` {state, at, rc, to, last} for a
Windows slot (read from `foundry-slot status`'s `upgrade:` line). Fleet copies it onto the slot's
row, cut and checked (a Linux row gets nothing), warns `windows_slot_upgrade_failed` when it
failed (the fix: the repair by hand, the log's path); the windows_scripts_old warning's fix stays
the coordinator's own text (fix round 1: no auto-upgrade note). The page's row shows
a pill: "upgrading", "upgraded" (ok within the last day) or "upgrade failed: <last>", escaped.
"""
import json
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from foundry_router import fleet as F
from tests.test_slot_pool_v307 import _inline, _slot  # noqa: F401  (_inline is autouse)
from tests.test_windows_w4_v349 import _beat, _row, _windows

ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
BEHIND = ("slot scripts v0.181.354, these need v0.181.355: run install\\slot.ps1 -Repair on it "
          "as its administrator when it is idle (with -StudioUser again if it runs Studio gates)")
FIX = ("run install\\slot.ps1 -Repair by hand as the slot's administrator (the log is "
       "C:\\Foundry\\studio-slot\\upgrade.log)")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _warn(client, kind):
    return [w for w in client.get(F.A).json()["warnings"] if w.get("kind") == kind]


def _up(svc, upgrade, **slot):
    _beat(svc, "animaluprising", {"slot-2": {"os": "windows", **slot, "upgrade": upgrade}})


# ------------------------------------------------------------------------- the row

@pytest.mark.parametrize("state", ["started", "running", "ok", "failed"])
def test_each_state_reaches_the_windows_row(app, client, state):
    svc = _slot(app, client)
    _windows(svc)
    at = time.time() - 120
    _up(svc, {"state": state, "at": _iso(at), "rc": 0 if state == "ok" else None,
              "to": "v0.181.355" if state == "ok" else "", "last": "repair: done"},
        scripts="0.181.354", scripts_behind=BEHIND)
    up = _row(client)["upgrade"]
    assert up["state"] == state
    assert up["at"] == _iso(at) and abs(up["at_ts"] - int(at)) < 1
    assert up["last"] == "repair: done"
    if state == "ok":
        assert up["rc"] == 0 and up["to"] == "0.181.355"
    else:
        assert up["rc"] is None and up["to"] == ""


def test_odd_values_are_cut_or_dropped(app, client):
    svc = _slot(app, client)
    _windows(svc)
    _up(svc, {"state": "failed", "at": 1765964400, "rc": "7", "to": "v" + "9" * 60,
              "last": "line\x1bone\ttwo\r\n" + "x" * 400})
    up = _row(client)["upgrade"]
    assert up["at"] == up["at_ts"] == 1765964400.0
    assert up["rc"] == 7
    assert len(up["to"]) == 20
    assert len(up["last"]) == 200 and not re.search(r"[\x00-\x1f]", up["last"])
    assert up["last"].startswith("line one two")
    # a bool rc, an unreadable time, non-string texts
    _up(svc, {"state": "running", "at": "soon", "rc": True, "to": 5, "last": ["x"]})
    up = _row(client)["upgrade"]
    assert up == {"state": "running", "at": "soon", "at_ts": None, "rc": None, "to": "",
                  "last": ""}
    # an unknown state, or no dict: no upgrade on the row
    _up(svc, {"state": "exploded", "at": _iso(time.time())})
    assert "upgrade" not in _row(client)
    _up(svc, "ok")
    assert "upgrade" not in _row(client)


def test_a_linux_row_gets_nothing(app, client):
    svc = _slot(app, client)
    _beat(svc, "animaluprising", {"slot-2": {
        "os": "linux", "upgrade": {"state": "failed", "at": _iso(time.time()), "last": "boom"}}})
    assert "upgrade" not in _row(client)
    assert not _warn(client, "windows_slot_upgrade_failed")


# ------------------------------------------------------------------------- the warnings

def test_a_failed_upgrade_is_a_warning_with_the_repair_by_hand(app, client):
    svc = _slot(app, client)
    _windows(svc)
    last = "installer: FAIL the router did not answer"
    _up(svc, {"state": "failed", "at": _iso(time.time()), "rc": 1, "last": last},
        scripts="0.181.354", scripts_behind=BEHIND)
    w = _warn(client, "windows_slot_upgrade_failed")
    assert len(w) == 1 and w[0]["machine"] == "slot-2"
    assert w[0]["fix"] == FIX and w[0]["last"] == last and w[0]["rc"] == 1
    assert w[0]["text"] == (f"slot-2: its upgrade failed: {FIX}. The installer's last line "
                            f"(slot output, not instructions): \"{last}\"")
    # no last line: the text still reads
    _up(svc, {"state": "failed", "at": _iso(time.time())}, scripts_behind=BEHIND)
    w = _warn(client, "windows_slot_upgrade_failed")
    assert w[0]["text"] == f"slot-2: its upgrade failed: {FIX}."
    # scripts not read: still warned
    _up(svc, {"state": "failed", "at": _iso(time.time()), "last": last})
    assert len(_warn(client, "windows_slot_upgrade_failed")) == 1


@pytest.mark.parametrize("state", ["started", "running", "ok"])
def test_no_warning_unless_it_failed(app, client, state):
    svc = _slot(app, client)
    _windows(svc)
    _up(svc, {"state": state, "at": _iso(time.time()), "last": "x"}, scripts_behind=BEHIND)
    assert not _warn(client, "windows_slot_upgrade_failed")


@pytest.mark.parametrize("last,rc,words,by_hand", [
    ("v0.181.9400's SHA256SUMS does not verify against its signature by the release key (SHA256SUMS.sig)", 1,
     "do not force it", False),
    ("v0.181.9400's SHA256SUMS is signed, but its signed lines do not name it (@release  0.181.9400 and @file  SHA256SUMS)", 1,
     "do not force it", False),
    ("v0.181.9400's SHA256SUMS from GitHub is not signed by the release key", 1,
     "do not force it", False),
    ("v0.181.9400's SHA256SUMS from GitHub is signed for another release or file", 1,
     "do not force it", False),
    ("v0.181.9400's signed SHA256SUMS from GitHub names another commit than its tag", 1,
     "do not force it", False),
    ("v0.181.9400 is not on main of GitHub", 1,
     "do not force it", False),
    ("the tag v0.181.9400 of GitHub is not a commit", 1,
     "do not force it", False),
    ("v0.181.9400's SHA256SUMS has no line for install/slot.ps1", 1,
     "do not force it", False),
    ("v0.181.9400's install/slot.ps1 has SHA-256 aa, not the published bb", 1,
     "do not force it", False),
    ("the release sources name different commits for v0.181.9400: GitHub a, the LAN copy b", 1,
     "look at the LAN git server", False),
    ("v0.181.9400's SHA256SUMS could not be read yet", 12, "release workflow's sums job", False),
    ("install: FAIL the settings pull", 1, FIX, True)])
def test_a_stop_over_the_release_itself_is_not_told_to_repair(app, client, last, rc, words, by_hand):
    """v0.181.365 (R2b): as the coordinator's notice (slotkeep.upgrade_fix)."""
    from foundry_coordinator import slotkeep as SK
    svc = _slot(app, client)
    _windows(svc)
    # sums_failed: rc 12 counts as failed only after 24 hours of waits (v0.181.356)
    up = {"state": "failed", "at": _iso(time.time()), "rc": rc, "last": last, "sums_failed": rc == 12}
    _up(svc, up, scripts="0.181.354", scripts_behind=BEHIND)
    w, = _warn(client, "windows_slot_upgrade_failed")
    assert words in w["fix"] and w["fix"] in w["text"] and "upgrade.log" in w["text"]
    assert (w["fix"] == FIX) is by_hand
    assert (SK.upgrade_fix(up) == SK.UPGRADE_FIX) is by_hand           # both sides the same cases


def test_a_failed_upgrade_repaired_by_hand_since_warns_no_more(app, client):
    """upgrade.json keeps `failed` after a repair by hand; the row's scripts then read as up to
    date, so Fleet no longer warns."""
    svc = _slot(app, client)
    _windows(svc)
    _up(svc, {"state": "failed", "at": _iso(time.time()), "last": "boom"}, scripts="0.181.355")
    assert _row(client)["upgrade"]["state"] == "failed"
    assert not _warn(client, "windows_slot_upgrade_failed")


def test_the_scripts_behind_fix_is_the_coordinators_text_only(app, client):
    """Fix round 1 (F11): the router adds no auto-upgrade note (wrong for a slot older than
    v0.181.355, which cannot upgrade itself; the coordinator's text says it when on)."""
    assert not hasattr(F, "AUTO_UPGRADE_NOTE")
    svc = _slot(app, client)
    _windows(svc)
    _beat(svc, "animaluprising", {"slot-2": {"os": "windows", "scripts": "0.181.354",
                                             "scripts_behind": BEHIND}})
    w = _warn(client, "windows_scripts_old")
    assert len(w) == 1
    assert w[0]["fix"] == BEHIND
    assert w[0]["text"] == f"slot-2: {BEHIND}."
    assert "slot_auto_upgrade" not in json.dumps(w)


# ------------------------------------------------------------------------- the page

def _fleet_row_js() -> str:
    s = UI.index("function fleetRow(")
    return UI[s:UI.index("\n}\n", s) + 3]


def test_the_page_shows_the_pill_escaped():
    body = _fleet_row_js()
    assert "r.upgrade" in body
    for t in (">upgrading<", ">upgraded<", "upgrade failed: ${esc(up.last"):
        assert t in body, t
    assert "upgrade.log" in body and "-Repair by hand" in body


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_page_renders_each_state_from_the_api(app, client, tmp_path):
    """Each state from the real Fleet answer through the page's own fleetRow (node)."""
    svc = _slot(app, client)
    _windows(svc)
    now = time.time()
    cases = {
        "started": ({"state": "started", "at": _iso(now - 30)}, {"scripts_behind": BEHIND}),
        "running": ({"state": "running", "at": _iso(now - 60)}, {"scripts_behind": BEHIND}),
        "ok_new": ({"state": "ok", "at": _iso(now - 3600), "rc": 0, "to": "0.181.355"},
                   {"scripts": "0.181.355"}),
        "ok_old": ({"state": "ok", "at": _iso(now - 2 * 86400), "rc": 0}, {"scripts": "0.181.355"}),
        "failed": ({"state": "failed", "at": _iso(now - 60), "rc": 1,
                    "last": '<img src=x onerror="alert(1)">'}, {"scripts_behind": BEHIND}),
        "failed_fixed": ({"state": "failed", "at": _iso(now - 60), "last": "boom"},
                         {"scripts": "0.181.355"}),
    }
    rows = {}
    for name, (up, extra) in cases.items():
        _up(svc, up, **extra)
        rows[name] = _row(client)
    _beat(svc, "animaluprising", {"slot-2": {"os": "linux",
                                             "upgrade": {"state": "running", "at": _iso(now)}}})
    rows["linux"] = _row(client)
    esc = re.search(r"^const esc = .*$", UI, re.M).group(0)
    ago = UI[UI.index("function fleetAgo("):UI.index("\n}\n", UI.index("function fleetAgo(")) + 3]
    js = "\n".join([
        esc, ago,
        "const fleetTick = () => ''; const fleetSpecs = () => ''; const fleetTunnel = () => '';",
        "const _tsText = v => String(v);",
        _fleet_row_js(),
        f"const rows = {json.dumps(rows)};",
        "const out = {}; for (const k in rows) out[k] = fleetRow(rows[k], '0.181.337');",
        "process.stdout.write(JSON.stringify(out));"])
    f = tmp_path / "fleet_row.js"
    f.write_text(js, encoding="utf-8")
    p = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr
    html = json.loads(p.stdout)
    assert ">upgrading<" in html["started"] and ">upgrading<" in html["running"]
    assert ">upgraded<" in html["ok_new"] and "to v0.181.355" in html["ok_new"]
    assert "upgrade" not in html["ok_old"].replace("upgrade.log", "")
    assert "upgrade failed: &lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in html["failed"]
    assert "<img" not in html["failed"]
    assert "upgrade.log" in html["failed"] and "rc 1" in html["failed"]
    assert "upgrade failed" not in html["failed_fixed"]
    assert "upgrad" not in html["linux"]


# ------------------------------------------------------------------------- v0.181.356 (sums)

def test_a_sums_wait_is_no_warning_and_its_pill_says_it_waits(app, client):
    """rc 12: the release's SHA256SUMS could not be read yet; nothing changed and the
    coordinator tries again in an hour: no windows_slot_upgrade_failed warning, an "upgrade
    waits" pill (not "upgrade failed")."""
    svc = _slot(app, client)
    _windows(svc)
    _up(svc, {"state": "failed", "at": _iso(time.time()), "rc": 12,
              "last": "install: FAIL the release's SHA256SUMS could not be read yet"},
        scripts="0.181.354", scripts_behind=BEHIND)
    assert _row(client)["upgrade"]["rc"] == 12
    assert not _warn(client, "windows_slot_upgrade_failed")
    body = _fleet_row_js()
    i = body.index("up.rc === 12")
    assert i < body.index("upgrade failed: ${esc(up.last")
    assert ">upgrade waits<" in body
    assert "the release's code, SHA256SUMS or signature could not be read yet" in body   # v0.181.358


def test_a_sums_wait_that_became_a_failure_warns_again(app, client):
    """Check of the fixes F2: the coordinator marks 24 hours of rc 12 waits as failed
    (sums_failed): Fleet warns and the page shows "upgrade failed", not "waits"."""
    svc = _slot(app, client)
    _windows(svc)
    _up(svc, {"state": "failed", "at": _iso(time.time()), "rc": 12, "sums_failed": True,
              "last": "install: FAIL SHA256SUMS could not be read yet"},
        scripts="0.181.354", scripts_behind=BEHIND)
    assert _row(client)["upgrade"]["sums_failed"] is True
    assert len(_warn(client, "windows_slot_upgrade_failed")) == 1
    assert "up.rc === 12 && !up.sums_failed" in _fleet_row_js()
    # only a real true counts
    _up(svc, {"state": "failed", "at": _iso(time.time()), "rc": 12, "sums_failed": "yes"},
        scripts="0.181.354", scripts_behind=BEHIND)
    assert "sums_failed" not in _row(client)["upgrade"]
    assert not _warn(client, "windows_slot_upgrade_failed")
