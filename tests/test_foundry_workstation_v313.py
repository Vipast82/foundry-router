"""v0.181.313: `foundry-workstation install | update | repair | status | uninstall`, one command
per OS around the existing installers (Roblox game factory plan 9.2 item 1)."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PS1 = ROOT / "install" / "foundry-workstation.ps1"
SH = ROOT / "install" / "foundry-workstation.sh"


def test_each_verb_runs_the_installer_the_right_way():
    ps = PS1.read_text(encoding="utf-8")
    for line in ("'^(install)$' { & $installer @rest; exit $LASTEXITCODE }",
                 "'^(update)$' { & $installer -Repair -SkipTools @rest; exit $LASTEXITCODE }",
                 "'^(repair)$' { & $installer -Repair @rest; exit $LASTEXITCODE }",
                 "'^(uninstall|--uninstall|-uninstall)$' { & $installer -Uninstall @rest; exit $LASTEXITCODE }",
                 "& $py -m foundry_client status", "& $py -m foundry_client doctor --platform"):
        assert line in ps, line
    sh = SH.read_text(encoding="utf-8")
    for line in ('install) exec bash "$INSTALLER" "$@" ;;',
                 'update) exec bash "$INSTALLER" --repair --skip-tools "$@" ;;',
                 'repair) exec bash "$INSTALLER" --repair "$@" ;;',
                 'uninstall|--uninstall) exec bash "$INSTALLER" --uninstall "$@" ;;',
                 'run "$FPY" -m foundry_client status', 'run "$FPY" -m foundry_client doctor --platform'):
        assert line in sh, line
    # the installers take every option the wrappers pass
    wps = (ROOT / "install" / "workstation.ps1").read_text(encoding="utf-8")
    for p in ("[switch]$Repair", "[switch]$SkipTools", "[switch]$Uninstall"):
        assert p in wps, p
    wsh = (ROOT / "install" / "workstation.sh").read_text(encoding="utf-8")
    for p in ("--repair)", "--skip-tools)", "--uninstall)"):
        assert p in wsh, p


def test_the_installers_put_the_command_on_the_path_and_take_it_away():
    wps = (ROOT / "install" / "workstation.ps1").read_text(encoding="utf-8")
    # (goto) first: an uninstall that deletes the .cmd still ends clean
    assert '"@(goto) 2>nul & powershell -NoProfile -ExecutionPolicy Bypass -File `"$fw`" %*"' in wps
    # the user PATH is read unexpanded and written back as REG_EXPAND_SZ
    assert "DoNotExpandEnvironmentNames" in wps and "-Type ExpandString" in wps
    assert "Set-UserPathRaw ((@($userPath, $bin)" in wps
    assert 'Ok "removed foundry-workstation (and $bin from your PATH)"' in wps
    # the client's own port as client.toml says (a fresh install may move it, v0.181.314)
    assert '"http://127.0.0.1:$(Get-ClientPort)/api/status"' in wps
    assert "ssh -L $CPORT:127.0.0.1:$CPORT" in (ROOT / "install" / "workstation.sh").read_text(encoding="utf-8")
    assert "[Environment]::SetEnvironmentVariable(\"Path\"" not in wps
    assert wps.rstrip().endswith("exit 0                  # a soft warning above (doctor) is not the installer failing")
    wsh = (ROOT / "install" / "workstation.sh").read_text(encoding="utf-8")
    assert "mv -f /usr/local/bin/foundry-workstation.new /usr/local/bin/foundry-workstation" in wsh
    # root runs root-owned copies, never the foundry user's checkout: since v0.181.366 copied from
    # root's own clone of the signed commit (ROOT_SRC), not from $ROOT/app, which that user can write
    assert 'install -m 644 -o root -g root "$ROOT_SRC/install/workstation.sh" "$FW_LIB/workstation.sh"' in wsh
    assert '"$ROOT/app/install/' not in wsh
    assert 'FOUNDRY_WS_ROOT=%s exec bash %s' in wsh
    assert 'grep -qs "written by install/workstation.sh" /usr/local/bin/foundry-workstation' in wsh
    fsh = SH.read_text(encoding="utf-8")
    assert 'set -- --root "$FOUNDRY_WS_ROOT" "$@"' in fsh


@pytest.mark.skipif(not shutil.which("bash"), reason="no bash here")
def test_the_linux_command_answers_help_and_refuses_an_unknown_verb():
    r = subprocess.run(["bash", str(SH), "help"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and "foundry-workstation status" in r.stdout
    r = subprocess.run(["bash", str(SH), "frobnicate"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 2 and "unknown command" in r.stderr
    r = subprocess.run(["bash", "-n", str(SH)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(not shutil.which("powershell") and not shutil.which("pwsh"),
                    reason="no PowerShell here")
def test_the_windows_command_refuses_an_unknown_verb_and_passes_options_whole(tmp_path):
    exe = shutil.which("powershell") or shutil.which("pwsh")
    r = subprocess.run([exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PS1),
                        "frobnicate"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "unknown command" in r.stdout
    # a stand-in installer beside a copy of the wrapper: one option must arrive whole
    shutil.copy(PS1, tmp_path / "foundry-workstation.ps1")
    (tmp_path / "workstation.ps1").write_text(
        "param([string]$Root = 'C:\\Foundry', [switch]$Repair, [switch]$SkipTools, [switch]$Yes)\n"
        "Write-Output \"root=$Root repair=$Repair skip=$SkipTools yes=$Yes\"\nexit 0\n",
        encoding="utf-8")
    def run(*a):
        return subprocess.run([exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                               str(tmp_path / "foundry-workstation.ps1"), *a],
                              capture_output=True, text=True, timeout=60)
    r = run("repair", "-Yes")
    assert r.returncode == 0 and "root=C:\\Foundry repair=True skip=False yes=True" in r.stdout, r.stdout
    r = run("update", "-Root", "C:\\A B", "-Yes")
    assert "root=C:\\A B repair=True skip=True yes=True" in r.stdout, r.stdout


def test_add_a_workstation_names_the_command():
    html = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "<code>foundry-workstation update | repair | status | uninstall</code>" in html
