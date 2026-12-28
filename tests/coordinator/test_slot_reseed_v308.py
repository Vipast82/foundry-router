"""v0.181.308: a slot moved to a project is reseeded for its game before the project uses it
(slot_pool.py tick/_reseed_work; plan 8.2 steps 4-5), the slot doctor's answer goes to the
router in the heartbeat, and a gate on a slot that serves another project is refused
(slot-checkout --expect-project; plan 8.2 "Defence in depth")."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slotkeep as SK
from foundry_coordinator import slots as SL

ROOT = Path(__file__).resolve().parents[2]
SLOT_DIR = ROOT / "contrib" / "studio-slot"


class Store:
    def __init__(self):
        self._meta, self._tracks, self.events = {}, [], []

    def locks(self):
        return []

    def meta(self, k):
        return self._meta.get(k)

    def set_meta(self, k, v):
        self._meta[k] = v

    def tracks(self, pid=None):
        return list(self._tracks)

    def task(self, pid, tid):
        return None

    def event(self, pid, tid, kind, detail=None):
        self.events.append((kind, detail))
        return {"kind": kind, "detail": detail}


def _c(slot=None):
    slots = {} if slot is None else {"slot-2": slot}
    P = SimpleNamespace(id="crash", profile=SimpleNamespace(
        id="crash", raw={"slots": slots}, workspace="C:/w", branch="main"))
    store = Store()
    tracks = SimpleNamespace(main_of=lambda P: P, is_track=lambda P: False)
    c = SimpleNamespace(store=store, studio_calls=None, projects={"crash": P}, tracks=tracks,
                        log=lambda *a: None)
    return c, P


REMOTE = {"container": "studio-slot", "host": "studio@h", "place_id": 333,
          "game_push_url": "ssh://studio@h/srv/studio-slot/crash.git",
          "foundry_host_dir": "/srv/studio-slot/foundry"}


def test_a_moved_slot_waits_for_its_reseed_before_it_is_used():
    from foundry_coordinator import slotfill
    c, P = _c(REMOTE)
    assert slotfill.free_slots(c, P) == ["slot-2"]
    r = SP.assigned(c, P, "slot-2", "victor", from_project="animaluprising", reseed=True)
    assert "reseed next" in r["detail"]
    assert SP.reseeds(c.store, "crash")["slot-2"]["state"] == "waiting"
    assert "not ready for crash" in SP.blocked(c.store, "crash", "slot-2")
    assert slotfill.free_slots(c, P) == []
    # a slot given back (no reseed) is usable at once
    c2, P2 = _c(REMOTE)
    SP.assigned(c2, P2, "slot-2", "slot pool", from_project="crash")
    assert SP.blocked(c2.store, "crash", "slot-2") == "" and not SP.reseeds(c2.store, "crash")


def test_the_tick_waits_for_the_settings_then_reseeds_and_reports_ready():
    c, P = _c(None)
    SP.assigned(c, P, "slot-2", "victor", reseed=True)
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    assert not started and SP.reseeds(c.store, "crash")["slot-2"]["state"] == "waiting"
    P.profile.raw["slots"]["slot-2"] = dict(REMOTE)            # the config pull brought it
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    assert len(started) == 1
    slot, pid, ws, branch, box = started[0]
    assert slot["id"] == "slot-2" and pid == "crash" and ws == "C:/w" and branch == "main"
    assert SP.reseeds(c.store, "crash")["slot-2"]["state"] == "reseeding"
    SP.tick(c, P, start=lambda fn, args: started.append(args))      # still working
    assert len(started) == 1
    box.update(ok=True, doctor=["ok container: up", "ok place: 333"], done=1)
    out = SP.tick(c, P, start=lambda fn, args: started.append(args))
    st = SP.reseeds(c.store, "crash")["slot-2"]
    assert st["state"] == "ready" and st["doctor"][-1] == "ok place: 333"
    assert out and out[0]["kind"] == "slot_reseeded"
    assert SP.blocked(c.store, "crash", "slot-2") == ""
    assert SP.status(c.store, ["crash", "other"]) == {"crash": {"slot-2": {
        k: st[k] for k in ("state", "detail", "ts", "step", "doctor")}}}


def test_a_failed_reseed_shows_the_doctors_reason_and_is_tried_again_later(monkeypatch):
    c, P = _c(dict(REMOTE))
    SP.assigned(c, P, "slot-2", "victor", reseed=True)
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    started[0][-1].update(error="slot doctor: http: HTTP requests are off", step="doctor", done=1)
    out = SP.tick(c, P, start=lambda fn, args: started.append(args))
    st = SP.reseeds(c.store, "crash")["slot-2"]
    assert st["state"] == "error" and "HTTP requests are off" in st["detail"]
    assert out[0]["kind"] == "slot_reseed_failed"
    assert "not ready" in SP.blocked(c.store, "crash", "slot-2")
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    assert len(started) == 1                                         # not before RETRY_ERROR_S
    monkeypatch.setattr(SP, "RETRY_ERROR_S", 0)
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    assert len(started) == 2


def test_a_windows_or_local_slot_is_reseeded_by_hand():
    c, P = _c({"container": "", "host": "victor@pc", "os": "windows"})
    SP.assigned(c, P, "slot-2", "victor", reseed=True)
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    assert not started
    assert SP.reseeds(c.store, "crash")["slot-2"]["state"] == "manual"
    assert SP.blocked(c.store, "crash", "slot-2") == ""


def test_a_release_drops_the_reseed_and_a_running_reseed_refuses_the_release():
    c, P = _c(dict(REMOTE))
    SP.assigned(c, P, "slot-2", "victor", reseed=True)
    SP.set_reseed(c.store, "crash", "slot-2", state="reseeding")
    with pytest.raises(SP.SlotPoolError, match="being reseeded"):
        SP.release(c, P, "slot-2", "victor", to_project="other")
    SP.set_reseed(c.store, "crash", "slot-2", state="error")
    SP.release(c, P, "slot-2", "victor", to_project="other")
    assert "slot-2" not in SP.reseeds(c.store, "crash")


def _runner(answers, seen):
    def run(argv, timeout=60, stdout=None):
        seen.append(list(argv))
        text = " ".join(str(a) for a in argv)
        for key, ans in answers:
            if key in text:
                return ans
        return 0, ""
    return run


def test_the_worker_runs_reseed_push_checkout_and_doctor(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: ok project=crash game=crash")),
        ("slot-checkout", (0, "SLOT-CHECKOUT abc OK (first checkout)")),
        ("foundry-slot doctor", (0, "ok container: up\nok place: 333\nok http: on")),
    ], seen))
    monkeypatch.setattr(SK, "keep_fresh", lambda slot, ws, br, since=0: {"ok": True, "detail": ""})
    leases = []
    monkeypatch.setattr(SK, "lease", lambda slot, busy, why="", owner="": leases.append(busy) or True)
    box = {}
    SP._reseed_work({**REMOTE, "id": "slot-2"}, "crash", "C:/w", "main", box)
    assert box.get("ok") and box["doctor"] == ["ok container: up", "ok place: 333", "ok http: on"]
    assert leases == [True, False]               # the host sees the reseed until it ends
    texts = [" ".join(a) for a in seen]
    assert any("foundry-slot reseed --slot slot-2 --project crash --game crash" in t for t in texts)
    assert any("slot-checkout slot/_keep" in t for t in texts)
    assert any("doctor --slot slot-2 --project crash --place-id 333" in t for t in texts)


@pytest.mark.parametrize("answers, key, want", [
    ([("foundry-slot reseed", (3, "busy: gate S1 (until 14:05)"))], "busy", "busy: gate S1"),
    ([("foundry-slot reseed", (1, "foundry-slot: docker compose up failed"))], "error",
     "compose up failed"),
    ([("slot-checkout", (1, "fatal: no such ref"))], "error", "slot-checkout"),
    ([("foundry-slot doctor", (1, "ok container: up\nFAIL place: Studio has place 111 open, not 333"))],
     "error", "Studio has place 111 open"),
])
def test_the_worker_reports_busy_and_failures(monkeypatch, answers, key, want):
    seen = []
    base = [("slot-checkout", (0, "SLOT-CHECKOUT abc OK")),
            ("foundry-slot doctor", (0, "ok container: up"))]
    monkeypatch.setattr(SK, "_run", _runner(answers + base, seen))
    monkeypatch.setattr(SK, "keep_fresh", lambda slot, ws, br, since=0: {"ok": True, "detail": ""})
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    box = {}
    SP._reseed_work({**REMOTE, "id": "slot-2"}, "crash", "C:/w", "main", box)
    assert want in box[key] and "done" in box and not box.get("ok")


def test_an_old_host_script_falls_back_to_the_image_checkout_copy(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("bash /srv/studio-slot/image-src/contrib/studio-slot/proxmox/foundry-slot.sh",
         (0, "reseed: ok")),
        ("foundry-slot reseed", (2, "foundry-slot: unknown option: --project (see --help)")),
    ], seen))
    rc, out = SP._foundry_slot({**REMOTE, "id": "slot-2"}, ["reseed", "--project", "crash"], 60)
    assert rc == 0 and out == "reseed: ok"
    assert "--root /srv/studio-slot" in " ".join(seen[-1])
    assert "older than v0.181.308" in SP._host_error(2, "foundry-slot: unknown option: --project")


def test_the_gate_refuses_a_slot_that_serves_another_project(monkeypatch):
    calls = []

    def docker(c, script, timeout=None, stdout=None):
        calls.append(script)
        return subprocess.CompletedProcess([], 9, b"SLOT-GUARD this slot serves animaluprising, "
                                                  b"not crash: it was moved\n")
    monkeypatch.setattr(SL, "_docker", docker)
    monkeypatch.setenv("FOUNDRY_SLOT_PROJECT", "crash")
    a = SimpleNamespace(container="c", slot_repo="/home/studio/work/crash", head="abc123",
                        task="T1", checkout_timeout=60, pipeline=["pipeline"], foundry="/f",
                        path_prefix="", worktree="C:/w")
    assert SL._run_gate(a, {"host": "", "container": "c"}) == 3
    assert calls[0] == "slot-checkout abc123 --expect-project crash"


def test_the_gate_command_is_unchanged_without_a_project(monkeypatch):
    calls = []
    monkeypatch.setattr(SL, "_docker", lambda c, s, timeout=None, stdout=None: calls.append(s)
                        or subprocess.CompletedProcess([], 1, b""))
    monkeypatch.delenv("FOUNDRY_SLOT_PROJECT", raising=False)
    a = SimpleNamespace(container="c", slot_repo="/r", head="abc123", task="T1",
                        checkout_timeout=60, pipeline=[], foundry="/f", path_prefix="",
                        worktree="C:/w")
    SL._run_gate(a, {"host": "", "container": "c"})
    assert calls[0] == "slot-checkout abc123"


def test_slot_gates_name_their_project():
    import inspect
    from foundry_coordinator import studio_calls
    assert '{"FOUNDRY_SLOT_PROJECT": P.id} if self._slot(P) is not None' in \
        inspect.getsource(studio_calls)


def _bash():
    for b in ("bash", r"C:\Program Files\Git\bin\bash.exe"):
        try:
            subprocess.run([b, "-c", "true"], capture_output=True, timeout=30, check=True)
            return b
        except (OSError, subprocess.SubprocessError):
            continue
    pytest.skip("no bash")


def test_slot_checkout_refuses_another_project():
    b = _bash()
    env = {**os.environ, "SLOT_PROJECT": "animaluprising", "PATH": os.environ.get("PATH", "")}
    r = subprocess.run([b, str(SLOT_DIR / "slot-checkout.sh"), "abc", "--expect-project", "crash"],
                       capture_output=True, timeout=60, env=env)
    out = r.stdout.decode("utf-8", "replace")
    assert r.returncode == 9 and out.startswith("SLOT-GUARD this slot serves animaluprising, not crash")


@pytest.mark.parametrize("args, want", [
    (["reseed"], "reseed needs --project"),
    (["reseed", "--project", "Bad Id"], "--project takes a project id"),
    (["reseed", "--project", "crash", "--game", "../x"], "--game takes a folder name"),
    (["doctor", "--place-id", "12x"], "--place-id takes a number"),
])
def test_foundry_slot_checks_the_new_options(args, want):
    b = _bash()
    r = subprocess.run([b, str(SLOT_DIR / "proxmox" / "foundry-slot.sh")] + args,
                       capture_output=True, timeout=60)
    assert r.returncode == 2 and want in r.stderr.decode("utf-8", "replace")


def test_foundry_slot_has_reseed_and_doctor():
    s = (SLOT_DIR / "proxmox" / "foundry-slot.sh").read_text(encoding="utf-8")
    for needle in ("reseed() {", "doctor() {", 'git init -q --bare "$ROOT/$game.git"',
                   "envset FOUNDRY_PROJECT", "envset SLOT_GAME", "DOCTOR-$nonce place=",
                   "HttpEnabled", "exit 3"):
        assert needle in s, needle


def test_check_again_and_use_anyway():
    c, P = _c(dict(REMOTE))
    SP.assigned(c, P, "slot-2", "victor", reseed=True)
    SP.set_reseed(c.store, "crash", "slot-2", state="error", detail="slot doctor: x",
                  doctor=["FAIL x"])
    SP.assigned(c, P, "slot-2", "victor", retry=True)
    st = SP.reseeds(c.store, "crash")["slot-2"]
    assert st["state"] == "waiting" and st["doctor"] == []
    SP.assigned(c, P, "slot-2", "victor", accept=True)
    assert SP.reseeds(c.store, "crash")["slot-2"]["state"] == "manual"
    assert SP.blocked(c.store, "crash", "slot-2") == ""
    SP.set_reseed(c.store, "crash", "slot-2", state="reseeding")
    with pytest.raises(SP.SlotPoolError, match="being reseeded now"):
        SP.assigned(c, P, "slot-2", "victor", accept=True)


def test_the_control_order_passes_reseed_retry_and_accept():
    from foundry_coordinator import control as C
    c, P = _c(dict(REMOTE))
    reports = []
    bridge = C.ControlChannel.__new__(C.ControlChannel)
    bridge.c = c
    bridge._report = lambda a, status, detail, result=None: reports.append((status, detail))
    bridge._slot_action({"kind": "slot_assigned", "project_id": "crash",
                         "payload": {"slot": "slot-2", "from": "animaluprising",
                                     "reseed": True}}, "victor")
    assert reports[-1][0] == "applied"
    assert SP.reseeds(c.store, "crash")["slot-2"]["state"] == "waiting"
    bridge._slot_action({"kind": "slot_assigned", "project_id": "crash",
                         "payload": {"slot": "slot-2", "accept": True}}, "victor")
    assert reports[-1][0] == "applied"
    assert SP.reseeds(c.store, "crash")["slot-2"]["state"] == "manual"


def test_the_heartbeat_and_the_engine_carry_the_reseed():
    import inspect
    from foundry_coordinator import control as C, engine as E
    assert '"slot_pool": SP.status(self.store, self.c.projects)' in inspect.getsource(C.ControlChannel._beat)
    assert '.slot_pool", fromlist=["tick"]).tick(self, P)' in inspect.getsource(E)


def test_the_slot_upkeep_leaves_a_slot_being_reseeded_alone():
    c, P = _c(dict(REMOTE))
    c.store.locks = lambda: []
    c.clock = lambda: 1e9
    c.tracks = SimpleNamespace(main_of=lambda P: P, is_track=lambda P: False)
    started = []
    SP.assigned(c, P, "slot-2", "victor", reseed=True)
    SK.tick(c, P, start=lambda fn, args: started.append(args))
    assert started == []
    SP.set_reseed(c.store, "crash", "slot-2", state="ready")
    SK.tick(c, P, start=lambda fn, args: started.append(args))
    assert len(started) == 1


def test_a_dotted_project_id_passes_the_guard(monkeypatch):
    calls = []
    monkeypatch.setattr(SL, "_docker", lambda c, s, timeout=None, stdout=None: calls.append(s)
                        or subprocess.CompletedProcess([], 1, b""))
    monkeypatch.setenv("FOUNDRY_SLOT_PROJECT", "my.game")
    a = SimpleNamespace(container="c", slot_repo="/r", head="abc123", task="T1",
                        checkout_timeout=60, pipeline=[], foundry="/f", path_prefix="",
                        worktree="C:/w")
    SL._run_gate(a, {"host": "", "container": "c"})
    assert calls[0] == "slot-checkout abc123 --expect-project my.game"
