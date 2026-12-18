"""v0.181.344 (D58, D49 W2 part 1): on a Windows slot the gate's MCP servers are reached
through the Foundry Client's relay. A Linux slot's gate command is unchanged."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from foundry_coordinator import slots as SL
from foundry_coordinator import studio_calls as SC

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WIN = {"host": "", "container": "", "os": "windows", "python": "C:/Foundry/venv/Scripts/python.exe",
       "repo": "C:/Foundry/studio-slot/work/Crash", "foundry": "C:/Foundry/studio-slot/foundry"}
LINUX = {"host": "", "container": "c", "repo": "/home/studio/work/crash", "foundry": "/opt/foundry"}


def test_the_relay_env_names_the_connector_only_on_a_windows_slot():
    assert SL.mcp_env(LINUX) == "" and SL.mcp_env({**LINUX, "os": "linux"}) == ""
    env = SL.mcp_env(WIN)
    # v0.181.345: -P (python never imports from the game copy it is started in)
    assert env == ("export FOUNDRY_MCP_OFFICIAL='[\"C:/Foundry/venv/Scripts/python.exe\", \"-P\", \"-m\", "
                   "\"foundry_client.mcp_relay\", \"connect\", \"official\"]'; "
                   "export FOUNDRY_MCP_COMMUNITY='[\"C:/Foundry/venv/Scripts/python.exe\", \"-P\", \"-m\", "
                   "\"foundry_client.mcp_relay\", \"connect\", \"community\"]'; ")


class _Slot:
    def __init__(self, monkeypatch):
        self.spawned = []
        monkeypatch.setattr(SL, "_docker", lambda c, script, timeout=None, stdout=None:
                            subprocess.CompletedProcess([], 0, b"SLOT-CHECKOUT abc123 OK\n"))
        monkeypatch.setattr(SL, "copy_back", lambda *a, **k: [])
        monkeypatch.setattr(SL.subprocess, "Popen", lambda argv, **kw:
                            self.spawned.append(argv[-1]) or SimpleNamespace(wait=lambda: 0))


def _a(repo):
    return SimpleNamespace(container="", slot_repo=repo, head="abc123", task="T1",
                           checkout_timeout=60, pipeline=["pipeline", "--repo", "C:/w"],
                           foundry="C:/Foundry/studio-slot/foundry", path_prefix="",
                           worktree="C:/w")


def test_a_windows_slots_gate_runs_with_the_relay_and_a_linux_one_without(monkeypatch):
    monkeypatch.delenv("FOUNDRY_SLOT_PROJECT", raising=False)
    s = _Slot(monkeypatch)
    assert SL._run_gate(_a(WIN["repo"]), dict(WIN)) == 0
    assert SL.mcp_env(WIN) in s.spawned[0]
    # v0.181.345: -P (python never imports from the game copy)
    assert "C:/Foundry/venv/Scripts/python.exe -P -m foundry_coordinator.studio_calls" in s.spawned[0]
    s.spawned.clear()
    SL._run_gate(_a(LINUX["repo"]), dict(LINUX))
    assert "FOUNDRY_MCP" not in s.spawned[0]
    assert "&& python3 -m foundry_coordinator.studio_calls" in s.spawned[0]


def test_stop_playtest_on_a_windows_slot_reaches_studio_through_the_relay(monkeypatch):
    seen = []
    monkeypatch.setattr(SC, "settings", lambda P: {"runner_module": "pkg.gate"})
    monkeypatch.setattr(SC.subprocess, "Popen", lambda argv, **kw: seen.append(argv))
    fake = SimpleNamespace(_slot=lambda P: dict(WIN), store=None)
    SC.StudioCalls._stop_playtest(fake, SimpleNamespace(id="crash"), "T1")
    script = seen[0][-1]
    assert SL.mcp_env(WIN) in script and script.endswith("stop-playtest")
    assert script.index("SLOT_PROJECT") < script.index("FOUNDRY_MCP_OFFICIAL")   # guard first
    seen.clear()
    fake = SimpleNamespace(_slot=lambda P: dict(LINUX), store=None)
    SC.StudioCalls._stop_playtest(fake, SimpleNamespace(id="crash"), "T1")
    assert "FOUNDRY_MCP" not in seen[0][-1]


def _git_bash() -> bool:
    """bash that takes C:/ paths (Git bash on Windows, or any bash elsewhere); never WSL's."""
    if not shutil.which("bash"):
        return False
    if os.name != "nt":
        return True
    try:
        out = subprocess.run(["bash", "-c", "uname -s"], capture_output=True, text=True,
                             timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.startswith(("MINGW", "MSYS", "CYGWIN"))


@pytest.mark.skipif(not _git_bash(), reason="needs Git bash on Windows")
def test_the_exported_env_carries_the_gate_through_the_relay_for_real(tmp_path):
    """What the slot's bash runs: the gate's own MCP client, told by the exported variables to
    use the relay connector, reaches a stand-in server the client's relay started."""
    from foundry_client import mcp_relay as R
    fake = tmp_path / "fake_mcp.py"
    fake.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if 'id' not in m: continue\n"
        "    r = {'protocolVersion': '2025-06-18', 'capabilities': {}, 'serverInfo': {'name': 'f'}}\n"
        "    if m['method'] == 'tools/call':\n"
        "        r = {'content': [{'type': 'text', 'text': 'studio says hi'}]}\n"
        "    elif m['method'] == 'tools/list':\n"
        "        r = {'tools': [{'name': 'execute_luau'}]}\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': r}), flush=True)\n",
        encoding="utf-8")
    srv = R.RelayServer(tmp_path / "relay.json", commands={"official": [sys.executable, str(fake)]},
                        log=lambda s: None).start()
    py = sys.executable.replace("\\", "/")
    probe = tmp_path / "probe.py"
    probe.write_text("from foundry_coordinator import mcp_stdio as M\n"
                     "with M.connect('official', init_timeout=60) as c:\n"
                     "    print('GOT', c.call_tool('execute_luau', {'code': 'x'}, timeout=30)['text'])\n",
                     encoding="utf-8")
    script = (SL.mcp_env({"os": "windows", "python": py})
              + f"export PYTHONPATH={ROOT.replace(chr(92), '/')!r} "
              + f"FOUNDRY_MCP_RELAY_FILE={str(srv.file).replace(chr(92), '/')!r}; "
              + f"{py!r} {str(probe).replace(chr(92), '/')!r}")
    try:
        p = subprocess.run(["bash", "-c", script], capture_output=True, timeout=120)
        assert b"GOT studio says hi" in p.stdout, (p.stdout, p.stderr)
    finally:
        srv.stop()


def test_the_windows_installer_puts_the_wrappers_beside_slot_proc():
    with open(os.path.join(ROOT, "install", "slot.ps1"), encoding="utf-8") as f:
        ps1 = f.read()
    # v0.181.345: slot-checkout and studio-reopen go there too (v0.181.346: and foundry-slot
    # and slot-secrets)
    assert 'foreach ($w in "studio-mcp-official", "robloxstudio-mcp", "slot-checkout", ' \
        '"studio-reopen",' in ps1
    for w, kind in (("studio-mcp-official", "official"), ("robloxstudio-mcp", "community")):
        with open(os.path.join(ROOT, "contrib", "studio-slot", "windows", w), encoding="utf-8",
                  newline="") as f:
            text = f.read()
        assert "\r" not in text and text.startswith("#!/usr/bin/env bash\n")
        # v0.181.351 (B-17): -P, PYTHONSAFEPATH and run from the slot's folder
        # v0.181.352 (D64): its arguments go to the connector (--profile lane)
        assert text.rstrip().endswith(f'exec "$PY" -P -m foundry_client.mcp_relay connect {kind} "$@"')
    assert SL.WINDOWS_DEFAULTS["official_mcp"] == "C:/Foundry/bin/studio-mcp-official"
    assert SL.WINDOWS_DEFAULTS["community_mcp"] == "C:/Foundry/bin/robloxstudio-mcp"
