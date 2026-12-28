"""v0.181.371 (D22): the coordinator's side of Force move: `slot_ask` reads the slot host's own lock,
its gate markers and its processes, over ssh, for a slot of another project. Nothing there changes,
and what cannot be told is `unknown`, never `idle`."""
import os
import shutil
import subprocess
import time

import pytest

from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slots as SL
from foundry_coordinator import slotkeep as SK
from tests.coordinator.test_control_track_lanes import env
from tests.coordinator.test_tracks_control import act
from tests.stand_in import stand_in

BASH = r"C:\Program Files\Git\usr\bin\bash.exe" if os.name == "nt" else shutil.which("bash")
needs_bash = pytest.mark.skipif(not BASH or not os.path.exists(BASH), reason="no GNU bash")


def _host(tmp_path, monkeypatch, docker='case "$1" in inspect) echo true ;; exec) exit 1 ;; esac'):
    """A slot host in a folder: the real script runs in bash, against a stand-in docker."""
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    stand_in(bin_ / "docker", "#!/bin/bash\n" + docker + "\n")
    stand_in(bin_ / "flock", "#!/bin/bash\nexit 0\n")
    seen = []

    def run(argv, timeout=0, **kw):
        seen.append(argv)
        # argv ends with the one string ssh hands to the host's shell
        r = subprocess.run([BASH, "-c", argv[-1]], capture_output=True, text=True, timeout=60,
                           encoding="utf-8", env={**os.environ, "PATH": str(bin_) + os.pathsep
                                                  + os.environ.get("PATH", "")})
        return r.returncode, r.stdout + r.stderr
    monkeypatch.setattr(SK, "_run", run)
    return root, seen, {"id": "slot-2", "host": "studio@10.0.0.5", "container": "studio-slot",
                        "os": "linux", "foundry_host_dir": (root / "foundry").as_posix()}


@needs_bash
def test_an_idle_host_says_idle(tmp_path, monkeypatch):
    root, seen, slot = _host(tmp_path, monkeypatch)
    assert SP.ask_host(slot)["state"] == "idle"
    assert seen[0][0] == "ssh" and "studio@10.0.0.5" in seen[0]


@needs_bash
def test_a_live_marker_or_process_is_busy_and_an_ended_marker_is_not(tmp_path, monkeypatch):
    root, _, slot = _host(tmp_path, monkeypatch)
    m = root / "slot-busy.gate-T1"
    m.write_text(f"until={int(time.time()) - 5}\n", encoding="utf-8")
    assert SP.ask_host(slot)["state"] == "idle"
    m.write_text(f"until={int(time.time()) + 600}\n", encoding="utf-8")
    r = SP.ask_host(slot)
    assert r["state"] == "busy" and "slot-busy.gate-T1" in r["why"]
    m.unlink()
    _host(tmp_path, monkeypatch, 'case "$1" in inspect) echo true ;; exec) echo 1; exit 0 ;; esac')
    r = SP.ask_host(slot)
    assert r["state"] == "busy" and "Studio MCP runs" in r["why"]


@needs_bash
def test_a_held_lock_is_busy(tmp_path, monkeypatch):
    root, _, slot = _host(tmp_path, monkeypatch)
    stand_in(tmp_path / "bin" / "flock", "#!/bin/bash\nexit 1\n")       # -w 1 ran out
    r = SP.ask_host(slot)
    assert r["state"] == "busy" and "lock is held" in r["why"]


@needs_bash
def test_what_cannot_be_told_is_unknown_never_idle(tmp_path, monkeypatch):
    root, _, slot = _host(tmp_path, monkeypatch, 'echo "Cannot connect" >&2; exit 1')
    r = SP.ask_host(slot)
    assert r["state"] == "unknown" and "docker does not answer" in r["why"]
    # a slot folder that is not there would show no lock and no marker
    r = SP.ask_host({**slot, "foundry_host_dir": (tmp_path / "gone" / "foundry").as_posix()})
    assert r["state"] == "unknown" and "folder is not there" in r["why"]
    monkeypatch.setattr(SK, "_run", lambda *a, **k: (255, "ssh: connect: no route to host"))
    r = SP.ask_host(slot)
    assert r["state"] == "unknown" and "no route" in r["why"]
    monkeypatch.setattr(SK, "_run", lambda *a, **k: pytest.fail("nothing may run"))
    for bad in ({"host": ""}, {"host": "-oProxyCommand=x@h"}, {"host": "a@h; rm x"},
                {"foundry_host_dir": ""}, {"container": ""}):
        assert SP.ask_host({**slot, **bad})["state"] == "unknown", bad


def test_the_channel_answers_without_holding_the_tick(tmp_path, monkeypatch):
    import threading
    c, P, ch, ctl = env(tmp_path)
    assert SP.ASK_FEATURE in ch._beat()["features"]
    go = threading.Event()

    def ask(slot):
        assert slot["host"] == "studio@h" and go.wait(20)
        return {"state": "busy", "why": "slot-busy.x"}
    monkeypatch.setattr(SP, "ask_host", ask)
    _, status, detail, _ = act(ch, ctl, "slot_ask", {"slot": {"id": "slot-9", "host": "studio@h"}})
    assert status == "queued"                        # the poll came back while the host is asked
    th = ch._asks[0][2]
    go.set()
    th.join(20)
    ch._report_asks()
    _, status, detail, res = ctl.reports[-1]
    assert status == "applied" and res["state"] == "busy" and not ch._asks


def test_a_question_that_breaks_is_unknown(tmp_path, monkeypatch):
    c, P, ch, ctl = env(tmp_path)
    got = []
    monkeypatch.setattr(ch, "_report", lambda a, s, d, r=None: got.append((s, r)))
    monkeypatch.setattr(SP, "ask_host", lambda s: 1 / 0)
    ch._slot_ask({"action_id": "a1"}, {"slot": {"id": "x"}})
    ch._asks[0][2].join(20)
    ch._report_asks()
    assert got[0][0] == "queued" and got[1][1]["state"] == "unknown"
    ch._slot_ask({"action_id": "a2"}, {})
    assert got[2][0] == "rejected"


@needs_bash
def test_a_host_without_flock_or_with_a_bad_container_name_is_unknown(tmp_path, monkeypatch):
    root, _, slot = _host(tmp_path, monkeypatch)
    r = SP.ask_host({**slot, "container": "x'; touch gone; '"})
    assert r["state"] == "unknown" and "container name" in r["why"]
    real = SL.host_lock
    monkeypatch.setattr(SK, "_run", lambda argv, t=0, **k: (3, "the host has no flock: its slot lock "
                                                               "cannot be read\n"))
    r = SP.ask_host(slot)
    assert r["state"] == "unknown" and "no flock" in r["why"] and real is SL.host_lock


def test_an_answer_foundry_did_not_get_is_sent_again(tmp_path, monkeypatch):
    c, P, ch, ctl = env(tmp_path)
    monkeypatch.setattr(SP, "ask_host", lambda s: {"state": "idle", "why": "x"})
    n = []
    monkeypatch.setattr(ch, "_report", lambda a, s, d, r=None: n.append(s) or len(n) > 3)
    ch._slot_ask({"action_id": "a1"}, {"slot": {"id": "x"}})
    ch._asks[0][2].join(20)
    ch._report_asks()                                       # not told: kept
    assert len(ch._asks) == 1
    ch._report_asks(), ch._report_asks()
    assert not ch._asks and n[-1] == "applied"
    # and never for good
    monkeypatch.setattr(ch, "_report", lambda *a, **k: False)
    ch._slot_ask({"action_id": "a2"}, {"slot": {"id": "x"}})
    ch._asks[0][2].join(20)
    for _ in range(5):
        ch._report_asks()
    assert not ch._asks


def test_a_heartbeat_goes_out_when_the_pushes_cannot_be_read(tmp_path, monkeypatch):
    from foundry_coordinator.adapters import git as G
    c, P, ch, ctl = env(tmp_path)

    class Broken(dict):
        def __iter__(self):
            raise RuntimeError("dictionary changed size during iteration")

        def keys(self):
            raise RuntimeError("dictionary changed size during iteration")
    monkeypatch.setattr(G, "PUSHES", Broken(x=1))
    b = ch._beat()
    assert b["pushes"] == {} and SP.ASK_FEATURE in b["features"]
