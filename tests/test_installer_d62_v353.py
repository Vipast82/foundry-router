"""v0.181.353 (D62 part 1): the installer's half of fresh profiles on a Windows slot.

Checked by text (the installer never runs here: no accounts, ACLs or tasks on this PC) and by
both PowerShell parsers: Rokit pinned outside any profile, safe.directory in the system
gitconfig, the per-account setup recorded where only administrators read it, account-setup.ps1
copied with the slot's scripts, and the owner's Rokit step gone. The pages' sign-in text names
the fresh profile."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PS1 = (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")
PINS = dict(l.split("=", 1) for l in (ROOT / "install" / "pins.env").read_text(encoding="utf-8")
            .splitlines() if l and not l.startswith("#") and "=" in l)
PS51 = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
SHELLS = [x for x in (shutil.which("pwsh"), PS51 if Path(PS51).exists() else None) if x]


def _fn(name):
    i = PS1.index(f"function {name}(")
    j = PS1.index("\nfunction ", i + 1)
    return PS1[i:j]


def test_rokit_is_pinned_and_checked_before_it_is_unpacked():
    f = _fn("Install-Rokit")
    assert re.fullmatch(r"[0-9a-f]{64}", PINS["ROKIT_WINDOWS_SHA256"])
    assert "Install-Rokit $Pins.ROKIT_VERSION $Pins.ROKIT_WINDOWS_SHA256" in PS1
    assert "https://github.com/rojo-rbx/rokit/releases/download/v$Version/$zip" in f
    # the hash is compared before anything is unpacked or copied, and a mismatch stops the run
    assert f.index("Get-FileHash -Algorithm SHA256") < f.index("Expand-Archive") < f.index("Copy-Item")
    assert 'if ($got -ne $Sha.ToLower()) { Die' in f
    # into C:\Foundry\tools (administrators write it), never a link
    assert '$tools = Join-Path $Root "tools"' in f and "ReparsePoint" in f
    assert "'^\\d+\\.\\d+\\.\\d+$'" in f


def test_the_rokit_home_is_a_lanes_folder_outside_the_profile():
    assert '$rokitHome = Join-Path $slotDir "rokit"' in PS1
    # link-checked before the owner walk (both places), counted as the lanes account's in the
    # owner check, given to it like lanes, work and state, and cleaned after a changed account
    assert PS1.count('(Join-Path $slotDir "rokit")) { Assert-NoReparse $d }') == 2
    assert '(Join-Path $slotDir "rokit")) { $alsoIn[$d] = @($lanesAcct.Sid) }' in PS1
    assert "foreach ($d in $lanes, $workDir, $stateDir, $rokitHome) {" in PS1
    assert "foreach ($x in @($lanes, $workDir, $stateDir, $rokitHome, $sec," in PS1


def test_safe_directory_stays_the_lanes_accounts_own():
    """Security review: never in the system gitconfig (the admin keeps git's ownership check on
    the lanes-writable repos); account-setup.ps1 writes it again in a fresh profile."""
    assert ('Invoke-AsAccount $lanesAcct @("config", "--global", "--replace-all", "safe.directory", '
            '"C:/Foundry/*", "^C:/Foundry/\\*$") $gitExe') in PS1
    assert "--system" not in PS1


def test_rokit_is_installed_once_and_skip_tools_says_what_is_missing():
    assert PS1.count("function Install-Rokit(") == 1
    i = PS1.index("Install-Rokit $Pins.ROKIT_VERSION $Pins.ROKIT_WINDOWS_SHA256")
    assert '} elseif (-not (Test-Path -LiteralPath (Join-Path $Root "tools\\rokit.exe"))) {' in PS1[i:i + 300]
    assert "-SkipTools: no $Root\\tools\\rokit.exe yet" in PS1[i:i + 500]


def test_the_lane_secrets_folder_is_never_empty():
    i = PS1.index('$laneDir = Join-Path $sec "lane"')
    blk = PS1[i:i + 500]
    assert blk.index("Assert-NoReparse $laneDir") < blk.index("Set-KeepFile $laneDir") < \
        blk.index('$store_file = Join-Path $laneDir "client-secrets.json"')


def test_the_per_account_setup_is_recorded_for_admins_only():
    assert '$setupDir = Join-Path $slotDir "account-setup"' in PS1
    i = PS1.index('$setupDir = Join-Path $slotDir "account-setup"')
    block = PS1[i:i + 900]
    assert "Lock-AdminFolder $setupDir" in block
    # the very settings the installer writes (no secret in them), through Write-Private (owner
    # administrators, nothing inherited, no other account)
    assert PS1.index("$cfgChanged = Write-AccountSettings $lanesAcct $want") < i
    assert 'Write-Private (Join-Path $setupDir "lanes.json") ($want | ConvertTo-Json -Depth 6)' in block
    for k in ("lanes_user", "lanes_sid", "studio_user", "studio_sid", "venv", "app"):
        assert f"{k} =" in block
    # the Studio account's settings, recorded before the place is added (account-setup takes
    # the new owner's place from the settings the reseed pulled)
    s = PS1.index('Write-Private (Join-Path $setupDir "studio.json") ($sw | ConvertTo-Json -Depth 6)')
    assert s < PS1.index("$sw.studio.place_id = $place.place")
    assert PS1.index("$sw = @{") < s
    # a slot without a Studio account: nothing to write again for it
    assert 'Remove-Item -LiteralPath (Join-Path $setupDir "studio.json")' in PS1
    assert "KILO_SERVER_PASSWORD" not in block


def test_account_setup_ps1_is_copied_with_the_scripts():
    assert '"foundry-slot", "slot-secrets", "studio-reset.ps1", "account-setup.ps1") {' in PS1


def test_the_owner_no_longer_installs_rokit():
    assert "install Rokit in the lanes account" not in PS1
    assert "install Roblox Studio and sign in once (in the Studio account)" in PS1


@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
def test_the_installer_parses(shell):
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command",
                        "$e=$null;$t=$null;[void][System.Management.Automation.Language.Parser]::"
                        f"ParseFile('{ROOT / 'install' / 'slot.ps1'}',[ref]$t,[ref]$e);$e.Count"],
                       capture_output=True, text=True, timeout=120)
    assert r.stdout.strip() == "0", r.stdout + r.stderr


def test_the_pages_say_the_studio_account_has_a_fresh_profile():
    ctl = (ROOT / "foundry_router" / "ui" / "static" / "control.html").read_text(encoding="utf-8")
    acc = (ROOT / "foundry_router" / "ui" / "static" / "account.html").read_text(encoding="utf-8")
    for page in (ctl, acc):
        i = page.index("fresh profile")
        assert "install Roblox Studio in it first" in page[i:i + 200]


def test_the_lanes_accounts_rokit_variables_are_set_by_that_account():
    """Review: the lanes client, its toolchain jobs and the gate's commands over ssh find rokit
    through that account's own ROKIT_ROOT and user Path; the installer sets them for a slot in
    service with the very command account-setup.ps1 uses in a fresh profile."""
    setup = (ROOT / "contrib" / "studio-slot" / "windows" / "account-setup.ps1").read_text(
        encoding="utf-8")
    k = setup.index("function Get-RokitEnvCommand(")
    assert _fn("Get-RokitEnvCommand").replace("\r\n", "\n").strip() == \
        setup[k:setup.index("\nfunction ", k + 1)].replace("\r\n", "\n").strip()
    i = PS1.index("$enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes((Get-RokitEnvCommand $Root)))")
    blk = PS1[i - 400:i + 600]
    assert '$winPs = Join-Path $env:SystemRoot "System32\\WindowsPowerShell\\v1.0\\powershell.exe"' in blk
    assert 'Invoke-AsAccount $lanesAcct @("-NoProfile", "-NonInteractive", "-EncodedCommand", $enc) $winPs' in blk
    assert "ROKIT_ROOT and Path were not set" in blk
    # after the safe.directory line, as the same account
    assert PS1.index('"safe.directory", "C:/Foundry/*"') < i
