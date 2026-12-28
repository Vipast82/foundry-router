"""v0.181.349 (D49 W4): a Windows slot's spec check, Studio version and scripts line.

foundry_client.slot_specs (new) is the twin of the Linux foundry-slot's spec-check: the same
thresholds (`slot` per slot plus `slot_host_extra`), the same defaults, rows, levels, exit 4 on
red and the 40 GB free row with --new; it measures this PC for real (it is Windows) with the
thresholds injected through a specs.json in a folder of the test. The Windows foundry-slot runs
here for real under Git bash: spec-check (as the admin only), status's Studio version and
scripts lines (a stand-in slot-proc), doctor's info line (a real relay, as in the W3 tests).
slot-proc's new `version` verb runs for real against a harmless python process of this test
(never a process named as Studio: the live stack on this PC watches those; never its kill verb, never a gate
pattern).

ASSUMED INTERFACE (the spec leaves these names open):
- foundry_client.slot_specs.main(argv) -> int exit code (0, or 4 when a row is red); also
  `python -m foundry_client.slot_specs`. Options: --root <dir> (the base folder, C:/Foundry
  on a slot: thresholds read from <dir>/specs.json, the result written to
  <dir>/specs-result.json, the disk measured there), --slots <n> (default 1), --new, --json
  (print the result as JSON; otherwise the text lines, a red row marked "LOW").
- The result JSON is the Linux one's shape: {"kind": "slot_host", "slots": n, "ts", "level",
  "rows": [{"id", "label", "have", "min", "rec", "level", "text"}]}; row ids cores, ram, disk,
  free (min 40 with --new, else None).
- foundry-slot's base folder is ${FOUNDRY_SLOT_BASE:-<root's parent>} (spec-check writes
  <base>/specs-result.json and reads <base>/specs.json); its bin folder is
  ${FOUNDRY_SLOT_BIN:-<base>/bin} (status reads <bin>/.release, one line "0.181.349", CRLF
  tolerated). The tests set both env vars AND lay the folders out as on a slot
  (<tmp>/Foundry/studio-slot, <tmp>/Foundry/bin), so either way finds them.
- foundry-slot spec-check run as the lanes account (slot.env's LANES_USER is `id -un`): exit 1,
  stderr names "lanes account", nothing written.
- foundry-slot status: "studio: running since <t>, version <v>" ("version ?" when slot-proc
  version does not answer 0), "scripts: v<release>" or "scripts: unknown"; slot-proc is asked
  `version 'RobloxStudioBeta[.]exe'` with SLOT_PROC_OWNER set to slot.env's STUDIO_USER, and
  not asked at all when slot.env names no Studio account. Text from processes is printed with
  control characters as spaces (a bare CR cannot fake a line).
- foundry-slot doctor: "ok studio-version: <v>" right after "ok studio: running";
  "ok studio-version: not read" when unknown; never a FAIL line for it.
- slot-proc version <regex>: Studio only. 10 and no output when no matching process is named
  RobloxStudioBeta.exe; else one line, exit 0: the newest such process's file version when it
  is owned by the account SLOT_PROC_OWNER names and its executable is on a local drive under
  SLOT_PROC_STUDIO_DIR (tests; default that account's <profile>/AppData/Local/Roblox/Versions)
  with no link on the way; "?" otherwise, no file read. The usage line (exit 2) names `version`.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.client.test_windows_foundry_slot_w3a_v346 import (  # noqa: F401
    BASH, ROOT, WIN_DIR, _as_lanes, _lines, _me, _posix, _write, needs_bash, relay)

STUDIO_V = "0.704.0.7040123"
LOW = {"slot": {"min_cores": 1, "rec_cores": 1, "min_ram_gb": 1, "rec_ram_gb": 1,
                "min_disk_gb": 1, "rec_disk_gb": 1},
       "slot_host_extra": {"min_cores": 1, "rec_cores": 1, "min_ram_gb": 1, "rec_ram_gb": 1,
                           "min_disk_gb": 1, "rec_disk_gb": 1}}
HIGH = {"slot": {"min_cores": 100000, "rec_cores": 100000}, "slot_host_extra": {}}


# ------------------------------------------------------------------ foundry_client.slot_specs

def _main(argv) -> int:
    from foundry_client import slot_specs as S
    try:
        rc = S.main([str(a) for a in argv])
    except SystemExit as e:
        rc = e.code
    return 0 if rc is None else int(rc)


def _rows(res: dict) -> dict:
    return {r["id"]: r for r in res["rows"]}


def _result(base: Path) -> dict:
    return json.loads((base / "specs-result.json").read_text(encoding="utf-8"))


def test_the_defaults_when_there_is_no_specs_json_or_one_that_cannot_be_read(tmp_path, capsys):
    base = tmp_path / "Foundry"
    base.mkdir()
    rc = _main(["--root", base, "--slots", "1", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == (4 if out["level"] == "red" else 0)
    assert out == _result(base)                      # printed and written: the same result
    assert out["kind"] == "slot_host" and out["slots"] == 1
    by = _rows(out)
    # one slot (6 cores, 16 GB, 160 GB; recommended 6 / 20 / 160) plus the host's own share
    # (2 / 4 / 20): the Linux foundry-slot's defaults
    assert (by["cores"]["min"], by["cores"]["rec"]) == (8, 8)
    assert (by["ram"]["min"], by["ram"]["rec"]) == (20, 24)
    assert (by["disk"]["min"], by["disk"]["rec"]) == (180, 180)
    assert by["disk"]["label"] == "Disk size"
    # an unreadable specs.json (or one that is no object): the defaults, never a crash
    for bad in (b"\xff\xfe{not json", b"[1, 2]"):
        (base / "specs.json").write_bytes(bad)
        _main(["--root", base, "--slots", "1", "--json"])
        by = _rows(json.loads(capsys.readouterr().out))
        assert by["cores"]["min"] == 8 and by["ram"]["min"] == 20 and by["disk"]["min"] == 180


def test_the_routers_thresholds_override_the_defaults_per_slot(tmp_path, capsys):
    base = tmp_path / "Foundry"
    base.mkdir()
    (base / "specs.json").write_text(json.dumps({
        "slot": {"min_cores": 3, "rec_cores": 4, "min_ram_gb": 5, "rec_ram_gb": 6,
                 "min_disk_gb": 7, "rec_disk_gb": 8},
        "slot_host_extra": {"min_cores": 1, "rec_cores": 1, "min_ram_gb": 1, "rec_ram_gb": 1,
                            "min_disk_gb": 1, "rec_disk_gb": 1}}), encoding="utf-8")
    rc = _main(["--root", base, "--slots", "2", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["slots"] == 2
    by = _rows(out)
    assert (by["cores"]["min"], by["cores"]["rec"]) == (7, 9)
    assert (by["ram"]["min"], by["ram"]["rec"]) == (11, 13)
    assert (by["disk"]["min"], by["disk"]["rec"]) == (15, 17)
    # an empty slot_host_extra keeps its defaults (2 cores, 4 GB, 20 GB)
    (base / "specs.json").write_text(json.dumps({"slot": {"min_cores": 3, "rec_cores": 4},
                                                 "slot_host_extra": {}}), encoding="utf-8")
    _main(["--root", base, "--slots", "1", "--json"])
    by = _rows(json.loads(capsys.readouterr().out))
    assert (by["cores"]["min"], by["cores"]["rec"]) == (5, 6)
    assert by["ram"]["min"] == 16 + 4
    assert rc in (0, 4)


def test_red_exits_4_and_names_the_low_lines_else_0(tmp_path, capsys):
    base = tmp_path / "Foundry"
    base.mkdir()
    (base / "specs.json").write_text(json.dumps(HIGH), encoding="utf-8")
    assert _main(["--root", base, "--slots", "1"]) == 4
    text = capsys.readouterr().out
    assert "LOW" in text and "CPU cores" in text           # the text lines, not JSON
    res = _result(base)
    assert res["level"] == "red" and _rows(res)["cores"]["level"] == "red"
    assert "below the minimum" in _rows(res)["cores"]["text"]
    (base / "specs.json").write_text(json.dumps(LOW), encoding="utf-8")
    assert _main(["--root", base, "--slots", "1", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["level"] in ("ok", "yellow") and _rows(res)["cores"]["level"] == "ok"


def test_new_adds_the_40_gb_free_row(tmp_path, capsys):
    base = tmp_path / "Foundry"
    base.mkdir()
    (base / "specs.json").write_text(json.dumps(LOW), encoding="utf-8")
    _main(["--root", base, "--slots", "1", "--json"])
    by = _rows(json.loads(capsys.readouterr().out))
    assert not (by.get("free") or {}).get("min")              # an installed slot: no minimum
    rc = _main(["--root", base, "--slots", "1", "--new", "--json"])
    res = json.loads(capsys.readouterr().out)
    free = _rows(res)["free"]
    assert free["min"] == 40 and free["label"] == "Free disk"
    have = round(shutil.disk_usage(str(base)).free / 1024 ** 3, 1)
    assert free["level"] == ("red" if have < 40 else "ok")
    assert rc == (4 if res["level"] == "red" else 0)


def test_the_result_has_read_specs_shape_and_is_written_atomically(tmp_path, capsys):
    import time
    base = tmp_path / "Foundry"
    base.mkdir()
    (base / "specs.json").write_text(json.dumps(LOW), encoding="utf-8")
    (base / "specs-result.json").write_text("an older, broken result", encoding="utf-8")
    _main(["--root", base, "--slots", "1", "--json"])
    printed = json.loads(capsys.readouterr().out)
    res = _result(base)                                     # replaced, and whole
    assert res == printed
    assert res["level"] in ("ok", "yellow", "red")
    assert isinstance(res["ts"], (int, float)) and time.time() - res["ts"] < 300
    assert res["rows"] and all(isinstance(r, dict) for r in res["rows"])
    for r in res["rows"]:
        assert {"id", "label", "have", "level", "text"} <= set(r)
        assert r["level"] in ("ok", "yellow", "red", "info")
    assert {"cores", "ram", "disk", "free"} <= set(_rows(res))
    # nothing left beside it
    assert sorted(p.name for p in base.iterdir()) == ["specs-result.json", "specs.json"]


def test_python_m_runs_it(tmp_path):
    base = tmp_path / "Foundry"
    base.mkdir()
    (base / "specs.json").write_text(json.dumps(HIGH), encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run([sys.executable, "-m", "foundry_client.slot_specs", "--root", str(base),
                        "--json"], capture_output=True, text=True, env=env, cwd=str(tmp_path),
                       timeout=180)
    assert r.returncode == 4, r.stdout + r.stderr
    assert json.loads(r.stdout)["level"] == "red" and _result(base)["level"] == "red"


def test_slot_specs_asks_the_platform_layer_not_os_name():
    src = (ROOT / "foundry_client" / "slot_specs.py").read_text(encoding="utf-8")
    assert "os.name" not in src and "sys.platform" not in src
    assert "def main(" in src


# ------------------------------------------------------------------ the Windows foundry-slot

@pytest.fixture()
def w4(tmp_path, relay):                               # noqa: F811
    """A Windows slot laid out as slot.ps1 makes it: <tmp>/Foundry/studio-slot (the slot's
    root), <tmp>/Foundry/bin (the scripts and .release), <tmp>/Foundry (specs.json and the
    result)."""
    base = tmp_path / "Foundry"
    root = base / "studio-slot"
    (root / "state").mkdir(parents=True)
    (base / "bin").mkdir()
    _write(root / "slot.env", "FOUNDRY_SLOT=w\nSLOT_PROJECT=crash\nFOUNDRY_PROJECT=crash\n"
                              "SLOT_GAME=Crash\nFOUNDRY_URL=http://10.0.0.2:11435\n"
                              "LANES_USER=slotlanes\nSTUDIO_USER=slotstudio\n")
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
    proc = _write(tmp_path / "slot-proc", f'''#!/usr/bin/env bash
echo "$1 $2" >> "{lg}/proc.log"
case "$2" in
    *RobloxStudio*)
        case "$1" in
            started) [ "${{FAKE_STUDIO:-0}}" = 0 ] && echo 2026-12-16T02:26:18Z
                     exit ${{FAKE_STUDIO:-0}} ;;
            version) echo "${{SLOT_PROC_OWNER-unset}}" >> "{lg}/owner.log"
                     [ "${{FAKE_STUDIO:-0}}" = 0 ] || exit ${{FAKE_STUDIO}}
                     rc=${{FAKE_VERSION_RC:-0}}
                     [ "$rc" = 0 ] && echo "${{FAKE_VERSION:-{STUDIO_V}}}"
                     [ "$rc" = 3 ] && echo "slot-proc: cannot list the processes: test"
                     exit $rc ;;
            *) exit ${{FAKE_STUDIO:-0}} ;;
        esac ;;
    *rojo*) exit 10 ;;
    *) [ "${{FAKE_BUSY:-10}}" = 0 ] && printf '%b\n' "${{FAKE_BUSY_TEXT:-4242 x}}"
       exit ${{FAKE_BUSY:-10}} ;;
esac
''')
    env = {"FOUNDRY_SLOT_ROOT": _posix(root), "FOUNDRY_SLOT_BASE": _posix(base),
           "FOUNDRY_SLOT_BIN": _posix(base / "bin"), "FOUNDRY_DIR": _posix(ROOT),
           "FOUNDRY_PY": _posix(sys.executable), "FOUNDRY_SLOT_PROC": _posix(proc),
           "FOUNDRY_SLOT_SECRETS": _posix(tmp_path / "no-slot-secrets"),
           "FOUNDRY_MCP_RELAY_FILE": str(relay.file), "FOUNDRY_DOCTOR_WAIT_MS": "0",
           "HOME": _posix(tmp_path / "home")}

    def run(*args, **extra):
        e = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}
        return subprocess.run([BASH, str(WIN_DIR / "foundry-slot"), *args], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=240,
                              env={**e, **env, **extra}, input="")

    def log(name):
        f = logs / name
        out = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
        if f.exists():
            f.unlink()
        return out
    return {"base": base, "root": root, "bin": base / "bin", "run": run, "log": log}


@needs_bash
def test_spec_check_writes_its_result_in_the_base_folder(w4):
    base = w4["base"]
    (base / "specs.json").write_text(json.dumps(LOW), encoding="utf-8")
    r = w4["run"]("spec-check", "--slots", "2")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "a Windows slot has no image" not in r.stderr      # no longer refused
    res = _result(base)
    assert res["level"] in ("ok", "yellow") and res["slots"] == 2
    assert _rows(res)["cores"]["min"] == 2 * 1 + 1            # two slots plus the host's share
    assert not list(base.glob("*.tmp")) and not list(w4["root"].glob("*.tmp"))
    assert not (w4["root"] / "specs-result.json").exists()   # the base, not the slot's root
    # --json prints the same result
    r = w4["run"]("spec-check", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout) == _result(base) and json.loads(r.stdout)["slots"] == 1
    # --new: the 40 GB free row
    r = w4["run"]("spec-check", "--new", "--json")
    assert _rows(json.loads(r.stdout))["free"]["min"] == 40


@needs_bash
def test_spec_check_passes_red_through_as_exit_4(w4):
    base = w4["base"]
    (base / "specs.json").write_text(json.dumps(HIGH), encoding="utf-8")
    r = w4["run"]("spec-check")
    assert r.returncode == 4, r.stdout + r.stderr
    assert "LOW" in r.stdout and _result(base)["level"] == "red"


@needs_bash
def test_spec_check_is_refused_as_the_lanes_account(w4):
    base = w4["base"]
    (base / "specs.json").write_text(json.dumps(LOW), encoding="utf-8")
    _as_lanes(w4["root"], _me())
    r = w4["run"]("spec-check")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "lanes account" in r.stderr
    assert not (base / "specs-result.json").exists()


@needs_bash
def test_status_names_studios_version_and_the_slots_scripts(w4):
    (w4["bin"] / ".release").write_bytes(b"0.181.349\r\n")      # slot.ps1 writes it
    r = w4["run"]("status")
    assert r.returncode == 0, r.stdout + r.stderr
    lines = r.stdout.splitlines()
    assert lines[0].startswith("w (Windows): Foundry ") and lines[-1] == "idle"
    assert f"studio: running since 2026-12-16T02:26:18Z, version {STUDIO_V}" in lines
    assert "scripts: v0.181.349" in lines
    assert "version RobloxStudioBeta[.]exe" in w4["log"]("proc.log")
    assert w4["log"]("owner.log") == ["slotstudio"]       # only the Studio account's Studio
    # the version not read: "?"
    r = w4["run"]("status", FAKE_VERSION_RC="3")
    assert "studio: running since 2026-12-16T02:26:18Z, version ?" in r.stdout.splitlines()
    # Studio not running: as before
    r = w4["run"]("status", FAKE_STUDIO="10")
    assert "studio: not running" in r.stdout.splitlines()
    assert not any(x.startswith("studio:") and "version" in x for x in r.stdout.splitlines())
    # no .release (installed before v0.181.349)
    (w4["bin"] / ".release").unlink()
    r = w4["run"]("status")
    assert r.returncode == 0 and "scripts: unknown" in r.stdout.splitlines()


@needs_bash
def test_status_asks_no_version_without_a_studio_account(w4):
    root = w4["root"]
    text = (root / "slot.env").read_text(encoding="utf-8")
    _write(root / "slot.env", re.sub(r"(?m)^STUDIO_USER=.*\n", "", text))
    w4["log"]("proc.log")
    r = w4["run"]("status")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "studio: running since 2026-12-16T02:26:18Z, version ?" in r.stdout.splitlines()
    assert not [x for x in w4["log"]("proc.log") if x.startswith("version ")]
    assert w4["log"]("owner.log") == []
    r = w4["run"]("doctor", "--project", "crash", "--place-id", "333", "--roblox-user", "42")
    assert r.returncode == 0, r.stdout + r.stderr
    lines = _lines(r)
    assert lines[lines.index("ok studio: running") + 1] == "ok studio-version: not read"
    assert w4["log"]("owner.log") == []


@needs_bash
def test_a_cr_in_a_busy_processs_command_line_fakes_no_status_line(w4):
    (w4["bin"] / ".release").write_bytes(b"0.181.349\r\n")
    r = w4["run"]("status", FAKE_BUSY="0", FAKE_BUSY_TEXT=r"4242 x\rscripts: v9.9.9\x7fz")
    assert r.returncode == 0, r.stdout + r.stderr
    raw = r.stdout.replace("\r\n", "\n")
    assert "\r" not in raw and "\x7f" not in raw
    lines = raw.split("\n")
    assert [x for x in lines if x.startswith("scripts:")] == ["scripts: v0.181.349"]
    assert lines[-2] == "busy: running on the slot: 4242 x scripts: v9.9.9 z"
    # idle (the busy check) also prints it on one line
    r = w4["run"]("idle", FAKE_BUSY="0", FAKE_BUSY_TEXT=r"4242 x\rscripts: v9.9.9")
    assert r.returncode == 1 and "\r" not in r.stdout.replace("\r\n", "\n")
    assert r.stdout.replace("\r\n", "\n").count("\n") == 1


@needs_bash
def test_spec_check_uses_the_checkouts_copy_only_when_it_has_one(w4, tmp_path):
    lg = tmp_path / "py.log"
    fakepy = _write(tmp_path / "fakepy", f'''#!/usr/bin/env bash
echo "PP=${{PYTHONPATH-unset}} SAFE=${{PYTHONSAFEPATH-}} PWD=$(pwd) ARGS=$*" >> "{_posix(lg)}"
exit 0
''')
    r = w4["run"]("spec-check", FOUNDRY_PY=_posix(fakepy), PYTHONPATH="C:/elsewhere")
    assert r.returncode == 0, r.stdout + r.stderr
    got = lg.read_text(encoding="utf-8").splitlines()
    lg.unlink()
    assert len(got) == 1 and f"PP={_posix(ROOT)} " in got[0]
    assert "SAFE=1 " in got[0] and "ARGS=-P -m foundry_client.slot_specs --root " in got[0]
    # a Foundry checkout without slot_specs.py (older): no PYTHONPATH at all, the venv's own
    old = tmp_path / "old-foundry"
    (old / "foundry_client").mkdir(parents=True)
    r = w4["run"]("spec-check", FOUNDRY_PY=_posix(fakepy), FOUNDRY_DIR=_posix(old),
                  PYTHONPATH="C:/elsewhere")
    assert r.returncode == 0, r.stdout + r.stderr
    got = lg.read_text(encoding="utf-8").splitlines()
    assert len(got) == 1 and "PP=unset " in got[0], got
    assert "SAFE=1 " in got[0] and "ARGS=-P -m foundry_client.slot_specs --root " in got[0]
    assert "/Foundry ARGS=" in got[0], got               # run from the base folder


@needs_bash
def test_the_doctors_studio_version_line_is_information_only(w4):
    args = ("doctor", "--project", "crash", "--place-id", "333", "--roblox-user", "42")
    r = w4["run"](*args)
    assert r.returncode == 0, r.stdout + r.stderr
    lines = _lines(r)
    i = lines.index("ok studio: running")
    assert lines[i + 1] == f"ok studio-version: {STUDIO_V}"
    # unknown: still ok, never a FAIL and never the doctor's exit code
    for extra in ({"FAKE_VERSION_RC": "3"}, {"FAKE_VERSION_RC": "10"}):
        r = w4["run"](*args, **extra)
        assert r.returncode == 0, r.stdout + r.stderr
        lines = _lines(r)
        assert lines[lines.index("ok studio: running") + 1] == "ok studio-version: not read"
        assert not [x for x in lines if x.startswith("FAIL")]


# ------------------------------------------------------------------ slot-proc version

needs_ps = pytest.mark.skipif(not BASH or not shutil.which("powershell.exe"),
                              reason="slot-proc reads Windows processes through PowerShell")


def _slot_proc(*args, **env):
    e = {k: v for k, v in os.environ.items()
         if k not in ("SLOT_PROC_OWNER", "SLOT_PROC_STUDIO_DIR")}
    return subprocess.run([BASH, str(WIN_DIR / "slot-proc"), *args], capture_output=True,
                          text=True, timeout=120, env={**e, **env})


def _has_link_on_the_way(p: Path) -> bool:
    import stat
    for q in [p, *p.parents]:
        try:
            if os.lstat(q).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return True
        except OSError:
            return True
    return False


@needs_ps
def test_slot_proc_version_reads_no_process_not_named_studio(tmp_path):
    tag = f"zz-w4-version-probe-{os.getpid()}"
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)", tag])
    try:
        # the test's own python matches the regex, owned by this account: not Studio, so 10
        r = _slot_proc("version", tag, SLOT_PROC_OWNER=_me(), SLOT_PROC_STUDIO_DIR=str(tmp_path))
        assert r.returncode == 10 and r.stdout.strip() == "", r.stdout + r.stderr
        r = _slot_proc("version", tag + "-none", SLOT_PROC_OWNER=_me())
        assert r.returncode == 10 and r.stdout.strip() == ""
    finally:
        child.kill()
        child.wait()


@needs_bash
def test_slot_proc_version_refuses_unc_and_links_and_strips_control_characters():
    text = (WIN_DIR / "slot-proc").read_text(encoding="utf-8")
    ver = text[text.index('if ($env:SLOT_PROC_VERB -eq "version")'):]
    # Studio only, the owner's, a local drive in full form, under the folder, no link
    assert '-ieq "RobloxStudioBeta.exe"' in ver and "GetOwnerSid" in ver
    assert '"^[A-Za-z]:\\\\"' in ver and "GetFullPath($p) -cne $p" in ver
    assert 'DriveType -ne "Fixed"' in ver and "ReparsePoint" in ver
    assert "ProfileList" in ver and "AppData\\Local\\Roblox\\Versions" in ver
    # the file is read only for a process that passed every check
    assert ver.index("GetVersionInfo") > ver.index("$good += $s")
    busy = text[text.index('if ($env:SLOT_PROC_VERB -eq "busy")'):text.index('"started")')]
    assert '-replace "[\\x00-\\x1f\\x7f]", " "' in busy
    hdr = text[:text.index("set -u")]
    assert "SLOT_PROC_OWNER" in hdr and "\\\\server" in hdr


@needs_bash
def test_slot_proc_names_version_in_its_usage():
    r = subprocess.run([BASH, str(WIN_DIR / "slot-proc"), "frob", "x"], capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 2 and "version" in r.stderr
    r = subprocess.run([BASH, str(WIN_DIR / "slot-proc"), "version"], capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 2
    text = (WIN_DIR / "slot-proc").read_text(encoding="utf-8")
    assert "slot-proc version <regex>" in text
