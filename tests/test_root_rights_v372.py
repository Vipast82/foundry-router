"""v0.181.372: a workstation's Foundry folder on Windows can be changed only by the account that
installs it and administrators. No test here changes a real folder's rights, but one that runs
only on GitHub's own Windows machines."""

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

import foundry_platform as plat
from foundry_client import doctor
from foundry_client.setup_api import SetupService
from foundry_platform import winacl as WA
from tests.test_installer_d62b_v354 import HEAD, SHELLS, _run_ps, _stubs, needs_ps
from tests.test_provision import FakeRunner
from tests.test_release_fetch_ps1_v363 import _fn

ROOT = Path(__file__).resolve().parents[1]
PS1 = (ROOT / "install" / "workstation.ps1").read_text(encoding="utf-8")
ME = "S-1-5-21-1-2-3-1001"
OTHER = "S-1-5-21-1-2-3-1002"
OPEN = ("O:BAG:SYD:AI(A;OICIID;FA;;;BA)(A;OICIID;FA;;;SY)(A;OICIID;0x1200a9;;;BU)"
        "(A;OICIID;0x1301bf;;;AU)")


@pytest.mark.parametrize("sddl,want", [
    (OPEN, ["S-1-5-11"]),                                              # a folder made in C:\
    (f"O:{ME}G:SYD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{ME})", []),
    ("O:BAG:SYD:PAI(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)(A;OICIIO;GA;;;CO)", []),   # they read
    (f"O:BAG:SYD:(A;;FW;;;{OTHER})(A;;FA;;;WD)(D;;FA;;;BG)", [OTHER, "S-1-1-0"]),
    ("O:BAG:SYD:(A;;WD;;;BU)", ["S-1-5-32-545"]),                      # may change the rights
    ("O:BAG:SYD:NO_ACCESS_CONTROL", ["S-1-1-0"]),
    ("", [])])
def test_who_may_change_a_folder(sddl, want):
    assert WA.writers(sddl, ME) == want


def test_the_owner_of_a_folder():
    assert WA.owner_of(OPEN) == WA.ADMINS and WA.owner_of(f"O:{OTHER}G:SYD:") == OTHER


@pytest.mark.skipif(not plat.is_windows(), reason="Windows")
def test_the_rights_of_a_real_folder_are_read():
    assert WA.my_sid().startswith("S-1-")
    assert "D:" in WA._security(os.environ["SystemRoot"])
    assert WA.others_who_write(os.environ["SystemRoot"]) == [] == WA.others_who_write("C:/no/such")


# ------------------------------------------------------------------ Setup

def _setup(monkeypatch, machine, root="C:/Foundry"):
    steps = []
    job = SimpleNamespace(step=lambda i, label, state, detail="": steps.append((state, detail)))
    svc = SimpleNamespace()
    svc._no_strangers = lambda *a: SetupService._no_strangers(svc, *a)
    ok = SetupService._step_root(svc, job, machine, {}, {"root": root, "app": root + "/app"})
    return ok, steps, [c for c in machine.calls if c[0] == "icacls"]


def test_setup_closes_the_folder_before_the_code_goes_in(monkeypatch):
    m = FakeRunner("windows")
    m.strangers["C:/Foundry"] = ("", ["every signed-in account"])
    m.on_run.append(("icacls", lambda argv: m.strangers.clear()))
    ok, steps, calls = _setup(monkeypatch, m)
    assert ok and steps[-1][0] == "ok" and len(calls) == 1
    assert calls[0][1:4] == ["C:\\Foundry", "/inheritance:r", "/grant:r"]
    assert f"*{WA.ADMINS}:(OI)(CI)F" in calls[0] and not [a for a in calls[0] if "S-1-5-11" in a]
    # the steps' order: the folder first
    import inspect
    src = inspect.getsource(SetupService._setup)
    assert src.index("_step_root") < src.index("_step_app")


def test_setup_stops_on_a_folder_another_account_made(monkeypatch):
    m = FakeRunner("windows")
    m.files["C:/Foundry/app/x"] = b""
    m.strangers["C:/Foundry"] = (OTHER, ["every signed-in account"])
    ok, steps, calls = _setup(monkeypatch, m)
    assert not ok and not calls and "another account" in steps[-1][1]


def test_a_new_folder_that_stays_open_stops_setup_and_one_in_use_goes_on(monkeypatch):
    for there in (False, True):
        m = FakeRunner("windows")
        if there:
            m.files["C:/Foundry/app/x"] = b""
        m.strangers["C:/Foundry"] = ("", ["every signed-in account"])
        ok, steps, calls = _setup(monkeypatch, m)
        assert ok is there and calls and steps[-1][0] == "failed"


def test_setup_leaves_a_closed_folder_a_slots_and_linux_alone(monkeypatch):
    slot = FakeRunner("windows")
    slot.files["C:/Foundry/studio-slot/slot.json"] = b""
    for m in (FakeRunner("windows"), FakeRunner("linux"), slot):
        assert _setup(monkeypatch, m) == (True, [], [])


def test_a_planted_slot_folder_does_not_skip_the_checks(monkeypatch):
    """Every account may make C:\\Foundry\\studio-slot while the folder is open."""
    m = FakeRunner("windows")
    m.files["C:/Foundry/studio-slot/x"] = b""
    m.strangers["C:/Foundry"] = (OTHER, ["every signed-in account"])
    ok, steps, calls = _setup(monkeypatch, m)
    assert not ok and not calls and "another account" in steps[-1][1]
    m.strangers["C:/Foundry"] = ("", ["every signed-in account"])
    ok, steps, calls = _setup(monkeypatch, m)
    assert not ok and not calls and "studio-slot folder" in steps[-1][1]


def test_setup_stops_on_what_others_left_in_a_folder_and_on_a_link(monkeypatch):
    for open_to in ([], ["every signed-in account"]):               # closed before, closed now
        m = FakeRunner("windows")
        m.files["C:/Foundry/venv/x.pth"] = b""
        m.strangers["C:/Foundry"] = ("", open_to)
        m.on_run.append(("icacls", lambda argv: m.strangers.clear()))
        m.strangers_below["C:/Foundry"] = [f"C:/Foundry/venv/x.pth ({OTHER})"]
        ok, steps, _ = _setup(monkeypatch, m)
        assert not ok and steps[-1][0] == "failed" and "x.pth" in steps[-1][1]
    m = FakeRunner("windows")
    m.files["C:/Foundry/app/x"] = b""
    m.root_links.add("C:/Foundry")
    ok, steps, calls = _setup(monkeypatch, m)
    assert not ok and not calls and "link" in steps[-1][1]


def test_what_cannot_be_read_counts_as_open(tmp_path, monkeypatch):
    monkeypatch.setattr(WA._plat, "is_windows", lambda *a: True)
    monkeypatch.setattr(WA, "_security", lambda p: "")
    monkeypatch.setattr(WA, "my_sid", lambda: ME)
    assert WA.others_who_write(str(tmp_path)) == [WA.UNREAD] and WA.foreign_owner(str(tmp_path)) == WA.UNREAD
    gone = str(tmp_path / "gone")
    assert WA.others_who_write(gone) == [] and WA.foreign_owner(gone) == ""


def test_what_others_made_in_the_code_folders_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(WA._plat, "is_windows", lambda *a: True)
    for d in ("venv/Lib", "game", "app"):
        (tmp_path / d).mkdir(parents=True)
    for f in ("venv/Lib/x.pth", "venv/ok.py", "game/x.pth"):
        (tmp_path / f).write_text("x")
    owner = lambda p: OTHER if p.endswith("x.pth") else ""             # noqa: E731
    got = WA.strangers(str(tmp_path), owner=owner)
    assert len(got) == 1 and "Lib" in got[0] and OTHER in got[0]       # the game is not looked through
    assert len(WA.strangers(str(tmp_path), limit=2, owner=lambda p: OTHER)) == 2


def test_the_doctor_names_who_else_may_change_the_code(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor._plat, "is_windows", lambda *a: True)
    cfg = {"workspace": {"deploy": str(tmp_path)}, "client": {"state_dir": ""}}
    row, = doctor.folder_checks(cfg, others=lambda p: ["every signed-in account"] if p == str(tmp_path) else [])
    assert row["status"] == "warn" and str(tmp_path) in row["detail"] and "every signed-in" in row["detail"]
    row, = doctor.folder_checks(cfg, others=lambda p: [])
    assert row["status"] == "ok"
    monkeypatch.setattr(doctor._plat, "is_windows", lambda *a: False)
    assert doctor.folder_checks(cfg, others=lambda p: ["x"]) == []


# ------------------------------------------------------------------ the installer script

FNS = (PS1[PS1.index("$RootTrusted = @("):PS1.index("function Get-RootWriters")]
       + "".join(_fn(PS1, f) for f in ("Get-RootWriters", "Get-RootOwner", "Get-RootStrangers", "Stop-OnStrangers", "Protect-Root")))
FAKES = r"""
$script:open = @($env:T_OPEN -split ',' | Where-Object { $_ })
function icacls { Rec "icacls $($args -join ' ')"; $global:LASTEXITCODE = [int]$env:T_RC
    if ($env:T_RC -eq '0') { if ($args -contains '/remove') { $script:open = @() } else { $script:open = @($env:T_LEFT -split ',' | Where-Object { $_ }) } } }
function Get-RootWriters([string]$Path) { return $script:open }
function Get-RootOwner([string]$Path) { if ($env:T_OWNER -and $Path -like $env:T_OWNER) { return 'S-1-5-21-1-2-3-1002' } return $RootTrusted[0] }
"""


def _protect(shell, tmp_path, root, **env):
    env = {"T_OPEN": "S-1-5-11", "T_LEFT": "", "T_RC": "0", "T_OWNER": "", "T_ROOT": str(root), **env}
    r = _run_ps(shell, tmp_path, HEAD + FNS + FAKES + "Protect-Root $env:T_ROOT\n[Console]::Out.WriteLine('went on')\n", env)
    return r, _stubs(r.stdout)


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_installer_closes_a_new_folder(shell, tmp_path):
    r, calls = _protect(shell, tmp_path, tmp_path / "Foundry")
    assert "went on" in r.stdout and "OK:" in r.stdout and (tmp_path / "Foundry").is_dir(), r.stdout + r.stderr
    assert len(calls) == 1 and "/inheritance:r /grant:r" in calls[0] and "S-1-5-32-544" in calls[0]
    assert "S-1-5-11" not in calls[0] and "S-1-5-32-545" not in calls[0]


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_an_entry_of_its_own_goes_by_name(shell, tmp_path):
    r, calls = _protect(shell, tmp_path, tmp_path / "Foundry", T_LEFT=OTHER)
    assert "went on" in r.stdout and len(calls) == 2 and f"/remove *{OTHER}" in calls[1]


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_installer_refuses_what_another_account_made(shell, tmp_path):
    root = tmp_path / "Foundry"
    (root / "venv" / "Lib").mkdir(parents=True)
    (root / "venv" / "Lib" / "x.pth").write_text("import x")
    (root / "game").mkdir()
    r, calls = _protect(shell, tmp_path, root, T_OWNER="*Foundry")               # the folder itself
    assert "DIE:" in r.stdout and "went on" not in r.stdout and not calls
    r, calls = _protect(shell, tmp_path, root, T_OWNER="*x.pth")                 # code in it
    assert "DIE:" in r.stdout and "x.pth" in r.stdout and "went on" not in r.stdout
    r, calls = _protect(shell, tmp_path, root, T_OWNER="*game")                  # the game is not code
    assert "went on" in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_folder_that_cannot_be_closed(shell, tmp_path):
    r, _ = _protect(shell, tmp_path, tmp_path / "New", T_RC="5")
    assert "DIE:" in r.stdout and "administrator" in r.stdout
    (tmp_path / "Used").mkdir()
    r, _ = _protect(shell, tmp_path, tmp_path / "Used", T_RC="5")
    assert "WARN:" in r.stdout and "went on" in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_closed_folder_and_a_slots_are_left_alone(shell, tmp_path):
    (tmp_path / "Used").mkdir()
    r, calls = _protect(shell, tmp_path, tmp_path / "Used", T_OPEN="")
    assert "went on" in r.stdout and not calls
    (tmp_path / "Slot" / "studio-slot").mkdir(parents=True)
    r, calls = _protect(shell, tmp_path, tmp_path / "Slot", T_OPEN="")
    assert "went on" in r.stdout and not calls


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_planted_slot_folder_and_old_leftovers_stop_the_installer(shell, tmp_path):
    root = tmp_path / "Foundry"
    (root / "studio-slot").mkdir(parents=True)
    r, calls = _protect(shell, tmp_path, root)                                   # an open folder
    assert "DIE:" in r.stdout and "studio-slot" in r.stdout and "went on" not in r.stdout and not calls
    r, calls = _protect(shell, tmp_path, root, T_OWNER="*Foundry", T_OPEN="")    # another's folder
    assert "DIE:" in r.stdout and "went on" not in r.stdout
    used = tmp_path / "Used"
    (used / "venv").mkdir(parents=True)
    (used / "venv" / "x.pth").write_text("import x")
    r, calls = _protect(shell, tmp_path, used, T_OWNER="*x.pth", T_OPEN="")      # closed before
    assert "DIE:" in r.stdout and "x.pth" in r.stdout and not calls
    r, calls = _protect(shell, tmp_path, used)                                   # closed now
    assert "went on" in r.stdout and "New code" in r.stdout


def test_the_script_closes_the_folder_before_it_runs_anything_in_it():
    body = PS1[PS1.index("function Invoke-Helper") if "function Invoke-Helper" in PS1 else 0:]
    first = PS1.index("{ Protect-Root $Root }")
    assert first < PS1.index("$chk = & $py -m foundry_client workstation fetch --check")
    assert PS1.count("{ Protect-Root $Root }") == 2 and "New-Item -ItemType Directory -Force -Path $Root" not in body


@needs_ps
@pytest.mark.skipif(os.environ.get("GITHUB_ACTIONS") != "true" or not plat.is_windows(),
                    reason="changes a real folder's rights: only on GitHub's own machines")
@pytest.mark.parametrize("shell", SHELLS)
def test_a_real_folder_under_the_drive(shell, tmp_path):
    root = Path("C:/") / f"foundry-test-{uuid.uuid4().hex[:8]}"
    try:
        r = _run_ps(shell, tmp_path, HEAD + FNS + "Protect-Root $env:T_ROOT\n", {"T_ROOT": str(root)})
        assert "OK:" in r.stdout, r.stdout + r.stderr
        (root / "app").mkdir()
        assert WA.others_who_write(str(root)) == [] == WA.others_who_write(str(root / "app"))
        r = _run_ps(shell, tmp_path, HEAD + FNS + "Protect-Root $env:T_ROOT\n", {"T_ROOT": str(root)})
        assert r.returncode == 0 and "OK:" not in r.stdout                       # closed: nothing to do
        shutil.rmtree(root)
        root.mkdir()                                                             # open, as Setup finds it
        assert WA.others_who_write(str(root))
        assert subprocess.run(WA.close_command(str(root)), capture_output=True).returncode == 0
        assert WA.others_who_write(str(root)) == []
    finally:
        shutil.rmtree(root, ignore_errors=True)
