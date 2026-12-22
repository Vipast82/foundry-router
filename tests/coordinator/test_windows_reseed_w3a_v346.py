"""v0.181.346 (D49 W3, first half): a Windows slot running Studio gates is reseeded and its
owner's Roblox account checked, as a Linux slot is.

The slot pool runs the slot's own foundry-slot (C:/Foundry/bin, else the copy in the slot's
Foundry checkout) for the reseed and the doctor, and its own slot-checkout in between (with the
slot's longer checkout time). The upkeep's hourly account check runs there too, and again after
every Studio start (slot-proc started). A Windows slot without the Studio gate, and a Linux
slot, behave as before. (v0.181.348, D61: a Windows slot that changed users has its Studio
account reset: tests/coordinator/test_windows_studio_reset_d61_v348.py.)"""
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slotkeep as SK
from foundry_coordinator import slots as SL

ROOT = Path(__file__).resolve().parents[2]
WIN = {"os": "windows", "studio": "native", "host": "slotadmin@10.0.0.7", "studio_gate": True,
       "place_id": 333, "lanes_user": "slotlanes"}     # v0.181.347: its lanes account (D60)


@pytest.fixture(autouse=True)
def _lanes_checked(monkeypatch):
    """v0.181.351: the upkeep checked the slot's lanes account just now and read a standard
    account (tests/coordinator/test_windows_hardening_v351.py tests the check itself)."""
    from tests.coordinator.test_windows_hardening_v351 import standard_checks
    standard_checks(monkeypatch)


class Store:
    def __init__(self):
        self._meta, self.events = {}, []

    def locks(self):
        return []

    def meta(self, k):
        return self._meta.get(k)

    def set_meta(self, k, v):
        self._meta[k] = v

    def tracks(self, pid=None):
        return []

    def task(self, pid, tid):
        return None

    def event(self, pid, tid, kind, detail=None):
        self.events.append((kind, detail))
        return {"kind": kind, "detail": detail}


def _c(slot):
    P = SimpleNamespace(id="crash", profile=SimpleNamespace(
        id="crash", raw={"slots": {"slot-w": slot}}, workspace="C:/w", branch="main"))
    tracks = SimpleNamespace(main_of=lambda P: P, is_track=lambda P: False)
    c = SimpleNamespace(store=Store(), studio_calls=None, projects={"crash": P}, tracks=tracks,
                        log=lambda *a: None)
    return c, P


def _slot(**kw):
    c, P = _c({**WIN, **kw})
    return {**SL.configured(P.profile)["slot-w"], "id": "slot-w"}


def _runner(answers, seen):
    def run(argv, timeout=60, stdout=None):
        seen.append((list(argv), timeout))
        text = " ".join(str(a) for a in argv)
        for key, ans in answers:
            if key in text:
                return ans
        return 0, ""
    return run


# ------------------------------------------------------------------ the slot pool

def test_a_windows_slot_with_the_studio_gate_is_reseeded():
    c, P = _c(dict(WIN))
    SP.assigned(c, P, "slot-w", "victor", reseed=True)
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    assert len(started) == 1 and started[0][0]["id"] == "slot-w"
    assert SP.reseeds(c.store, "crash")["slot-w"]["state"] == "reseeding"


def test_a_windows_slot_without_the_studio_gate_stays_manual():
    for cfg in ({**WIN, "studio_gate": False}, {k: v for k, v in WIN.items() if k != "studio_gate"}):
        c, P = _c(cfg)
        SP.assigned(c, P, "slot-w", "victor", reseed=True)
        started = []
        SP.tick(c, P, start=lambda fn, args: started.append(args))
        rec = SP.reseeds(c.store, "crash")["slot-w"]
        assert not started and rec["state"] == "manual"
        assert "runs no Studio gate (its installer ran without -StudioUser)" in rec["detail"]
        assert SP.blocked(c.store, "crash", "slot-w") == ""


def test_a_windows_slot_without_the_studio_gate_that_changed_users_is_not_signed_out():
    # v0.181.348 (D61): one with Studio gates and a lanes account is reset by Foundry
    c, P = _c({**WIN, "studio_gate": False, "signin_id": "abc123", "roblox_user": 42,
               "signin_owner": "son"})
    SP.tick(c, P, start=lambda fn, args: pytest.fail("no reseed for a user change"))
    rec = SP.reseeds(c.store, "crash")["slot-w"]
    assert rec["state"] == "needs_signin" and "is not signed out by Foundry" in rec["detail"]
    assert "-StudioUser and -LanesUser" in rec["detail"]
    assert SP.blocked(c.store, "crash", "slot-w")


def test_the_worker_runs_the_windows_slots_own_commands(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: ok project=crash game=crash")),
        ("slot-checkout", (0, "SLOT-CHECKOUT abc OK (first checkout)")),
        ("foundry-slot doctor", (0, "ok relay: answers\nok place: 333\nok http: on")),
    ], seen))
    monkeypatch.setattr(SK, "keep_fresh", lambda slot, ws, br, since=0: {"ok": True, "detail": ""})
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    box = {}
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert box.get("ok"), box
    argvs = [a for a, _ in seen]
    assert argvs[0][-2:] == ["slotadmin@10.0.0.7", "C:/Foundry/bin/foundry-slot reseed --slot "
                             "slot-w --project crash --game crash"]
    co = next((a, t) for a, t in seen if "slot-checkout" in " ".join(a))
    assert co[0][-1] == "C:/Foundry/bin/slot-checkout slot/_keep --expect-project crash"
    assert co[1] == 2100 + 300                # a Windows slot's first checkout takes longer
    doc = next(a for a, _ in seen if "doctor" in " ".join(a))
    assert doc[-1] == "C:/Foundry/bin/foundry-slot doctor --slot slot-w --project crash --place-id 333"


def test_a_linux_slots_reseed_checkout_is_unchanged(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("slot-checkout", (0, "SLOT-CHECKOUT abc OK"))], seen))
    monkeypatch.setattr(SK, "keep_fresh", lambda slot, ws, br, since=0: {"ok": True, "detail": ""})
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    lin = {"container": "studio-slot", "host": "studio@h", "foundry_host_dir": "/srv/studio-slot/foundry",
           "game_push_url": "ssh://studio@h/srv/studio-slot/crash.git", "id": "slot-2",
           "checkout_timeout_s": 2000}            # a longer gate checkout: not the reseed's
    SP._reseed_work(lin, "crash", "C:/w", "main", {})
    co = next((a, t) for a, t in seen if "slot-checkout" in " ".join(a))
    assert co[0][-1] == "docker exec studio-slot slot-checkout slot/_keep --expect-project crash"
    assert co[1] == SP.STEP_TIMEOUT_S["checkout"]


def test_a_windows_relay_failure_is_a_host_error_not_a_sign_in(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: ok")),
        ("foundry-slot doctor", (1, "FAIL relay: the Studio account's Foundry Client does not "
                                    "answer (no relay)")),
    ], seen))
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    box = {"acct": {"roblox_user": 42, "owner": "son"}}
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert "signin" not in box and "does not answer" in box["error"]


def test_an_older_windows_slot_runs_the_foundry_checkouts_copy(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("bash C:/Foundry/studio-slot/foundry/contrib/studio-slot/windows/foundry-slot "
         "--root C:/Foundry/studio-slot", (0, "idle")),
        ("C:/Foundry/bin/foundry-slot", (127, "bash: C:/Foundry/bin/foundry-slot: No such file "
                                              "or directory")),
    ], seen))
    assert SP._foundry_slot(_slot(), ["idle"], 60) == (0, "idle")
    # foundry-slot's own output naming a missing file (a relay file, a push's tail) is its
    # answer: never run a second time
    seen.clear()
    monkeypatch.setattr(SK, "_run", _runner([
        ("C:/Foundry/bin/foundry-slot", (1, "FAIL relay: [Errno 2] No such file or directory: "
                                            "'C:/Foundry/studio-slot/relay/mcp-relay.json'"))],
        seen))
    rc, out = SP._foundry_slot(_slot(), ["doctor", "--push"], 60)
    assert rc == 1 and out.startswith("FAIL relay") and len(seen) == 1
    seen.clear()
    monkeypatch.setattr(SK, "_run", _runner([("C:/Foundry/bin/foundry-slot", (127, "bash: "
                                              "/usr/bin/git: No such file or directory"))], seen))
    assert SP._foundry_slot(_slot(), ["idle"], 60)[0] == 127 and len(seen) == 1
    assert "older than this coordinator" in SP._host_error(
        2, "foundry-slot: unknown option: --x", {"os": "windows"})
    # v0.181.354 (C-13): exit 127 with the shell's own "not found" naming foundry-slot
    assert "install\\slot.ps1" in SP._host_error(
        127, "bash: C:/Foundry/bin/foundry-slot: No such file or directory", {"os": "windows"})
    assert "setup-host.sh" in SP._host_error(
        127, "bash: line 1: foundry-slot: command not found", {"os": "linux"})


# ------------------------------------------------------------------ the upkeep

def test_the_windows_slots_studio_start_is_read(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([("slot-proc started", (0, "2026-12-16T02:26:18Z\n"))],
                                            seen))
    assert SK.read_image(_slot()) == {"started": "2026-12-16T02:26:18Z"}
    assert seen[0][0][-1] == "C:/Foundry/bin/slot-proc started 'RobloxStudioBeta[.]exe'"
    seen.clear()
    monkeypatch.setattr(SK, "_run", _runner([("slot-proc started", (10, ""))], seen))
    assert SK.read_image(_slot()) == {}
    seen.clear()
    assert SK.read_image(_slot(studio_gate=False)) == {} and not seen


def test_the_hourly_account_check_runs_on_a_windows_slot(monkeypatch):
    for gate, want in ((True, 1), (False, 0)):
        c, P = _c({**WIN, "studio_gate": gate, "roblox_user": 4242})
        c.clock = lambda: 1000.0
        seen = []
        monkeypatch.setattr(SK, "read_disk", lambda s: {})
        monkeypatch.setattr(SK, "read_foundry", lambda s: {"started": "2026-12-16T02:00:00Z"})
        monkeypatch.setattr(SK, "read_specs", lambda s: {})
        # v0.181.349 (D49 W4): an idle remote Windows slot's status is read too (over ssh)
        monkeypatch.setattr(SK, "read_status", lambda s: {})
        monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
        monkeypatch.setattr(SK, "idle", lambda c_, P_, sid: True)
        monkeypatch.setattr(SP, "_foundry_slot", lambda s, args, t: seen.append(args)
                            or (1, "FAIL account: Studio is signed in as Roblox user 99"))
        SK.tick(c, P, start=lambda fn, args: fn(*args))
        SK.tick(c, P, start=lambda fn, args: fn(*args))
        assert len(seen) == want
        if want:
            assert "--account-only" in seen[0]
            assert SP.reseeds(c.store, "crash")["slot-w"]["state"] == "needs_signin"


def test_the_windows_busy_check_sees_a_lanes_relay_connector():
    w = SL.busy_guard({**_slot()})
    assert "foundry_client[.]mcp_relay +connect" in w
    lin = SL.busy_guard({"container": "studio-slot", "foundry_host_dir": "/srv/studio-slot/foundry"})
    assert "mcp_relay" not in lin                # a Linux slot's check is unchanged
    # the Windows foundry-slot matches the same processes as the coordinator's check
    script = (ROOT / "contrib/studio-slot/windows/foundry-slot").read_text(encoding="utf-8")
    assert f"BUSY_PATTERN='{SL.WINDOWS_BUSY_PATTERN}'" in script


def test_the_installer_puts_foundry_slot_and_slot_secrets_on_the_slot():
    ps = (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")
    assert '"foundry-slot", "slot-secrets", "studio-reset.ps1", "account-setup.ps1") {' in ps      # v0.181.348
    assert '"FOUNDRY_URL=$Router`nFOUNDRY_TLS_FINGERPRINT=$pinned`n"' in ps
    # slot.env is written after the fingerprint is known
    assert ps.index("$pinned = [string](Invoke-Helper") < ps.index('"FOUNDRY_URL=$Router')


def test_a_relay_that_never_answers_reads_as_studio_down_after_half_an_hour(monkeypatch):
    """Review: a lasting relay: failure (the Studio account not signed in to its desktop) was
    "not read" for ever; it now counts as Studio not answering."""
    from tests.coordinator.test_gap_slots_v337 import _keep
    from tests.coordinator.test_slot_reseed_v308 import REMOTE
    c, P, seen = _keep({**REMOTE, "roblox_user": 4242}, monkeypatch,
                       (1, "FAIL relay: the Studio account's Foundry Client does not answer"))
    st = c._slotkeep["crash"]["slot-2"]
    assert st["unread"] == 1 and st["account"] == "not read"
    for n in (2, 3):
        c.now = 1000.0 + n * (SK.CHECK_EVERY_S + 1)
        SK.tick(c, P, start=lambda fn, args: fn(*args))
        SK.tick(c, P, start=lambda fn, args: fn(*args))
    rec = SP.reseeds(c.store, "crash")["slot-2"]
    assert rec["state"] == "needs_signin" and "has not answered for 30 minutes" in rec["detail"]


def test_the_doctor_of_a_pushing_windows_slot_gets_more_time(monkeypatch):
    """v0.181.347 (D60): the admin's doctor runs without the push, then push-check runs it as
    the lanes account, with the push's time."""
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: ok")),
        ("slot-checkout", (0, "SLOT-CHECKOUT abc OK (sync mcp_push)")),
        ("foundry-slot doctor", (0, "ok relay: answers")),
        ("foundry-slot push-check", (0, "ok push: pushed")),
    ], seen))
    monkeypatch.setattr(SK, "keep_fresh", lambda slot, ws, br, since=0: {"ok": True, "detail": ""})
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    box = {"sync": "mcp_push"}
    SP._reseed_work(_slot(), "crash", "C:/w", "main", box)
    assert box.get("ok"), box
    doc = next((a, t) for a, t in seen if " doctor " in " ".join(a))
    assert doc[0][-1].endswith("doctor --slot slot-w --project crash --place-id 333")
    assert "slotadmin@10.0.0.7" in doc[0] and doc[1] == SP.STEP_TIMEOUT_S["doctor"]
    chk = next((a, t) for a, t in seen if "push-check" in " ".join(a))
    assert chk[0][-1].endswith("push-check --slot slot-w --push --place-id 333")
    assert "slotlanes@10.0.0.7" in chk[0] and "slotadmin@10.0.0.7" not in chk[0]
    assert chk[1] == SP.STEP_TIMEOUT_S["doctor"] + 720 + 300
    assert "ok push: pushed" in box["doctor"]


def test_a_local_container_slot_keeps_its_manual_text():
    from tests.coordinator.test_slot_reseed_v308 import REMOTE
    c, P = _c({**REMOTE, "host": ""})                  # a container on this PC
    SP.assigned(c, P, "slot-w", "victor", reseed=True)
    SP.tick(c, P, start=lambda fn, args: pytest.fail("not reseeded"))
    assert SP.reseeds(c.store, "crash")["slot-w"]["detail"] == (
        "this slot is not reseeded by Foundry (Windows, or a container on this PC): open the "
        "game's TEST place in its Studio yourself")
