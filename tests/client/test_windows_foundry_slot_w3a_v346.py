"""v0.181.346 (D49 W3, first half): a Windows slot's own foundry-slot, slot-secrets and the
relay's ping and Luau probe.

foundry-slot (contrib/studio-slot/windows) runs here for real under Git bash, with stand-ins for
slot-proc (the process list), slot-secrets and the upkeep account's Foundry Client (set Rojo's
project: never a real client), and a real Studio MCP relay (foundry_client/mcp_relay.py) whose
server is a small stand-in MCP server answering execute_luau. Its doctor's lines and exit codes
follow the Linux slot's foundry-slot, with the relay to the Studio account's client as its first
check. The reseed serves another project of the same owner: the game mirror, Rojo's project,
slot.env and the router's slot settings; a sign-out is refused (not built yet)."""
import json
import re
import os
import shutil
import subprocess
import sys
import time
import urllib.error
from pathlib import Path

import pytest

from foundry_client import mcp_relay as R

ROOT = Path(__file__).resolve().parents[2]
WIN_DIR = ROOT / "contrib" / "studio-slot" / "windows"


def _gnu_bash():
    for b in ([r"C:\Program Files\Git\usr\bin\bash.exe", r"C:\Program Files\Git\bin\bash.exe"]
              if os.name == "nt" else []) + [shutil.which("bash") or ""]:
        if b and os.path.exists(b):
            try:
                v = subprocess.run([b, "--version"], capture_output=True, text=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                continue
            if "GNU bash" in v.stdout:
                return b
    return ""


BASH = _gnu_bash()
needs_bash = pytest.mark.skipif(not BASH, reason="no GNU bash")


def _posix(p) -> str:
    return str(p).replace("\\", "/")


def _write(p: Path, text: str) -> Path:
    p.write_text(text, encoding="utf-8", newline="\n")
    return p


FAKE_MCP = '''import json, re, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
for line in sys.stdin:
    try:
        m = json.loads(line)
    except ValueError:
        continue
    if m.get("method") == "initialize":
        r = {"jsonrpc": "2.0", "id": m["id"], "result": {"serverInfo": {"name": "fake"}}}
    elif m.get("method") == "tools/call":
        code = m["params"]["arguments"]["code"]
        n = re.search(r"DOCTOR-([0-9a-f]+)", code)
        if cfg.get("error"):
            r = {"jsonrpc": "2.0", "id": m["id"], "error": {"code": -1, "message": cfg["error"]}}
        else:
            text = (f"DOCTOR-{n.group(1)} place={cfg['place']} http={cfg['http']} uid={cfg['uid']}"
                    if n else cfg.get("text", ""))
            r = {"jsonrpc": "2.0", "id": m["id"], "result": {
                "content": [{"type": "text", "text": text}], "isError": bool(cfg.get("is_error"))}}
    else:
        continue
    sys.stdout.write(json.dumps(r) + "\\n")
    sys.stdout.flush()
'''


@pytest.fixture()
def relay(tmp_path):
    """A real relay (ping, the community server = the stand-in MCP server above)."""
    srv_py = _write(tmp_path / "fake_mcp.py", FAKE_MCP)
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"place": 333, "http": "true", "uid": 42}), encoding="utf-8")
    cmd = [sys.executable, str(srv_py), str(cfg)]
    srv = R.RelayServer(tmp_path / "relay" / "r.json", locker=lambda p, *a: "",
                        log=lambda s: None, commands={"community": cmd, "official": cmd},
                        ops={"ping": R.ping_op}).start()
    srv.cfg = cfg
    yield srv
    srv.stop()


@pytest.fixture()
def slot(tmp_path, relay):
    root = tmp_path / "slot"
    root.mkdir()
    # v0.181.347 (D60): the lanes account and its state folder
    (root / "state").mkdir()
    _write(root / "slot.env", "FOUNDRY_SLOT=w\nSLOT_PROJECT=crash\nFOUNDRY_PROJECT=crash\n"
                              "SLOT_GAME=Crash\nFOUNDRY_URL=http://10.0.0.2:11435\n"
                              "LANES_USER=slotlanes\n")
    src = tmp_path / "src"
    src.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=src, check=True)
    _write(src / "a.lua", "return 1\n")
    subprocess.run(["git", "add", "-A"], cwd=src, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "1"],
                   cwd=src, check=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(root / "Crash.git")], check=True)
    logs = tmp_path / "logs"
    logs.mkdir()
    lg = _posix(logs)
    fakepy = _write(tmp_path / "fakepy", f'''#!/usr/bin/env bash
mod=""; prev=""
for a in "$@"; do [ "$prev" = -m ] && mod="$a"; prev="$a"; done
case "$mod" in
    foundry_client) echo "$*" >> "{lg}/client.log"; echo "${{APPDATA:-}}" >> "{lg}/appdata.log"
        case " $* " in *" restart "*) exit ${{FAKE_RESTART_RC:-0}} ;; esac
        exit ${{FAKE_CLIENT_RC:-0}} ;;
    foundry_coordinator.projects.roblox.studio_gate)
        echo "$* |$FOUNDRY_MCP_COMMUNITY|$FOUNDRY_STUDIO_ID|$(pwd)" >> "{lg}/push.log"
        case " $* " in *" --dry-run "*) echo "dry run done"; exit ${{FAKE_DRY_RC:-0}} ;; esac
        echo "pushed"; exit ${{FAKE_PUSH_RC:-0}} ;;
esac
exec "{_posix(sys.executable)}" "$@"
''')
    proc = _write(tmp_path / "slot-proc", f'''#!/usr/bin/env bash
echo "$1 $2" >> "{lg}/proc.log"
case "$2" in
    *RobloxStudio*)
        if [ "$1" = started ] && [ "${{FAKE_STUDIO:-0}}" = 0 ]; then echo 2026-12-16T02:26:18Z; fi
        exit ${{FAKE_STUDIO:-0}} ;;
    *rojo*) exit ${{FAKE_ROJO:-10}} ;;
    *) [ "${{FAKE_BUSY:-10}}" = 0 ] && echo "4242 python -m foundry_coordinator.studio_calls"
       exit ${{FAKE_BUSY:-10}} ;;
esac
''')
    secrets = _write(tmp_path / "slot-secrets", f'''#!/usr/bin/env bash
if [ "${{1:-}}" = --verify ]; then
    echo "verify $(sed -n 's/^SLOT_PROJECT=//p' "{_posix(root)}/slot.env")" >> "{lg}/verify.log"
    [ "${{FAKE_VERIFY_RC:-0}}" = 0 ] || echo "slot-secrets: other names no TEST place for slot w" >&2
    exit ${{FAKE_VERIFY_RC:-0}}
fi
echo "secrets $(sed -n 's/^SLOT_PROJECT=//p' "{_posix(root)}/slot.env")" >> "{lg}/secrets.log"
exit ${{FAKE_SECRETS_RC:-0}}
''')
    # v0.181.354 (D62): a game mirror the reseed makes is closed by account-setup.ps1 -Mirror,
    # a reseed --signout's new slot key written by -WriteSlotKey, and the Studio account's place
    # by -PlaceOnly: this stand-in PowerShell answers those three (never the real script here: tests/client/test_slot_scripts_d62b_v354.py runs
    # its functions); a test's own stand-in hands those two to it ($FAKE_PS_BASE)
    baseps = _write(tmp_path / "fakeps-base", f'''#!/usr/bin/env bash
case "$*" in
    *" -Mirror "*) printf '%s\\n' "$*" >> "{lg}/mirror.log"
        [ "${{FAKE_MIRROR:-ok}}" = ok ] || {{ echo "account-setup: FAIL icacls exited 5"; exit 1; }}
        echo "account-setup: mirror closed ${{*##* -Mirror }} (administrators and SYSTEM; slotlanes reads)"; exit 0 ;;
    *" -PlaceOnly"*) printf '%s\\n' "$*" >> "{lg}/place.log"
        [ "${{FAKE_PLACE:-ok}}" = ok ] || {{ echo "account-setup: FAIL writing slotstudio's client settings failed (exit 1)"; exit 1; }}
        echo "account-setup: studio place written for slotstudio (place 4242)"; exit 0 ;;
    *" -WriteSlotKey"*) IFS= read -r k; printf '%s|%s\\n' "$*" "${{#k}}" >> "{lg}/slotkey.log"
        printf '%s' "$k" > "{lg}/slotkey.txt"
        [ "${{FAKE_SLOTKEY:-ok}}" = ok ] || {{ echo "account-setup: FAIL slot-key.txt could not be put in place"; exit 1; }}
        echo "account-setup: slot key written"; exit 0 ;;
esac
echo "fakeps-base: not expected: $*" >&2; exit 99
''')
    setup_stub = _write(tmp_path / "account-setup-stub.ps1", "# stand-in: the fake PowerShell answers\n")
    env = {"FOUNDRY_SLOT_ROOT": _posix(root), "FOUNDRY_DIR": _posix(ROOT),
           "FOUNDRY_PY": _posix(fakepy), "FOUNDRY_SLOT_PROC": _posix(proc),
           "FOUNDRY_SLOT_SECRETS": _posix(secrets), "FOUNDRY_MCP_RELAY_FILE": str(relay.file),
           "FOUNDRY_DOCTOR_WAIT_MS": "0", "HOME": _posix(tmp_path / "home"),
           "FOUNDRY_POWERSHELL": _posix(baseps), "FOUNDRY_ACCOUNT_SETUP": _posix(setup_stub),
           "FAKE_PS_BASE": _posix(baseps)}

    def log(name):
        f = logs / name
        out = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
        if f.exists():
            f.unlink()
        return out

    def run(*args, _input="", **extra):
        e = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}
        # v0.181.348: standard input given (reseed --signout reads the new password from it)
        return subprocess.run([BASH, str(WIN_DIR / "foundry-slot"), *args], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=180,
                              env={**e, **env, **extra}, input=_input)

    def mcp(**cfg):
        relay.cfg.write_text(json.dumps({"place": 333, "http": "true", "uid": 42, **cfg}),
                             encoding="utf-8")
    return {"root": root, "env": env, "log": log, "run": run, "mcp": mcp}


def _lines(r):
    return [x for x in r.stdout.splitlines() if x.startswith(("ok ", "FAIL "))]


# ------------------------------------------------------------------ doctor

@needs_bash
def test_the_doctor_checks_the_slot_through_the_studio_accounts_relay(slot):
    from foundry_router import __version__
    r = slot["run"]("doctor", "--slot", "w", "--project", "crash", "--place-id", "333",
                    "--roblox-user", "42")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _lines(r) == [
        f"ok relay: the Studio account's client answers (Foundry {__version__})",
        "ok project: crash",
        f"ok mirror: {_posix(slot['root'])}/Crash.git",
        "ok studio: running",
        "ok studio-version: not read",      # v0.181.349: no STUDIO_USER here, not asked
        "ok mcp: answers (place 333)",
        "ok place: 333",
        "ok http: HTTP requests are on",
        "ok account: Studio is signed in as Roblox user 42"]
    # another place, HTTP off, another account: each a FAIL line, exit 1
    slot["mcp"](place=111, http="false", uid=99)
    r = slot["run"]("doctor", "--project", "crash", "--place-id", "333", "--roblox-user", "42")
    assert r.returncode == 1
    fails = [x for x in _lines(r) if x.startswith("FAIL ")]
    assert fails == ["FAIL place: Studio has place 111 open, not 333 (the project's TEST place)",
                     "FAIL http: HTTP requests are off in the place (Game Settings, Security)",
                     "FAIL account: Studio is signed in as Roblox user 99, not 42 (needs sign-in "
                     "in the Studio account)"]
    # the account check alone (the hourly one): relay, Studio, the MCP and the account
    r = slot["run"]("doctor", "--account-only", "--roblox-user", "42")
    assert [x.split(":")[0] for x in _lines(r)] == ["ok relay", "ok studio", "ok mcp",
                                                     "FAIL account"]
    # a project the slot does not serve
    slot["mcp"](place=333)
    r = slot["run"]("doctor", "--project", "other")
    assert "FAIL project: the slot serves 'crash', not other (foundry-slot reseed)" in _lines(r)


@needs_bash
def test_the_doctor_stops_at_the_relay_and_at_studio(slot, tmp_path):
    r = slot["run"]("doctor", FOUNDRY_MCP_RELAY_FILE=str(tmp_path / "none.json"))
    assert r.returncode == 1 and len(_lines(r)) == 1
    assert _lines(r)[0].startswith("FAIL relay: the Studio account's Foundry Client does not "
                                   "answer (mcp-relay: no Studio MCP relay to reach")
    assert "-StudioUser" in _lines(r)[0]
    r = slot["run"]("doctor", FAKE_STUDIO="10")
    assert r.returncode == 1
    assert _lines(r)[-1] == ("FAIL studio: Studio is not running in the Studio account's session "
                             "(sign that account in; its client opens Studio)")
    assert not any(x.startswith(("ok mcp", "FAIL mcp")) for x in _lines(r))
    r = slot["run"]("doctor", FAKE_STUDIO="3")
    assert _lines(r)[-1] == "FAIL studio: cannot check the processes on the slot (slot-proc rc 3)"
    # the MCP server answering with an error: no answer line
    slot["mcp"](error="Studio is not connected")
    r = slot["run"]("doctor")
    assert r.returncode == 1 and _lines(r)[-1].startswith(
        "FAIL mcp: the Studio MCP did not answer through the relay (luau: error")


def _as_lanes(root, user):
    """slot.env naming `user` as the lanes account (v0.181.347, D60)."""
    text = (root / "slot.env").read_text(encoding="utf-8")
    _write(root / "slot.env", re.sub(r"(?m)^LANES_USER=.*$", f"LANES_USER={user}", text))


def _me():
    return subprocess.run([BASH, "-c", "id -un"], capture_output=True, text=True,
                          timeout=30).stdout.strip().split("\\")[-1]


@needs_bash
def test_the_doctor_of_a_pushing_game_checks_rojo_and_pushes(slot):
    root, log = slot["root"], slot["log"]
    _as_lanes(root, _me())          # v0.181.347 (D60): the push runs as the lanes account only
    args = ("doctor", "--project", "crash", "--place-id", "333", "--roblox-user", "42",
            "--sync", "mcp_push", "--push")
    r = slot["run"](*args, FAKE_ROJO="0")
    assert ("FAIL sync: Rojo still serves on the slot, though the project pushes (slot-checkout "
            "--sync mcp_push stops it)") in _lines(r)
    assert "ok push: no checkout yet (the first gate's checkout makes it)" in _lines(r)
    log("push.log")
    (root / "work" / "Crash" / ".git").mkdir(parents=True)
    r = slot["run"](*args)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ok sync: Rojo stopped (the project pushes its scripts to Studio)" in _lines(r)
    assert _lines(r)[-2] == ("ok push: the slot's checkout was pushed to Studio (scripts left "
                             "alone, if any, are in the push's summary)")
    push = log("push.log")
    assert len(push) == 1 and "--dry-run" not in push[0]
    cmd, conn, sid, where = push[0].split("|")
    assert cmd.split() == ["-P", "-m", "foundry_coordinator.projects.roblox.studio_gate", "--repo",
                           ".", "--sync", "mcp_push", "push"]
    assert json.loads(conn) == [slot["env"]["FOUNDRY_PY"], "-P", "-m", "foundry_client.mcp_relay",
                                "connect", "community"]
    assert sid == "w" and where.rstrip("/").endswith("/work/Crash")
    # a real push that fails: the dry run gives the verdict
    r = slot["run"](*args, FAKE_PUSH_RC="1")
    assert r.returncode == 0 and _lines(r)[-2].startswith(
        "ok push: a dry-run push from the slot's checkout works (the real push did not finish:")
    assert len(log("push.log")) == 2
    # Studio signed in as someone else: no real push
    slot["mcp"](uid=99)
    r = slot["run"](*args)
    assert "(no real push: Studio is not signed in as the owner)" in r.stdout
    log("push.log")
    slot["mcp"](place=111)                      # another place open: never a real push there
    r = slot["run"](*args)
    assert "(no real push: a check above failed)" in r.stdout
    assert all("--dry-run" in x for x in log("push.log"))


# ------------------------------------------------------------------ idle, status

@needs_bash
def test_idle_and_status(slot):
    root, log = slot["root"], slot["log"]
    r = slot["run"]("idle")
    assert r.returncode == 0 and r.stdout.strip() == "idle"
    assert any("foundry_client[.]mcp_relay +connect" in x for x in log("proc.log"))
    r = slot["run"]("idle", FAKE_BUSY="0")
    assert r.returncode == 1 and r.stdout.startswith(
        "busy: running on the slot: 4242 python -m foundry_coordinator.studio_calls")
    r = slot["run"]("idle", FAKE_BUSY="3")         # cannot tell: busy (fail safe)
    assert r.returncode == 1 and "cannot check the processes on the slot (slot-proc rc 3" in r.stdout
    _write(root / "slot-busy.gate.r1", f"until={int(time.time()) + 600}\nby=gate T1\n")
    r = slot["run"]("idle")
    assert r.returncode == 1 and r.stdout.startswith("busy: gate T1 (until ")
    (root / "slot-busy.gate.r1").unlink()
    _write(root / "slot-busy.gate.old", f"until={int(time.time()) - 900}\nby=gate T0\n")
    assert slot["run"]("idle").returncode == 0 and not (root / "slot-busy.gate.old").exists()
    from foundry_router import __version__
    r = slot["run"]("status")
    assert r.returncode == 0 and r.stdout.splitlines() == [
        f"w (Windows): Foundry {__version__}, serves crash (Crash)", "caps: account push",
        # v0.181.351: the lanes account checked (no account-check.ps1 in this slot's bin)
        "lanes-account: slotlanes unknown: no account-check.ps1 (run install\\slot.ps1 again)",
        # v0.181.349: no STUDIO_USER here (version not asked); no bin/.release here
        "studio: running since 2026-12-16T02:26:18Z, version ?", "scripts: unknown",
        # v0.181.355 (slot upgrade): no upgrade.json here
        "upgrade: none",
        # v0.181.352 (D64): the relay's counts, from its ping
        "relay-tools: not limited (client older than v0.181.352)", "idle"]
    assert slot["run"]("status", FAKE_STUDIO="10").stdout.splitlines()[3] == "studio: not running"


# ------------------------------------------------------------------ reseed

def _env_file(root):
    return dict(x.split("=", 1) for x in (root / "slot.env").read_text(encoding="utf-8").splitlines()
                if "=" in x)


@needs_bash
def test_a_reseed_serves_another_project_of_the_same_owner(slot):
    root, log = slot["root"], slot["log"]
    r = slot["run"]("reseed", "--slot", "w", "--project", "other", "--game", "Other")
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip().splitlines()[-1] == "reseed: ok project=other game=Other"
    assert subprocess.run(["git", "--git-dir", str(root / "Other.git"), "rev-parse",
                           "--is-bare-repository"], capture_output=True, text=True).stdout.strip() \
        == "true"
    assert _env_file(root) == {"FOUNDRY_SLOT": "w", "FOUNDRY_URL": "http://10.0.0.2:11435",
                               "FOUNDRY_PROJECT": "other", "SLOT_PROJECT": "other",
                               "SLOT_GAME": "Other", "LANES_USER": "slotlanes"}
    # v0.181.347 (D60): the admin's reseed never reaches the lanes account's client (the next
    # checkout, as that account, points its Rojo at the new copy); the router's settings were
    # pulled after the change, and checked
    assert not log("client.log") and not log("appdata.log")
    assert log("secrets.log") == ["secrets other"] and log("verify.log") == ["verify other"]
    assert not (root / ".slot.lock.d").exists()          # the lock is given back
    assert (root / "state" / ".reseeded").exists()               # the next checkout reopens Studio
    # again: nothing changes but Rojo's project and the settings, which are always set
    r = slot["run"]("reseed", "--project", "other", "--game", "Other")
    assert r.returncode == 0 and "reseed: w already serves other (Other)" in r.stdout
    assert not log("client.log") and log("secrets.log") == ["secrets other"]
    assert (root / "state" / ".reseeded").exists() and log("verify.log") == ["verify other"]


@needs_bash
def test_a_reseed_fails_when_the_new_settings_are_not_pulled_and_a_retry_pulls_them(slot):
    root, log = slot["root"], slot["log"]
    r = slot["run"]("reseed", "--project", "other", "--game", "Other", FAKE_SECRETS_RC="2")
    assert r.returncode == 1 and "the slot's settings were not pulled from the router " \
        "(slot-secrets rc 2" in r.stderr
    assert _env_file(root)["SLOT_PROJECT"] == "other" and (root / "state" / ".reseeded").exists()
    assert log("secrets.log") == ["secrets other"]
    r = slot["run"]("reseed", "--project", "other", "--game", "Other")
    assert r.returncode == 0 and "already serves other" in r.stdout
    assert log("secrets.log") == ["secrets other"] and (root / "state" / ".reseeded").exists()
    # a pull that was no full answer for the project, or names no TEST place: fails
    r = slot["run"]("reseed", "--project", "other", "--game", "Other", FAKE_VERIFY_RC="5")
    assert r.returncode == 1 and r.stderr.strip().endswith(
        "slot-secrets: other names no TEST place for slot w")
    assert (root / "state" / ".reseeded").exists()
    # no slot-secrets at all (and none in the Foundry checkout): the reseed fails, naming the fix
    r = slot["run"]("reseed", "--project", "other", "--game", "Other",
                    FOUNDRY_SLOT_SECRETS=_posix(root / "none"))
    assert r.returncode == 1 and "run install\\slot.ps1 on this slot again" in r.stderr


@needs_bash
def test_a_reseed_back_to_a_game_the_slot_had_reopens_studio_at_the_next_checkout(slot, tmp_path):
    """Review: a game whose copy was already there moved with "already there" or modified files
    only, so Studio and Rojo stayed on the game the slot served before."""
    root, log = slot["root"], slot["log"]
    subprocess.run(["git", "--git-dir", str(root / "Crash.git"), "branch", "slot/T1", "main"],
                   check=True)
    (root / "relay").mkdir()
    _write(root / "relay" / "mcp-relay.json", "{}")
    lg = _posix(tmp_path / "logs")
    fr = _write(tmp_path / "fake-reopen", f'#!/usr/bin/env bash\necho reopen >> "{lg}/reopen.log"\n')
    env = {"FOUNDRY_STUDIO_REOPEN": _posix(fr), "FOUNDRY_SLOT_NAP": "0",
           "FOUNDRY_MCP_RELAY_FILE": _posix(root / "relay" / "mcp-relay.json")}
    e = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}

    def checkout():
        r = subprocess.run([BASH, str(WIN_DIR / "slot-checkout"), "slot/T1"], capture_output=True,
                           text=True, env={**e, **slot["env"], **env}, timeout=180)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout.strip().splitlines()[-1]
    assert checkout().endswith(" OK (first checkout)")
    assert log("reopen.log") == ["reopen"]
    assert slot["run"]("reseed", "--project", "other", "--game", "Other").returncode == 0
    assert slot["run"]("reseed", "--project", "crash", "--game", "Crash").returncode == 0
    log("client.log")
    log("verify.log")
    # the settings pulled are not the project's: the checkout stops, Studio is not reopened, the
    # mark stays; so does a Rojo that does not restart
    for bad in ({"FAKE_VERIFY_RC": "5"}, {"FAKE_RESTART_RC": "1"}):
        r = subprocess.run([BASH, str(WIN_DIR / "slot-checkout"), "slot/T1"], capture_output=True,
                           text=True, env={**e, **slot["env"], **env, **bad}, timeout=180)
        assert r.returncode == 5 and "the slot stays marked as moved" in r.stdout, r.stdout
        assert (root / "state" / ".reseeded").exists() and not log("reopen.log")
        assert log("verify.log") == ["verify crash"]
    log("client.log")
    assert checkout().endswith(" OK (reseeded)")
    assert log("reopen.log") == ["reopen"] and log("verify.log") == ["verify crash"]
    co = f"{_posix(root)}/work/Crash"
    calls = [x.split("-m ", 1)[1] for x in log("client.log")]
    assert calls == [f"foundry_client set-rojo-project {co}", "foundry_client stop rojo",
                     "foundry_client restart rojo --force --wait"]
    assert not (root / "state" / ".reseeded").exists()
    assert checkout().endswith(" OK (already there)") and not log("reopen.log")
    assert not log("verify.log")                         # only a moved slot is checked


@needs_bash
def test_a_reseed_changes_nothing_while_busy(slot):
    root, log = slot["root"], slot["log"]
    before = (root / "slot.env").read_text(encoding="utf-8")
    _write(root / "slot-busy.lease.ws", f"until={int(time.time()) + 600}\nby=coordinator: T1\n")
    r = slot["run"]("reseed", "--project", "other")
    assert r.returncode == 3 and r.stdout.startswith("busy: coordinator: T1 (until ")
    (root / "slot-busy.lease.ws").unlink()
    (root / ".slot.lock.d").mkdir()                       # a gate holds the slot lock
    r = slot["run"]("reseed", "--project", "other", FOUNDRY_SLOT_LOCK_WAIT="1")
    assert r.returncode == 3 and r.stdout.strip() == "busy: the slot lock is held"
    assert (root / ".slot.lock.d").exists()               # never taken from its holder
    (root / ".slot.lock.d").rmdir()
    # v0.181.347 (D60): the reseed never asks the lanes account's client (its next checkout
    # points Rojo at the new copy): a client that would fail changes nothing here
    r = slot["run"]("reseed", "--project", "other", FAKE_CLIENT_RC="1")
    assert r.returncode == 0 and not log("client.log")
    assert _env_file(root)["SLOT_PROJECT"] == "other" and (root / "state" / ".reseeded").exists()
    _write(root / "slot.env", before)
    (root / "state" / ".reseeded").unlink()
    # a move to another user without its new Studio password on standard input (v0.181.348,
    # D61; the reset itself: tests/client/test_windows_studio_reset_d61_v348.py): refused,
    # nothing changed
    r = slot["run"]("reseed", "--project", "other", "--signout")
    assert r.returncode == 2 and "needs the new password on standard input" in r.stderr
    assert (root / "slot.env").read_text(encoding="utf-8") == before


@needs_bash
def test_refused_verbs_and_options(slot):
    for verb in ("update", "switch-if-idle"):          # spec-check runs since v0.181.349
        r = slot["run"](verb)
        assert r.returncode == 1 and "a Windows slot has no image" in r.stderr
    r = slot["run"]("idle", "--slot", "w2")
    assert r.returncode == 1 and "this machine's slot is w, not w2" in r.stderr
    assert slot["run"]("reseed").returncode == 2
    assert slot["run"]("doctor", "--place-id", "x").returncode == 2


# ------------------------------------------------------------------ slot-secrets

@needs_bash
def test_slot_secrets_reads_the_router_from_slot_env(tmp_path):
    root = tmp_path / "slot"
    root.mkdir()
    _write(root / "slot.env", "FOUNDRY_SLOT=w\nSLOT_PROJECT=crash\nFOUNDRY_PROJECT=crash\n")
    out = tmp_path / "py.out"
    fakepy = _write(tmp_path / "fakepy", f'''#!/usr/bin/env bash
{{ echo "$*"; pwd; env | grep -E '^(FOUNDRY_|SLOT_PROJECT|PYTHONSAFEPATH)' | sort; }} > "{_posix(out)}"
''')
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("FOUNDRY_", "SLOT_"))},
           "FOUNDRY_SLOT_ROOT": _posix(root), "FOUNDRY_DIR": "C:/f", "FOUNDRY_PY": _posix(fakepy)}
    r = subprocess.run([BASH, str(WIN_DIR / "slot-secrets")], capture_output=True, text=True,
                       env=env, timeout=60)
    assert r.returncode == 2 and "names no router (FOUNDRY_URL)" in r.stderr and not out.exists()
    _write(root / "slot.env", "FOUNDRY_SLOT=w\nSLOT_PROJECT=crash\nFOUNDRY_PROJECT=crash\n"
                              "FOUNDRY_URL=https://10.0.0.2:11436\nFOUNDRY_TLS_FINGERPRINT=ab:cd\n")
    r = subprocess.run([BASH, str(WIN_DIR / "slot-secrets"), "--status"], capture_output=True,
                       text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    got = out.read_text(encoding="utf-8").splitlines()
    assert got[0] == "-P C:/f/contrib/studio-slot/slot-secrets.py --status"
    assert got[1].rstrip("/").lower().endswith(_posix(root).split(":", 1)[-1].lower())
    assert set(got[2:]) >= {"FOUNDRY_URL=https://10.0.0.2:11436", "FOUNDRY_TLS_FINGERPRINT=ab:cd",
                            "FOUNDRY_PROJECT=crash", "SLOT_PROJECT=crash", "FOUNDRY_SLOT=w",
                            f"FOUNDRY_SLOT_KEY_FILE={_posix(root)}/slot-key.txt",
                            # v0.181.351: not the lanes account: the admin's own folder
                            f"FOUNDRY_SECRETS_DIR={_posix(root)}/admin-secrets",
                            "FOUNDRY_SECRETS_ALLOW_DISK=1", "PYTHONSAFEPATH=1"}


@needs_bash
def test_slot_checkout_pulls_the_slots_settings_first_and_never_fails_on_them(slot, tmp_path):
    root, log = slot["root"], slot["log"]
    subprocess.run(["git", "--git-dir", str(root / "Crash.git"), "branch", "slot/T1", "main"],
                   check=True)
    (root / "relay").mkdir()
    _write(root / "relay" / "mcp-relay.json", "{}")
    fr = _write(tmp_path / "fake-reopen", "#!/usr/bin/env bash\necho reopened\n")
    env = {**slot["env"], "FOUNDRY_STUDIO_REOPEN": _posix(fr), "FOUNDRY_SLOT_NAP": "0",
           "FOUNDRY_MCP_RELAY_FILE": _posix(root / "relay" / "mcp-relay.json")}
    e = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}
    for rc in ("0", "3"):
        r = subprocess.run([BASH, str(WIN_DIR / "slot-checkout"), "slot/T1"], capture_output=True,
                           text=True, env={**e, **env, "FAKE_SECRETS_RC": rc}, timeout=180)
        assert r.returncode == 0 and " OK" in r.stdout, r.stdout + r.stderr
        assert log("secrets.log") == ["secrets crash"]


# ------------------------------------------------------------------ the relay's ping and Luau

def test_ping_answers_with_the_clients_release_and_an_older_client_counts(relay, tmp_path):
    from foundry_router import __version__
    said, errs = [], []
    assert R.ping(str(relay.file), out=said.append, err=errs.append) == 0
    # v0.181.352 (D64): this fixture's ping op carries no relay counts
    assert said == [f"relay: the Studio account's client answers (Foundry {__version__})",
                    "relay-tools: not limited (client older than v0.181.352)"]
    old = R.RelayServer(tmp_path / "old" / "r.json", locker=lambda p, *a: "", log=lambda s: None,
                        ops={"reopen": lambda h, g=None: {}}).start()
    try:
        said.clear()
        assert R.ping(str(old.file), out=said.append, err=errs.append) == 0
        assert said == ["relay: the Studio account's client answers (older than v0.181.346)",
                        "relay-tools: not limited (client older than v0.181.352)"]
    finally:
        old.stop()
    # v0.181.344 reads no op and asks for a server
    old = R.RelayServer(tmp_path / "old344" / "r.json", locker=lambda p, *a: "",
                        log=lambda s: None).start()
    try:
        said.clear()
        assert R.ping(str(old.file), out=said.append, err=errs.append) == 0
        assert said == ["relay: the Studio account's client answers (older than v0.181.346)",
                        "relay-tools: not limited (client older than v0.181.352)"]
    finally:
        old.stop()
    # two reopens running: a ping still answers and takes none of their places
    relay.ops_running = 2
    said.clear()
    assert R.ping(str(relay.file), out=said.append, err=errs.append) == 0
    assert said[0].startswith("relay: the Studio account's client answers (Foundry ")
    assert relay.ops_running == 2
    relay.ops_running = 0
    assert R.ping(str(tmp_path / "none.json"), out=said.append, err=errs.append) == 2
    bad = tmp_path / "bad.json"
    info = json.loads(Path(relay.file).read_text(encoding="utf-8"))
    bad.write_text(json.dumps({**info, "token": "wrong"}), encoding="utf-8")
    errs.clear()
    assert R.ping(str(bad), out=said.append, err=errs.append) == 2
    assert errs == ["mcp-relay: refused: wrong token (read the relay file again)"]


def test_luau_prints_studios_answer_and_fails_on_an_error(relay):
    said = []
    relay.cfg.write_text(json.dumps({"text": "hello from Studio"}), encoding="utf-8")
    assert R.luau("return 1", file=str(relay.file), wait_ms=0, out=said.append) == 0
    assert said == ["hello from Studio"]
    relay.cfg.write_text(json.dumps({"text": "boom", "is_error": True}), encoding="utf-8")
    assert R.luau("return 1", file=str(relay.file), wait_ms=0, out=said.append) == 1
    relay.cfg.write_text(json.dumps({"error": "no Studio"}), encoding="utf-8")
    said.clear()
    assert R.luau("return 1", file=str(relay.file), wait_ms=0, out=said.append) == 1
    assert said[0].startswith("luau: error") and "no Studio" in said[0]


def test_luau_gives_up_on_a_server_that_never_answers(tmp_path):
    srv_py = _write(tmp_path / "mute.py", "import sys\nfor line in sys.stdin:\n    pass\n")
    srv = R.RelayServer(tmp_path / "relay" / "r.json", locker=lambda p, *a: "",
                        log=lambda s: None,
                        commands={"community": [sys.executable, str(srv_py)]}).start()
    try:
        said = []
        t0 = time.monotonic()
        assert R.luau("return 1", file=str(srv.file), wait_ms=0, timeout=2,
                      out=said.append) == 1
        assert time.monotonic() - t0 < 20
        assert said == ["luau: the Studio MCP server did not answer initialize"]
    finally:
        srv.stop()


# ------------------------------------------------------------------ set-rojo-project

def test_set_rojo_project_goes_through_the_running_client_or_its_settings_file(
        monkeypatch, tmp_path, capsys):
    from foundry_client import __main__ as M
    from foundry_client import config
    proj = "C:/Foundry/studio-slot/work/Other" if os.name == "nt" else "/srv/work/Other"
    calls = []
    monkeypatch.setattr(M, "_running", lambda cfg: pytest.fail("asks the client itself"))
    monkeypatch.setattr(M, "_api", lambda cfg, path, method="GET", body=None, timeout=10:
                        calls.append((path, method, body)) or {})
    assert M._set_rojo_project({}, proj) == 0
    assert calls == [("/api/settings", "PUT",
                      {"settings": {"components": {"rojo": {"project": proj}}}})]

    def refuse(*a, **k):
        raise urllib.error.HTTPError("u", 400, "bad", {}, __import__("io").BytesIO(
            b'{"error": "components.rojo.project: no such folder"}'))
    monkeypatch.setattr(M, "_api", refuse)
    assert M._set_rojo_project({}, proj) == 1
    assert "the client refused it: components.rojo.project: no such folder" in capsys.readouterr().out
    cfgf = tmp_path / "client.toml"
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(cfgf))
    # a client that is slow or refuses this caller: its file is never changed under it
    for why in (TimeoutError("timed out"), PermissionError("denied")):
        monkeypatch.setattr(M, "_api", lambda *a, _w=why, **k: (_ for _ in ()).throw(
            urllib.error.URLError(_w)))
        assert M._set_rojo_project({}, proj) == 1 and not cfgf.exists()
        assert "the client did not answer" in capsys.readouterr().out
    # nothing listens on the client's port: the settings file (never the live client's)
    monkeypatch.setattr(M, "_api", lambda *a, **k: (_ for _ in ()).throw(
        urllib.error.URLError(ConnectionRefusedError(10061, "refused"))))
    assert M._set_rojo_project({}, proj) == 0
    assert config.load(cfgf)["components"]["rojo"]["project"] == proj
    # an existing file keeps its other settings and gets no defaults written into it
    cfgf.write_text('[components.rojo]\nenabled = true\nport = 34872\n\n[client]\napi_port = 47899\n',
                    encoding="utf-8")
    assert M._set_rojo_project({}, proj) == 0
    import tomllib
    assert tomllib.loads(cfgf.read_text(encoding="utf-8")) == {
        "components": {"rojo": {"enabled": True, "port": 34872, "project": proj}},
        "client": {"api_port": 47899}}
    assert M._set_rojo_project({}, "work/Other") == 2              # not absolute


# ------------------------------------------------------------------ slot-proc started

@pytest.mark.skipif(os.name != "nt" or not BASH, reason="slot-proc reads Windows processes")
def test_slot_proc_says_when_a_process_started(tmp_path):
    tag = f"zz-w3a-probe-{os.getpid()}"
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", tag])
    try:
        r = subprocess.run([BASH, str(WIN_DIR / "slot-proc"), "started", tag], capture_output=True,
                           text=True, timeout=120)
        assert r.returncode == 0, r.stdout + r.stderr
        import re
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", r.stdout.strip())
        r = subprocess.run([BASH, str(WIN_DIR / "slot-proc"), "started", tag + "-none"],
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 10 and r.stdout.strip() == ""
    finally:
        child.kill()
        child.wait()


def test_the_new_scripts_are_lf_and_executable():
    out = subprocess.run(["git", "ls-files", "-s", "--", "contrib/studio-slot/windows/"],
                         cwd=ROOT, capture_output=True, text=True).stdout
    modes = {ln.split("\t")[1].rsplit("/", 1)[-1]: ln.split()[0] for ln in out.splitlines()}
    for name in ("foundry-slot", "slot-secrets", "slot-checkout"):
        assert modes.get(name) == "100755", modes
        assert b"\r\n" not in (WIN_DIR / name).read_bytes()


def test_the_client_starts_its_relay_with_the_ping(monkeypatch):
    got = {}

    class Fake:
        def __init__(self, file, port=0, log=None, ops=None, reader=""):
            self.ops = ops          # v0.181.352: the ping is added once the relay exists

        def start(self):
            got.update(self.ops or {})
            got["relay"] = self
            return self

        def status(self):
            return {"tools_limited": True, "tools_refused": 3, "refused_tools": ["upload_asset"]}
    monkeypatch.setattr(R, "RelayServer", Fake)
    mgr = type("M", (), {})()
    assert R._start(mgr, {"studio": {"mcp_relay_file": "x.json"}}, lambda s: None)
    relay = got.pop("relay")
    assert set(got) == {"reopen", "ping"} and got["ping"].func is R.ping_op
    assert got["ping"].keywords == {"relay": relay}
    # v0.181.352 (D64): the ping carries the relay's counts
    assert got["ping"]({}) == {"ok": True, "state": "done", "client": R.ping_op({})["client"],
                               "tools_limited": True, "tools_refused": 3,
                               "refused_tools": ["upload_asset"]}
    assert R.relay_tools_line(got["ping"]({})) == "relay-tools: limited, 3 refused (last: upload_asset)"


@needs_bash
def test_slot_secrets_verify_needs_a_full_answer_for_the_project_and_a_place(tmp_path):
    """Review: slot-secrets exits 0 when the router does not answer or its store is locked
    (it keeps the last files), so a reseed reopened Studio on the old project's place."""
    root, sec, cfg = tmp_path / "slot", tmp_path / "sec", tmp_path / "cfg.env"
    root.mkdir()
    sec.mkdir()
    _write(root / "slot.env", "FOUNDRY_SLOT=w\nSLOT_PROJECT=other\nFOUNDRY_PROJECT=other\n"
                              "FOUNDRY_URL=https://10.0.0.2:11436\n")
    home = tmp_path / "home"
    mine = home / ".config" / "foundry-slot" / ".last-pull.json"
    mine.parent.mkdir(parents=True)
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("FOUNDRY_", "SLOT_"))},
           "FOUNDRY_SLOT_ROOT": _posix(root), "FOUNDRY_PY": _posix(sys.executable),
           "FOUNDRY_SECRETS_DIR": _posix(sec), "FOUNDRY_SLOT_CFG": _posix(cfg),
           "USERPROFILE": str(home), "HOME": _posix(home)}

    def verify():
        r = subprocess.run([BASH, str(WIN_DIR / "slot-secrets"), "--verify"], capture_output=True,
                           text=True, env=env, timeout=60)
        return r.returncode, r.stderr.strip()
    rc, why = verify()                                     # no pull yet
    assert rc == 5 and "settings for other were not pulled (the last full answer was for no " \
        "project)" in why
    (sec / ".slot-secrets.json").write_text(json.dumps({"project": "crash", "files": []}),
                                            encoding="utf-8")
    mine.write_text(json.dumps({"project": "crash", "slot": "w", "etag": ""}), encoding="utf-8")
    rc, why = verify()                                     # the last answer was the old project's
    assert rc == 5 and "the last full answer was for crash" in why
    (sec / ".slot-secrets.json").write_text(json.dumps({"project": "other", "files": []}),
                                            encoding="utf-8")
    _write(cfg, "STUDIO_OPEN='roblox-studio:1+launchmode:edit+task:EditPlace+placeId:4'\n")
    # v0.181.347 (D60): another account pulled the new project, this one did not (its own
    # settings are still the old project's): not verified
    rc, why = verify()
    assert rc == 5 and "settings for other were not pulled" in why
    mine.write_text(json.dumps({"project": "other", "slot": "w", "etag": ""}), encoding="utf-8")
    _write(cfg, "ROJO_NEVER_PLACE_IDS='1'\n")
    rc, why = verify()
    assert rc == 5 and "other names no TEST place for slot w" in why
    _write(cfg, "STUDIO_OPEN='roblox-studio:1+launchmode:edit+task:EditPlace+placeId:4'\n")
    assert verify() == (0, "")


@needs_bash
def test_a_slot_installed_before_this_release_is_not_half_moved(slot):
    """Check of the fixes: with no router in slot.env (installed before v0.181.346) the reseed
    failed only after it had marked the slot and changed slot.env and Rojo."""
    root, log = slot["root"], slot["log"]
    old = ("FOUNDRY_SLOT=w\nSLOT_PROJECT=crash\nFOUNDRY_PROJECT=crash\nSLOT_GAME=Crash\n"
           "LANES_USER=slotlanes\n")
    _write(root / "slot.env", old)
    r = slot["run"]("reseed", "--project", "other", "--game", "Other")
    assert r.returncode == 1 and "names no router (FOUNDRY_URL): run install\\slot.ps1" in r.stderr
    assert (root / "slot.env").read_text(encoding="utf-8") == old
    assert not (root / "state" / ".reseeded").exists() and not log("client.log") and not log("secrets.log")
