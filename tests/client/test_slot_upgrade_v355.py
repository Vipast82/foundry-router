"""v0.181.355 (slot upgrade): a Windows slot upgrades itself, the slot side (contracts U1, U2).

slot-upgrade.ps1 runs here with -File under pwsh and Windows PowerShell 5.1 against temp folders:
its text with stand-ins put in front of its main flow for what touches the system (elevation,
icacls, the ScheduledTasks cmdlets: each records its arguments). Nothing here registers a task or
changes an ACL. The installer it runs is a stand-in script (-Installer), started for real with
-Shell (the PowerShell running the test). foundry-slot runs under Git bash with a stand-in
PowerShell and slot-proc (the w4 fixture's slot layout: <tmp>/Foundry/studio-slot, bin), and once
end to end with the real PowerShell running the stand-in-fed slot-upgrade.ps1 from the slot's bin.
"""
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.client.test_windows_foundry_slot_w3a_v346 import (  # noqa: F401
    BASH, ROOT, WIN_DIR, _as_lanes, _me, _posix, _write, needs_bash, relay)
from tests.client.test_windows_w4_v349 import w4  # noqa: F401

SCRIPT = WIN_DIR / "slot-upgrade.ps1"
PS51 = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
SHELLS = [x for x in (shutil.which("pwsh"), PS51 if Path(PS51).exists() else None) if x]
needs_ps = pytest.mark.skipif(not SHELLS, reason="no PowerShell")
MAIN = "# ------------------------------------------------------------------ the main flow"
TASK = "Foundry slot upgrade"

# the system's parts replaced (after the script's own functions): each records what it got
STUBS = r'''
function Rec([string]$t) { [IO.File]::AppendAllText($env:UP_LOG, $t + "`n") }
function Test-Elevated { return ($env:UP_ELEVATED -ne "0") }
function Get-CurrentUser { return "PC1\slotadmin" }
function Invoke-Icacls([string[]]$A) {
    Rec ("icacls " + ($A -join " "))
    if ($env:UP_ICACLS_FAIL -and ($A -join " ").Contains($env:UP_ICACLS_FAIL)) { throw "icacls $($A[0]) exited 5" }
}
function New-UpTask([string]$State, [string]$Odd) {
    # the task by that name: ours (this account, the real one, so the real SID check runs; S4U,
    # Highest, Windows PowerShell running bin\slot-upgrade.ps1), or one that differs in one part
    # (UP_FOREIGN: a task another account made; v0.181.355 fix F1)
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $logon = "S4U"; $level = "Highest"; $exe = $Shell
    $argt = "-NoProfile -ExecutionPolicy Bypass -File `"$Root\bin\slot-upgrade.ps1`" -Root `"$Root`""
    switch ($Odd) {
        "user" { $user = "S-1-5-19" }
        "nouser" { $user = "NoSuchAccount355x" }
        "logon" { $logon = "Interactive" }
        "level" { $level = "Limited" }
        "exe" { $exe = "C:\Users\Public\powershell.exe" }
        "args" { $argt += " -Installer C:\Users\Public\x.ps1" }
        "quoted" { $exe = "`"$Shell`"" }
    }
    $acts = @([pscustomobject]@{ Execute = $exe; Arguments = $argt })
    if ($Odd -eq "two") { $acts += [pscustomobject]@{ Execute = "cmd.exe"; Arguments = "/c whoami" } }
    if ($Odd -eq "noprincipal") { return [pscustomobject]@{ State = $State; Principal = $null; Actions = $acts } }
    return [pscustomobject]@{ State = $State; Actions = $acts
                              Principal = [pscustomobject]@{ UserId = $user; LogonType = $logon; RunLevel = $level } }
}
function Get-ScheduledTask {
    param([string]$TaskPath, [string]$TaskName)
    Rec "get $TaskPath$TaskName"
    if (-not $env:UP_TASK_STATE) { return $null }
    return (New-UpTask $env:UP_TASK_STATE $env:UP_FOREIGN)
}
function Get-ScheduledTaskInfo {
    # v0.181.355 (fix round 2): the task's last result (UP_LAST_RESULT; 267011 = 0x41303, the task
    # has not run yet); UP_INFO_FAIL makes it throw
    param([string]$TaskPath, [string]$TaskName)
    Rec "info $TaskPath$TaskName"
    if ($env:UP_INFO_FAIL) { throw $env:UP_INFO_FAIL }
    $v = 267011; if ($env:UP_LAST_RESULT) { $v = [uint32]$env:UP_LAST_RESULT }
    return [pscustomobject]@{ LastTaskResult = [uint32]$v }
}
function New-ScheduledTaskAction { param([string]$Execute, [string]$Argument, [string]$WorkingDirectory)
    Rec "action $Execute|$Argument|$WorkingDirectory"; return "act" }
function New-ScheduledTaskPrincipal { param([string]$UserId, [string]$LogonType, [string]$RunLevel)
    Rec "principal $UserId|$LogonType|$RunLevel"; return "prin" }
function New-TimeSpan { param($Hours, $Minutes) return "${Hours}h" }
function New-ScheduledTaskSettingsSet { param($ExecutionTimeLimit, [switch]$AllowStartIfOnBatteries, [switch]$DontStopIfGoingOnBatteries, $MultipleInstances)
    Rec "settings $ExecutionTimeLimit|$AllowStartIfOnBatteries|$DontStopIfGoingOnBatteries|$MultipleInstances"; return "set" }
function Register-ScheduledTask { param([string]$TaskPath, [string]$TaskName, $Action, $Principal, $Settings, [switch]$Force)
    Rec "register $TaskPath$TaskName|$Action|$Principal|$Settings|$Force"
    if ($env:UP_MARK_COPY) { [IO.File]::WriteAllText($env:UP_MARK_COPY, [IO.File]::ReadAllText($markFile)) }
    if ($env:UP_REGISTER_FAIL) { throw $env:UP_REGISTER_FAIL } }
function Start-ScheduledTask { param([string]$TaskPath, [string]$TaskName)
    Rec "start $TaskPath$TaskName"
    if ($env:UP_START_FAIL) { throw $env:UP_START_FAIL } }
function Unregister-ScheduledTask { param([string]$TaskPath, [string]$TaskName)
    Rec "unregister $TaskPath$TaskName" }
'''

# the installer's stand-in: what it was given, what it read on standard input, the record's state
# while it ran; its output, release mark and exit code from the environment
FAKE_INSTALLER = r'''
param([switch]$Repair, [switch]$Unattended, [string]$Root = "", [string]$LanesUser = "", [string]$StudioUser = "")
$in = [Console]::In.ReadToEnd()
$rec = ""
try { $rec = [IO.File]::ReadAllText((Join-Path $Root "studio-slot\upgrade.json")) } catch { }
# v0.181.355 (fixes F3, F10): the busy marker at the start and after a wait, the marker's owner
# this run was given, and a long-lived process of its own (Start-Process -Wait would wait for it)
$mf = Join-Path $Root "studio-slot\slot-busy.upgrade"
$m1 = ""; try { $m1 = [IO.File]::ReadAllText($mf) } catch { }
if ($env:UP_FAKE_SLEEP_MS) { Start-Sleep -Milliseconds ([int]$env:UP_FAKE_SLEEP_MS) }
$m2 = ""; try { $m2 = [IO.File]::ReadAllText($mf) } catch { }
if ($env:UP_FAKE_CHILD) {
    $c = Start-Process -FilePath ([Diagnostics.Process]::GetCurrentProcess().Path) -WindowStyle Hidden -PassThru `
        -ArgumentList "-NoProfile", "-Command", "Start-Sleep 90"
    [IO.File]::WriteAllText($env:UP_FAKE_CHILD, [string]$c.Id)
}
$idle = ""
if ($env:UP_BASH) { $idle = ((& $env:UP_BASH -lc "'$env:UP_FS' idle" 2>&1) -join " ") + " rc=$LASTEXITCODE" }
$got = [ordered]@{ keys = @($PSBoundParameters.Keys | Sort-Object); root = $Root; lanes = $LanesUser;
                   studio = $StudioUser; stdin = $in.Length; record = $rec;
                   mark_env = [string]$env:FOUNDRY_SLOT_UPGRADE_MARK; mark1 = $m1; mark2 = $m2; idle = $idle }
[IO.File]::WriteAllText($env:UP_GOT, ($got | ConvertTo-Json -Compress))
Write-Host "Foundry Studio slot installer (Windows, lanes)"
[Console]::Error.WriteLine("a warning on stderr")
foreach ($l in ($env:UP_FAKE_OUT -split '\|')) { Write-Host $l }
if ($env:UP_FAKE_RELEASE -eq "-") { Remove-Item -LiteralPath (Join-Path $Root "bin\.release") -Force -ErrorAction SilentlyContinue }
elseif ($env:UP_FAKE_RELEASE) { [IO.File]::WriteAllText((Join-Path $Root "bin\.release"), $env:UP_FAKE_RELEASE + "`n") }
exit ([int]$env:UP_FAKE_RC)
'''


def _q(p) -> str:
    return "'" + str(p).replace("'", "''") + "'"


def _spliced() -> str:
    s = SCRIPT.read_text(encoding="utf-8")
    i = s.index(MAIN)
    return s[:i] + STUBS + s[i:]


def _iso(delta_s: float = 0) -> str:
    t = datetime.now(timezone.utc) + timedelta(seconds=delta_s)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture()
def up(tmp_path):
    base = tmp_path / "Foundry"
    slot = base / "studio-slot"
    slot.mkdir(parents=True)
    (base / "bin").mkdir()
    (base / "bin" / ".release").write_text("0.181.354\n", encoding="utf-8")
    (base / "bin" / "slot-upgrade.ps1").write_text("# the copy in bin (the task runs it)\n", encoding="utf-8")
    inst = tmp_path / "fake-installer.ps1"
    inst.write_text(FAKE_INSTALLER, encoding="utf-8")
    script = tmp_path / "slot-upgrade-t.ps1"
    script.write_text(_spliced(), encoding="utf-8")
    log = tmp_path / "rec.txt"
    got = tmp_path / "got.json"

    def sj(**over):
        d = {"router": "http://10.0.0.2:11435", "fingerprint": "", "slot": "w", "project": "crash",
             "lanes_user": "slotlanes", "lanes_keys": "C:\\ProgramData\\ssh\\foundry_lanes_keys",
             "studio_user": "slotstudio", "studio_sid": "S-1-5-21-1-2-3-1001"}
        d.update(over)
        d = {k: v for k, v in d.items() if v is not None}
        (slot / "slot.json").write_text(json.dumps(d), encoding="utf-8")

    def record(rec=None, raw=None):
        f = slot / "upgrade.json"
        if raw is not None:
            f.write_text(raw, encoding="utf-8")
        elif rec is None:
            f.unlink(missing_ok=True)
        else:
            f.write_text(json.dumps(rec), encoding="utf-8")

    def read_record():
        return json.loads((slot / "upgrade.json").read_text(encoding="utf-8"))

    def run(shell, *args, installer=None, **env):
        log.write_text("", encoding="utf-8")
        got.unlink(missing_ok=True)
        e = {**os.environ, "UP_LOG": str(log), "UP_GOT": str(got), "UP_ELEVATED": "1",
             "UP_TASK_STATE": "", "UP_FAKE_RC": "0", "UP_FAKE_RELEASE": "0.181.355",
             "UP_FAKE_OUT": "== 8/8 ready|   OK  release 0.181.355 in C:\\Foundry\\bin\\.release",
             **env}
        r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-File", str(script), "-Root", str(base), "-Installer", str(installer or inst),
                            "-Shell", shell, *args],
                           capture_output=True, text=True, timeout=240, env=e)
        rec = log.read_text(encoding="utf-8").splitlines()
        g = json.loads(got.read_text(encoding="utf-8-sig")) if got.exists() else None
        return r, rec, g

    return {"base": base, "slot": slot, "run": run, "sj": sj, "record": record,
            "read_record": read_record, "tmp": tmp_path}


def _last(r):
    lines = [x for x in r.stdout.splitlines() if x.strip()]
    return lines[-1] if lines else ""


# ------------------------------------------------------------------ the script itself

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_both_powershells_parse_slot_upgrade(shell):
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command",
                        "$e=$null; [void][System.Management.Automation.Language.Parser]::"
                        f"ParseFile('{SCRIPT}',[ref]$null,[ref]$e); "
                        "if ($e) { $e | % { $_.Message } }; $e.Count"],
                       capture_output=True, text=True, timeout=120)
    assert r.stdout.strip().splitlines()[-1] == "0", r.stdout + r.stderr


def test_slot_upgrade_text():
    raw = SCRIPT.read_bytes()
    assert b"\r\n" not in raw and all(b < 128 for b in raw)      # Windows PowerShell 5.1 reads it
    s = SCRIPT.read_text(encoding="utf-8")
    head = s[:s.index(MAIN)]
    # the installer path defaults to the slot's own release; the shell to Windows PowerShell
    assert '$Installer = Join-Path $Root "app\\install\\slot.ps1"' in s
    assert '$Shell = Join-Path $env:SystemRoot "System32\\WindowsPowerShell\\v1.0\\powershell.exe"' in s
    # the task: one-shot (no trigger), the current account, S4U, Highest, unregistered at the end
    reg = head[head.index("function Register-UpgradeTask"):head.index("function Remove-UpgradeTask")]
    assert "-LogonType S4U -RunLevel Highest" in reg and "Trigger" not in reg
    assert '$TaskName = "Foundry slot upgrade"' in head
    assert "Start-ScheduledTask" in reg
    run = head[head.index("function Invoke-UpgradeRun"):]
    assert run.index("} finally {") < run.index("Remove-UpgradeTask")
    # the installer: -Repair -Unattended, its standard input an empty file, its output kept
    inst = head[head.index("function Invoke-Installer"):head.index("function Invoke-UpgradeRun")]
    assert '-File `"$Installer`" -Repair -Unattended -Root `"$Root`" -LanesUser $($Acct.Lanes)' in inst
    assert "-RedirectStandardInput $in" in inst and "-RedirectStandardOutput $out" in inst
    # every system call goes through the small named functions the tests replace
    for name in ("icacls.exe", "Get-ScheduledTaskInfo", "Register-ScheduledTask", "Unregister-ScheduledTask",
                 "Start-ScheduledTask", "IsInRole"):
        assert s.count(name) == 1, name
    assert len(re.findall(r"Get-ScheduledTask(?!Info)", s)) == 1


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_check_says_who_may_start_and_whether_one_runs(up, shell):
    run = up["run"]
    r, rec, _ = run(shell, "-Check", UP_ELEVATED="0")
    assert r.returncode == 1 and _last(r) == "upgrade: FAIL not the administrator", r.stdout + r.stderr
    assert rec == []
    r, rec, _ = run(shell, "-Check")
    assert r.returncode == 0 and _last(r) == "upgrade: may start", r.stdout + r.stderr
    assert rec == [f"get \\{TASK}"]
    assert not (up["slot"] / "upgrade.json").exists()           # changes nothing
    # its task runs: since the record's time (a record of another state: since now)
    at = _iso(-600)
    up["record"]({"state": "running", "from": "0.181.354", "at": at})
    r, rec, _ = run(shell, "-Check", UP_TASK_STATE="Running")
    assert r.returncode == 0 and _last(r) == f"upgrade: running since {at}", r.stdout
    up["record"]({"state": "ok", "from": "0.181.353", "to": "0.181.354", "at": at, "rc": 0, "last": "x"})
    r, rec, _ = run(shell, "-Check", UP_TASK_STATE="Queued")
    assert re.fullmatch(r"upgrade: running since \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", _last(r)) and at not in _last(r)
    # no task, a record running less than 2 hours ago, or started less than 5 minutes ago: still
    # running (v0.181.355 fix round 2: one started 10 minutes ago whose task never ran: may start)
    up["record"]({"state": "running", "from": "0.181.354", "at": at})
    r, rec, _ = run(shell, "-Check")
    assert _last(r) == f"upgrade: running since {at}", r.stdout
    fresh = _iso(-60)
    up["record"]({"state": "started", "from": "0.181.354", "at": fresh})
    r, rec, _ = run(shell, "-Check")
    assert _last(r) == f"upgrade: running since {fresh}", r.stdout
    up["record"]({"state": "started", "from": "0.181.354", "at": at})
    r, rec, _ = run(shell, "-Check")
    assert _last(r) == "upgrade: may start", r.stdout
    # 2 hours and no task (or a task that is only Ready): stopped part way, may start again
    old = _iso(-7300)
    up["record"]({"state": "running", "from": "0.181.354", "at": old})
    for ts in ("", "Ready"):
        r, rec, _ = run(shell, "-Check", UP_TASK_STATE=ts)
        assert r.returncode == 0 and _last(r) == "upgrade: may start", r.stdout
    # one that ended, or a record that cannot be read: may start
    up["record"]({"state": "failed", "from": "0.181.354", "at": at, "rc": 1, "last": "X busy"})
    assert _last(run(shell, "-Check")[0]) == "upgrade: may start"
    up["record"](raw="{not json")
    assert _last(run(shell, "-Check")[0]) == "upgrade: may start"


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_start_writes_the_record_and_starts_the_one_shot_task(up, shell):
    run, base = up["run"], up["base"]
    r, rec, _ = run(shell, "-Start")
    assert r.returncode == 0 and _last(r) == "upgrade: started", r.stdout + r.stderr
    d = up["read_record"]()
    assert list(d) == ["state", "from", "at"] and d["state"] == "started" and d["from"] == "0.181.354"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", d["at"])
    bin_ps1 = base / "bin" / "slot-upgrade.ps1"
    assert rec[:2] == [f"get \\{TASK}", f"get \\{TASK}"]
    # the record: staged in an admin-only folder of the root, its own permissions, then moved
    ic = [x for x in rec if x.startswith("icacls ")]
    assert len(ic) == 3, rec
    stage = ic[0].split()[1]
    assert re.fullmatch(re.escape(str(base)) + r"\\\.new-[0-9a-f]{32}", stage), ic
    assert ic[0] == f"icacls {stage} /inheritance:r /grant:r *S-1-5-32-544:(OI)(CI)F *S-1-5-18:(OI)(CI)F /L"
    assert ic[1] == f"icacls {stage}\\upgrade.json /setowner *S-1-5-32-544 /L"
    assert ic[2] == f"icacls {stage}\\upgrade.json /inheritance:r /grant:r *S-1-5-32-544:(F) *S-1-5-18:(F) /L"
    assert not Path(stage).exists()
    rest = [x for x in rec if not x.startswith(("icacls ", "get "))]
    assert rest == [
        f"unregister \\{TASK}",
        f"action {shell}|-NoProfile -ExecutionPolicy Bypass -File \"{bin_ps1}\" -Root \"{base}\"|{base}",
        "principal PC1\\slotadmin|S4U|Highest",
        "settings 3h|True|True|IgnoreNew",
        f"register \\{TASK}|act|prin|set|False",
        f"start \\{TASK}"], rec
    # while it runs: nothing new
    r, rec, _ = run(shell, "-Start", UP_TASK_STATE="Running")
    assert _last(r) == f"upgrade: running since {d['at']}" and not [x for x in rec if x.startswith("register")]
    assert up["read_record"]() == d
    # unelevated: refused, nothing written
    up["record"](None)
    r, rec, _ = run(shell, "-Start", UP_ELEVATED="0")
    assert r.returncode == 1 and _last(r) == "upgrade: FAIL not the administrator" and rec == []
    assert not (up["slot"] / "upgrade.json").exists()


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_task_that_does_not_start_is_a_failed_record(up, shell):
    run, base = up["run"], up["base"]
    r, rec, _ = run(shell, "-Start", UP_START_FAIL="The service is not available")
    want = f"the task '{TASK}' did not start (The service is not available)"
    assert r.returncode == 1 and _last(r) == f"upgrade: FAIL {want}", r.stdout + r.stderr
    d = up["read_record"]()
    assert d["state"] == "failed" and d["rc"] == -1 and d["last"] == want and d["from"] == "0.181.354"
    assert f"unregister \\{TASK}" in rec and not [x for x in rec if x.startswith("start ")][1:]
    # the copy in bin missing (older scripts): nothing written, nothing registered
    up["record"](None)
    (base / "bin" / "slot-upgrade.ps1").unlink()
    r, rec, _ = run(shell, "-Start")
    assert r.returncode == 1 and _last(r).startswith(f"upgrade: FAIL no {base}\\bin\\slot-upgrade.ps1 ")
    assert "run install\\slot.ps1 -Repair by hand" in _last(r)
    assert not (up["slot"] / "upgrade.json").exists() and not [x for x in rec if "register" in x]
    # a record that cannot be written: refused before the task
    (base / "bin" / "slot-upgrade.ps1").write_text("#\n", encoding="utf-8")
    r, rec, _ = run(shell, "-Start", UP_ICACLS_FAIL="/inheritance:r /grant:r *S-1-5-32-544:(OI)")
    assert r.returncode == 1 and "upgrade.json could not be written (icacls " in _last(r), r.stdout
    assert not [x for x in rec if x.startswith("register")]
    assert not list(base.glob(".new-*"))
    # two modes at once
    r, _, _ = run(shell, "-Start", "-Check")
    assert r.returncode == 1 and _last(r) == "upgrade: FAIL say one of -Check, -Start or -Status"


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_status_reads_the_record_as_one_line(up, shell):
    run = up["run"]
    r, rec, _ = run(shell, "-Status", UP_ELEVATED="0")
    assert r.returncode == 0 and r.stdout.strip() == "upgrade: none", r.stdout + r.stderr
    at = _iso(-60)
    up["record"]({"state": "started", "from": "0.181.354", "at": at})
    r, rec, _ = run(shell, "-Status")
    assert r.stdout.strip() == f"upgrade: started {at}" and rec == []      # no task asked
    up["record"]({"state": "ok", "from": "0.181.354", "to": "0.181.355", "at": at, "rc": 0,
                  "last": "   OK  release 0.181.355 in C:\\Foundry\\bin\\.release"})
    r, _, _ = run(shell, "-Status")
    assert r.stdout.strip() == (f"upgrade: ok {at} rc 0 to v0.181.355: OK  release 0.181.355 in "
                                "C:\\Foundry\\bin\\.release")
    # control characters as spaces (a CR cannot fake a line), the last line cut to 200
    up["record"]({"state": "failed", "from": "0.181.354", "to": "", "at": at, "rc": 1,
                  "last": "X stop\rscripts: v9.9.9\x1b" + "y" * 300})
    r, _, _ = run(shell, "-Status")
    out = r.stdout.replace("\r\n", "\n")
    assert out.count("\n") == 1 and "\r" not in out and "\x1b" not in out, repr(out)
    line = out.strip()
    assert line.startswith(f"upgrade: failed {at} rc 1: X stop scripts: v9.9.9 yyy")
    assert len(line.split(": ", 1)[1].split(" rc 1: ", 1)[1]) == 200
    # a vertical tab, NEL and the Unicode line and paragraph separators too (the coordinator
    # splits at newlines only, but other readers split at those)
    up["record"]({"state": "failed", "from": "0.181.354", "at": at, "rc": 1,
                  "last": "a\x0bb\x85c\u2028d\u2029e"})
    r, _, _ = run(shell, "-Status")
    assert r.stdout.strip() == f"upgrade: failed {at} rc 1: a b c d e", repr(r.stdout)
    # started or running for 2 hours with no task: stopped part way; its task still running: as is
    old = _iso(-7300)
    up["record"]({"state": "running", "from": "0.181.354", "at": old})
    r, rec, _ = run(shell, "-Status")
    assert r.stdout.strip() == f"upgrade: failed {old}: stopped part way" and rec == [f"get \\{TASK}"]
    r, _, _ = run(shell, "-Status", UP_TASK_STATE="Running")
    assert r.stdout.strip() == f"upgrade: running {old}"
    # v0.181.355 (fix round 2): still "started" (its run never began): the task never ran
    up["record"]({"state": "started", "from": "0.181.354", "at": old})
    assert run(shell, "-Status", UP_TASK_STATE="Ready")[0].stdout.strip() == \
        f"upgrade: failed {old}: the task never ran (last result 267011)"
    # a record that cannot be read: unknown, never a state it does not hold
    for raw, why in (("{not json", "upgrade.json cannot be read"), ("[1]", "upgrade.json is not a JSON object"),
                     (json.dumps({"state": "done", "at": at}), "upgrade.json names no state"),
                     (json.dumps({"state": "ok", "at": "yesterday"}), "upgrade.json names no time")):
        up["record"](raw=raw)
        r, _, _ = run(shell, "-Status")
        assert r.returncode == 0 and r.stdout.strip() == f"upgrade: unknown ({why})", (raw, r.stdout)
    # an unchecked release and an rc that is no number are left out
    up["record"]({"state": "ok", "from": "x", "to": "v1/../2", "at": at, "rc": "0"})
    assert run(shell, "-Status")[0].stdout.strip() == f"upgrade: ok {at}"


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_tasks_run_repairs_unattended_and_records_ok(up, shell):
    run, base, slot = up["run"], up["base"], up["slot"]
    up["sj"]()
    started = _iso(-30)
    up["record"]({"state": "started", "from": "0.181.354", "at": started})
    (slot / "upgrade.log").write_text("an older run's log\n", encoding="utf-8")
    r, rec, got = run(shell)
    assert r.returncode == 0, r.stdout + r.stderr
    # the installer: -Repair -Unattended with the slot's accounts, nothing on standard input,
    # while the record said running
    assert got["keys"] == ["LanesUser", "Repair", "Root", "StudioUser", "Unattended"], got
    assert (got["root"], got["lanes"], got["studio"], got["stdin"]) == (str(base), "slotlanes", "slotstudio", 0)
    during = json.loads(got["record"])
    assert during["state"] == "running" and during["from"] == "0.181.354"
    d = up["read_record"]()
    assert list(d) == ["state", "from", "to", "at", "rc", "last"]
    assert (d["state"], d["from"], d["to"], d["rc"]) == ("ok", "0.181.354", "0.181.355", 0)
    assert d["last"] == "OK  release 0.181.355 in C:\\Foundry\\bin\\.release"
    # the log: the last run's only, stdout then stderr, admin-only (staged and moved)
    log = (slot / "upgrade.log").read_text(encoding="utf-8")
    assert "older run" not in log
    assert log.splitlines()[0] == "Foundry Studio slot installer (Windows, lanes)"
    assert log.splitlines()[-2:] == ["--- stderr ---", "a warning on stderr"]
    assert "== 8/8 ready" in log
    ic = [x for x in rec if x.startswith("icacls ")]
    run_dir = slot / "upgrade-run"
    # the running record (staged), then the run folder before the installer starts
    assert ic[3] == f"icacls {run_dir} /inheritance:r /grant:r *S-1-5-32-544:(OI)(CI)F *S-1-5-18:(OI)(CI)F /L", ic
    assert [x for x in ic if "upgrade.log /inheritance:r /grant:r *S-1-5-32-544:(F) *S-1-5-18:(F) /L" in x]
    assert not run_dir.exists() and not list(base.glob(".new-*"))
    # its task unregistered at the end, never registered or started here
    assert rec[-1] == f"unregister \\{TASK}"
    assert not [x for x in rec if x.startswith(("register", "start"))]
    # no Studio account: no -StudioUser
    up["sj"](studio_user="", studio_sid="")
    r, rec, got = run(shell)
    assert r.returncode == 0 and got["keys"] == ["LanesUser", "Repair", "Root", "Unattended"], got


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_tasks_run_records_a_failure(up, shell):
    run, base, slot = up["run"], up["base"], up["slot"]
    up["sj"]()
    up["record"]({"state": "started", "from": "0.181.354", "at": _iso(-30)})
    busy = ("X the slot is busy: its slot lock (C:\\Foundry\\studio-slot\\.slot.lock.d) was held for "
            "5 minutes (a gate or a reseed runs): run this again (-Repair) when it is idle. Foundry was not moved")
    r, rec, got = run(shell, UP_FAKE_RC="1", UP_FAKE_RELEASE="", UP_FAKE_OUT="== 4/8 Foundry|" + busy + "|  ")
    assert r.returncode == 1, r.stdout + r.stderr
    d = up["read_record"]()
    assert (d["state"], d["rc"], d["from"], d["to"]) == ("failed", 1, "0.181.354", "0.181.354")
    assert d["last"] == busy[:200]
    assert rec[-1] == f"unregister \\{TASK}"
    # exit 0 without a release mark: failed, naming it
    r, rec, got = run(shell, UP_FAKE_RELEASE="-")
    d = up["read_record"]()
    assert r.returncode == 1 and (d["state"], d["rc"], d["to"]) == ("failed", 0, "")
    assert d["last"] == f"the installer ended (exit 0) without its release mark ({base}\\bin\\.release)"
    (base / "bin" / ".release").write_text("0.181.354\n", encoding="utf-8")
    # slot.json missing or naming no lanes account: failed before the installer runs
    (slot / "slot.json").unlink()
    r, rec, got = run(shell)
    d = up["read_record"]()
    assert r.returncode == 1 and got is None and d["state"] == "failed" and d["rc"] == -1
    assert d["last"] == (f"slot-upgrade: no {slot}\\slot.json (the installer's record): run install\\slot.ps1 "
                         "-Repair by hand")
    assert rec[-1] == f"unregister \\{TASK}"
    for over, part in (({"lanes_user": "bad name"}, "names no lanes account (lanes_user)"),
                       ({"lanes_user": None}, "names no lanes account (lanes_user)"),
                       ({"studio_user": "a\"b"}, "studio_user is not an account name"),
                       ({"router": "http://evil/../x"}, "names no router address")):
        up["sj"](**over)
        r, rec, got = run(shell)
        d = up["read_record"]()
        assert r.returncode == 1 and got is None and d["state"] == "failed" and part in d["last"], (over, d)
    # unelevated: failed, the installer never ran
    up["sj"]()
    r, rec, got = run(shell, UP_ELEVATED="0")
    d = up["read_record"]()
    assert r.returncode == 1 and got is None and d["last"].startswith("slot-upgrade: not elevated")
    # no installer (no C:\Foundry\app): failed, naming it
    r, rec, got = run(shell, installer=up["tmp"] / "no-such-installer.ps1")
    d = up["read_record"]()
    assert r.returncode == 1 and d["state"] == "failed" and "no installer at" in d["last"], d


# ------------------------------------------------------------------ foundry-slot (Git bash)

def _fake_ps(tmp_path, root):
    lg = _posix(tmp_path / "logs")
    return _write(tmp_path / "fakeps-up", f'''#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{lg}/ps.log"
case "$*" in
    *" -Check"*) printf '%b' "${{FAKE_CHECK-upgrade: may start\\n}}"; exit ${{FAKE_CHECK_RC:-0}} ;;
    *" -Start"*) [ -d "{_posix(root)}/.slot.lock.d" ] && echo "lock held" >> "{lg}/ps.log"
        printf '%b' "${{FAKE_START-upgrade: started\\n}}"; exit ${{FAKE_START_RC:-0}} ;;
    *" -Status"*) printf '%b' "${{FAKE_STATUS-upgrade: ok 2026-12-18T10:00:00Z rc 0 to v0.181.355: OK  release\\n}}"; exit 0 ;;
esac
exit 99
''')


def _fake_proc(tmp_path):
    lg = _posix(tmp_path / "logs")
    return _write(tmp_path / "slot-proc-up", f'''#!/usr/bin/env bash
echo "$1 $2 mine=${{SLOT_PROC_MINE-unset}}" >> "{lg}/proc.log"
case "$2" in
    *RobloxStudio*) exit 10 ;;
    *) [ "${{FAKE_BUSY:-10}}" = 0 ] && echo "4242 python -m foundry_coordinator.studio_calls"
       exit ${{FAKE_BUSY:-10}} ;;
esac
''')


@pytest.fixture()
def fs(w4, tmp_path):
    root, base = w4["root"], w4["base"]
    (base / "bin" / "slot-upgrade.ps1").write_text("# stand-in: the fake PowerShell answers\n", encoding="utf-8")
    env = {"FOUNDRY_POWERSHELL": _posix(_fake_ps(tmp_path, root)),
           "FOUNDRY_SLOT_PROC": _posix(_fake_proc(tmp_path))}

    def run(*args, **extra):
        return w4["run"](*args, **env, **extra)
    return {**w4, "run": run, "env": env}


@needs_bash
def test_upgrade_starts_the_task_when_idle_under_the_slot_lock(fs):
    root, base, log = fs["root"], fs["base"], fs["log"]
    r = fs["run"]("upgrade")
    assert r.returncode == 0 and r.stdout.splitlines() == ["upgrade: started"], r.stdout + r.stderr
    calls = log("ps.log")
    up = _posix(base / "bin" / "slot-upgrade.ps1")
    assert calls == [f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -File {up} -Root {_posix(base)} -Check",
                     f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -File {up} -Root {_posix(base)} -Start",
                     "lock held"], calls
    assert not (root / ".slot.lock.d").exists()                       # let go at the end
    # the busy check counts only the admin's own processes (as the installer's idle check)
    assert [x for x in log("proc.log") if "foundry_coordinator" in x][0].endswith(" mine=1")
    # the slot's root with a trailing slash: the same Foundry root
    r = fs["run"]("upgrade", FOUNDRY_SLOT_ROOT=_posix(root) + "/")
    assert r.returncode == 0 and f"-Root {_posix(base)} -Check" in log("ps.log")[0]


@needs_bash
def test_upgrade_says_busy_or_running_and_starts_nothing(fs):
    root, log = fs["root"], fs["log"]
    r = fs["run"]("upgrade", FAKE_BUSY="0")
    assert r.returncode == 3 and r.stdout.splitlines() == [
        "upgrade: busy running on the slot: 4242 python -m foundry_coordinator.studio_calls"], r.stdout
    assert not [x for x in log("ps.log") if x.endswith("-Start")]
    # the slot lock held (a gate or a reseed): busy at once
    (root / ".slot.lock.d").mkdir()
    (root / ".slot.lock.d" / "owner").write_text("gate", encoding="utf-8")
    t0 = time.time()
    r = fs["run"]("upgrade")
    assert r.returncode == 3 and r.stdout.splitlines() == ["upgrade: busy the slot lock is held"], r.stdout
    assert time.time() - t0 < 60 and (root / ".slot.lock.d" / "owner").read_text(encoding="utf-8") == "gate"
    assert not [x for x in log("ps.log") if x.endswith("-Start")]
    shutil.rmtree(root / ".slot.lock.d")
    log("proc.log")
    # one runs: its line, exit 0, no lock taken, nothing started
    r = fs["run"]("upgrade", FAKE_CHECK=r"upgrade: running since 2026-12-18T09:00:00Z\r\n", FAKE_BUSY="0")
    assert r.returncode == 0 and r.stdout.splitlines() == ["upgrade: running since 2026-12-18T09:00:00Z"]
    assert len(log("ps.log")) == 1 and log("proc.log") == []
    # -Start found one running after all (under the lock): its line, exit 0
    r = fs["run"]("upgrade", FAKE_START=r"upgrade: running since 2026-12-18T09:00:01Z\n")
    assert r.returncode == 0 and r.stdout.splitlines() == ["upgrade: running since 2026-12-18T09:00:01Z"]


@needs_bash
def test_upgrade_is_the_administrators_only(fs):
    root, log = fs["root"], fs["log"]
    r = fs["run"]("upgrade", FAKE_CHECK=r"upgrade: FAIL not the administrator\n", FAKE_CHECK_RC="1")
    assert r.returncode == 1 and r.stdout.splitlines() == ["upgrade: FAIL not the administrator"]
    assert [x.rsplit(" ", 1)[1] for x in log("ps.log")] == ["-Check"]
    # as the lanes account: refused before anything runs
    _as_lanes(root, _me())
    r = fs["run"]("upgrade")
    assert r.returncode == 1 and r.stdout.splitlines() == ["upgrade: FAIL not the administrator"]
    assert log("ps.log") == [] and log("proc.log") == []


@needs_bash
def test_upgrade_fails_on_any_other_answer(fs):
    base, log = fs["base"], fs["log"]
    r = fs["run"]("upgrade", FAKE_CHECK=r"something else\n")
    assert r.returncode == 1 and r.stdout.splitlines() == [
        "upgrade: FAIL slot-upgrade.ps1 -Check answered rc 0: something else"]
    r = fs["run"]("upgrade", FAKE_START=r"upgrade: FAIL the task 'Foundry slot upgrade' did not start (x)\n",
                  FAKE_START_RC="1")
    assert r.returncode == 1 and r.stdout.splitlines() == [
        "upgrade: FAIL the task 'Foundry slot upgrade' did not start (x)"]
    r = fs["run"]("upgrade", FAKE_START="", FAKE_START_RC="124")
    assert r.returncode == 1 and r.stdout.splitlines() == [
        "upgrade: FAIL slot-upgrade.ps1 -Start answered rc 124: no output"]
    log("ps.log")
    # older scripts (no slot-upgrade.ps1 in bin): refused, naming the installer
    (base / "bin" / "slot-upgrade.ps1").unlink()
    r = fs["run"]("upgrade")
    assert r.returncode == 1 and r.stdout.splitlines() == [
        f"upgrade: FAIL no {_posix(base / 'bin')}/slot-upgrade.ps1 (the slot's scripts are older than "
        "this foundry-slot): run install\\slot.ps1 -Repair on this slot by hand"]
    assert log("ps.log") == []


@needs_bash
def test_status_prints_the_upgrade_line_right_after_the_scripts_line(fs):
    root, base, log = fs["root"], fs["base"], fs["log"]
    (base / "bin" / ".release").write_text("0.181.354\n", encoding="utf-8")
    r = fs["run"]("status")
    lines = r.stdout.splitlines()
    assert r.returncode == 0 and lines[lines.index("scripts: v0.181.354") + 1] == "upgrade: none", r.stdout
    assert log("ps.log") == []                     # no record: no PowerShell
    (root / "upgrade.json").write_text("{}", encoding="utf-8")
    r = fs["run"]("status")
    lines = r.stdout.splitlines()
    assert lines[lines.index("scripts: v0.181.354") + 1] == \
        "upgrade: ok 2026-12-18T10:00:00Z rc 0 to v0.181.355: OK  release"
    assert log("ps.log")[0].endswith(f"-Root {_posix(base)} -Status")
    # a CR in its answer fakes no line; a second line is never a line of status
    r = fs["run"]("status", FAKE_STATUS=r"upgrade: failed 2026-12-18T10:00:00Z rc 1: X\ridle\nidle\n")
    lines = r.stdout.replace("\r\n", "\n").split("\n")
    assert "\r" not in r.stdout.replace("\r\n", "\n")
    assert lines[lines.index("scripts: v0.181.354") + 1] == "upgrade: failed 2026-12-18T10:00:00Z rc 1: Xidle"
    assert lines.count("idle") == 1
    # NEL and the Unicode line and paragraph separators (UTF-8) as spaces too
    r = fs["run"]("status", FAKE_STATUS=r"upgrade: failed 2026-12-18T10:00:00Z rc 1: a\xe2\x80\xa8b\xe2\x80\xa9c\xc2\x85d\x0be\n")
    lines = r.stdout.replace("\r\n", "\n").split("\n")
    assert lines[lines.index("scripts: v0.181.354") + 1] == "upgrade: failed 2026-12-18T10:00:00Z rc 1: a b c d e"
    # no answer, or no slot-upgrade.ps1: unknown
    r = fs["run"]("status", FAKE_STATUS="")
    assert "upgrade: unknown (slot-upgrade.ps1 -Status gave no line)" in r.stdout.splitlines()
    (base / "bin" / "slot-upgrade.ps1").unlink()
    r = fs["run"]("status")
    assert "upgrade: unknown (no slot-upgrade.ps1: run install\\slot.ps1 -Repair)" in r.stdout.splitlines()


@needs_bash
@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_upgrade_and_status_end_to_end_with_the_real_script(w4, tmp_path, shell):
    """foundry-slot with the real PowerShell running slot-upgrade.ps1 from the slot's bin (its
    system calls replaced as above): upgrade starts the task and writes the record; status
    reads it right after the scripts line."""
    root, base = w4["root"], w4["base"]
    (base / "bin" / ".release").write_text("0.181.354\n", encoding="utf-8")
    (base / "bin" / "slot-upgrade.ps1").write_text(_spliced(), encoding="utf-8")
    log = tmp_path / "rec.txt"
    log.write_text("", encoding="utf-8")
    env = {"FOUNDRY_POWERSHELL": _posix(shell), "FOUNDRY_SLOT_PROC": _posix(_fake_proc(tmp_path)),
           "UP_LOG": str(log), "UP_ELEVATED": "1", "UP_TASK_STATE": ""}
    r = w4["run"]("upgrade", **env)
    assert r.returncode == 0 and r.stdout.splitlines() == ["upgrade: started"], r.stdout + r.stderr
    d = json.loads((root / "upgrade.json").read_text(encoding="utf-8"))
    assert d["state"] == "started" and d["from"] == "0.181.354"
    rec = log.read_text(encoding="utf-8").splitlines()
    assert f"principal PC1\\slotadmin|S4U|Highest" in rec and f"start \\{TASK}" in rec
    win_ps = os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "System32", "WindowsPowerShell", "v1.0",
                          "powershell.exe")
    assert [x for x in rec if x.startswith("action ")] == [
        f"action {win_ps}|-NoProfile -ExecutionPolicy Bypass -File \"{base}\\bin\\slot-upgrade.ps1\" "
        f"-Root \"{base}\"|{base}"]
    assert not (root / ".slot.lock.d").exists()
    r = w4["run"]("status", **env)
    lines = r.stdout.splitlines()
    assert lines[lines.index("scripts: v0.181.354") + 1] == f"upgrade: started {d['at']}", r.stdout + r.stderr
    # once it runs: running since its time, nothing new registered
    log.write_text("", encoding="utf-8")
    r = w4["run"]("upgrade", **{**env, "UP_TASK_STATE": "Running"})
    assert r.returncode == 0 and r.stdout.splitlines() == [f"upgrade: running since {d['at']}"]
    assert not [x for x in log.read_text(encoding="utf-8").splitlines() if x.startswith("register")]
    # unelevated: refused
    r = w4["run"]("upgrade", **{**env, "UP_ELEVATED": "0"})
    assert r.returncode == 1 and r.stdout.splitlines() == ["upgrade: FAIL not the administrator"]
