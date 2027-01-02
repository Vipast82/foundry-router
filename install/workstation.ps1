<#
.SYNOPSIS
  Foundry: turn a Windows PC into a Foundry workstation (a junction: the main workstation's
  role), the Windows twin of install/workstation.sh (docs/INSTALL_WORKSTATION.md).

.DESCRIPTION
  The GUI way is the Foundry Client installer (FoundryClientSetup.exe): it ends in the Setup
  wizard, which does all of this with checkboxes. This script is the same for a terminal.

  Run it as yourself (NOT "Run as administrator"): the machine-wide steps ask Windows for
  administrator rights once (winget, the elevated provisioner helper); everything per-user
  (Kilo, OpenCode, the secret store, start at sign-in) stays with your account.

    1. bootstrap: Git and Python 3.12 (winget, at install\pins.env's versions) when missing
    2. enrollment: the one-time code from Access -> Machines -> Add a workstation (OS: Windows),
       traded for this junction's keys (into the client's secret store, Windows Credential
       Manager; never printed) and the game's clone settings. Run again WITHOUT a code it
       repairs / upgrades with the enrolment it has; a code for another project ADDS that project
    3. Foundry at the router's version in <Root>\app, a venv in <Root>\venv, the game in
       <Root>\game\<project>, client.toml, project.toml and kilo.jsonc (opencode.jsonc for an
       OpenCode project); -Import brings over an export from the old workstation
    4. the tools: `foundry-client provision` from the release's install\components.toml
       (Node 22, PowerShell 7, Kilo and / or OpenCode as the project uses them, the Studio MCP
       server and plugin, luau-lsp, rokit and the game's rokit.toml tools, the Rojo plugin,
       Blender 4.5 LTS); every download checked against its pinned SHA-256 / npm integrity.
       rokit is downloaded at its pinned SHA-256 (no rokit on PATH is needed any more).
       Roblox Studio is only checked: install it yourself from https://create.roblox.com/
    5. the Foundry Client at sign-in (-AtBoot: at startup, whether or not anyone is signed in;
       Windows asks for the account's password itself), the Kilo role rules
       (`apply-kilo-config`), then `doctor`

  Before the tools, the PC is checked against the router's recommended specs (cores, RAM, free
  disk, GPU, Windows version, the router's round trip). Below the minimum it asks "install
  anyway?" on a new install (-InstallAnyway answers yes); a repair or update only warns.

  -Components picks the tools: default | all | a,b,c | default,-blender,+rojo
  (`foundry-client provision --plan` lists them). -Uninstall removes Foundry from this PC; it
  needs -State keep|delete AND -Game keep|delete (nothing is assumed).

  A new junction starts on STANDBY when another one already runs the project: it starts no sprint
  until you press Make active on Access -> Machines. Re-running is safe: what exists is kept
  (client.toml edits, the Kilo / OpenCode passwords, project.toml, kilo.jsonc). A re-enrolment
  restarts a running client so it keeps no revoked key.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File workstation.ps1 -Router http://192.168.0.10:11435
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File workstation.ps1 -Router https://192.168.0.10:11436 -Fingerprint AB:CD:... -AtBoot
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File workstation.ps1 -Components "default,-blender"
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File workstation.ps1 -Uninstall -State keep -Game keep
#>
[CmdletBinding()]
param(
    [string]$Router = "",
    [string]$CodeFile = "",
    [string]$Fingerprint = "",         # an https router's certificate SHA-256 (self-signed); empty = it must
                                       # be one this PC trusts; "none" = forget the stored one and
                                       # move this PC to -Router (your router's DNS name)
    [string]$Root = "C:\Foundry",
    [string]$Repo = "https://github.com/Vipast82/foundry-router.git",
    [ValidateSet("auto", "keyring", "file")][string]$SecretStore = "keyring",
    [string]$Import = "",              # an export from the old workstation (workstation export)
    [string]$Project = "",             # with -Repair: which of this machine's projects
    [string]$Components = "default",   # the tools (install\components.toml)
    [switch]$Repair,                   # no code: repair / upgrade with this machine's enrolment
    [switch]$Reenrol,                  # ask for a code even on an enrolled machine
    [switch]$AtBoot,                   # start the client at boot (Task Scheduler), not at sign-in
    [switch]$SkipTools,
    [switch]$FullCopy,                 # clone the game's whole history, also when another PC has it
    [switch]$InstallAnyway,            # go on below the router's recommended minimum specs
    [switch]$NoStart,
    [switch]$Uninstall,                # remove Foundry from this PC (needs -State and -Game)
    [ValidateSet("", "keep", "delete")][string]$State = "",
    [ValidateSet("", "keep", "delete")][string]$Game = "",
    [switch]$Yes,                      # -Uninstall without the typed confirmation
    [switch]$Matched                   # set when the router's own copy of this script runs
)
$ErrorActionPreference = "Stop"
$Utf8 = New-Object System.Text.UTF8Encoding($false)

function Say([string]$t) { Write-Host "`n== $t" -ForegroundColor White }
function Ok([string]$t) { Write-Host "   OK  $t" -ForegroundColor Green }
function Warn([string]$t) { Write-Host "   !   $t" -ForegroundColor Yellow }
function Die([string]$t) { Write-Host "`nX $t" -ForegroundColor Red; exit 1 }
# the address with its scheme, "" = the person must say which (as the shell installers' with_scheme):
# ports 443 and 11436, and a DNS name alone, are https, so a code never goes to a public name in clear;
# an IP address, a single name, a home-only name (router.lan) with a port and the router's plain port
# 11435 stay http; a home-only name alone, or a public name with another port, is asked about
function Add-Scheme([string]$Address) {
    if ($Address -match '^https?://') { return $Address }
    $h = ($Address -split '/')[0].ToLowerInvariant()
    if ($h -match ':(443|11436)$') { return "https://$Address" }
    $n = ($h -split ':')[0]
    if ($h -notmatch '^\[|:11435$' -and $n -match '\.' -and $n -match '[^0-9.]') {
        $local = $n.TrimEnd('.') -match '\.(lan|local|home|internal|localdomain|localhost|home\.arpa)$'
        if ($local -eq ($h -eq $n)) { return "" }
        if (-not $local) { return "https://$Address" }
    }
    return "http://$Address"
}
# a value from elsewhere, shown: printable ASCII only, cut at 80 (as slot.ps1)
function Format-Shown([string]$t) { $s = $t -replace '[^\x20-\x7e]', '?'; if ($s.Length -gt 80) { $s = $s.Substring(0, 80) + "..." }; return $s }
function Test-Exit([string]$What, [switch]$Soft) {
    if ($LASTEXITCODE -ne 0) {
        if ($Soft) { Warn "$What (exit $LASTEXITCODE)" } else { Die "$What failed (exit $LASTEXITCODE)" }
    }
}
function Read-Pins([string]$Path, [hashtable]$Into) {
    if (-not (Test-Path $Path)) { return }
    foreach ($ln in [IO.File]::ReadAllLines($Path)) {
        if ($ln -match "^([A-Z0-9_]+)=(.*)$") { $Into[$Matches[1]] = $Matches[2].Trim() }
    }
}
function Get-ExactTag([string]$Dir) {
    $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try { $t = & git -C $Dir describe --tags --exact-match 2>$null } finally { $ErrorActionPreference = $old }
    $global:LASTEXITCODE = 0
    return [string]$t
}
function Get-ClientPort {
    # [client] api_port of this user's client.toml (v0.181.314: a fresh install may move it off
    # 47811 when something else holds it), else 47811
    $p = if ($env:FOUNDRY_CLIENT_CONFIG) { $env:FOUNDRY_CLIENT_CONFIG } else { Join-Path $env:APPDATA "FoundryClient\client.toml" }
    $section = ""
    if (Test-Path $p) {
        foreach ($line in Get-Content -Encoding UTF8 $p) {
            if ($line -match '^\s*\[([^\]]+)\]') { $section = $Matches[1].Trim() }
            elseif ($section -eq "client" -and $line -match '^\s*api_port\s*=\s*(\d+)') { return [int]$Matches[1] }
        }
    }
    return 47811
}
function Test-Client {
    # a Foundry Client answering on its port (401/403 included: it is there)
    try { $null = Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "http://127.0.0.1:$(Get-ClientPort)/api/status" -ErrorAction Stop; return $true }
    catch { return [bool]$_.Exception.Response }
}
function Get-UserPathRaw {
    # the user PATH as stored (%USERPROFILE%-style entries not expanded)
    $k = Get-Item -Path "HKCU:\Environment"
    return [string]$k.GetValue("Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
}
function Set-UserPathRaw([string]$Value) {
    # written back as REG_EXPAND_SZ, then the change announced (a new terminal sees it)
    Set-ItemProperty -Path "HKCU:\Environment" -Name Path -Value $Value -Type ExpandString
    [Environment]::SetEnvironmentVariable("FOUNDRY_PATH_REFRESH", $null, "User")
}
function Update-SessionPath {
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                [Environment]::GetEnvironmentVariable("Path", "User")
}
# B11 (v0.181.300; the same rule as setup-host.sh and workstation.sh): the router's copy of
# this script, and the pins.env that comes with it, are checked against the release's published
# SHA256SUMS ("<sha256>  <repo path>") before anything runs or reads them: a mismatch stops,
# nothing changed. FOUNDRY_SETUP_SHA256=<hex> pins the script by hand. From v0.181.300 on every
# release publishes SHA256SUMS, so none read (network, rate limit, a release still being built)
# stops too, unless FOUNDRY_ALLOW_UNVERIFIED=1; an older release has none: warn and run.
$SumsFrom = [version]"0.181.300"
# D66: the release key, and the first release that must be signed (v0.181.365). It is never taken from the environment.
$ReleaseSigners = @("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIERk8LVDH+fvBkYNt88uG1WJ9ZsQt5TZmqnfEM69L84V foundry-release")
$SigsFrom = "0.181.365"
function Test-SumsSignature([string]$Release, [byte[]]$Sums, [switch]$Unattended, [switch]$Read) {
    # D66 (v0.181.358, the same text in workstation.ps1 and slot.ps1). No key pinned: nothing
    # fetched, nothing printed. Once a release key is pinned, a release from $SigsFrom on must sign
    # its SHA256SUMS (SHA256SUMS.sig, checked with ssh-keygen -Y verify on the exact bytes read),
    # and the signed text must name the release (@release  <n.n.n>, @file  SHA256SUMS). A bad
    # signature or a missing line always stops. A release before $SigsFrom, no .sig, one that
    # cannot be read, or no ssh-keygen that can verify stops too, unless FOUNDRY_ALLOW_UNVERIFIED=1
    # by hand. Never under -Unattended: there a .sig not there yet or unreadable is exit 12 (the
    # upgrade waits), the rest exit 1. -Read: SHA256SUMS was read (else only the release's age is
    # checked here, and the older rules decide). $true: verified.
    $keys = @($ReleaseSigners | Where-Object { ([string]$_).Trim() })
    if ($keys.Count -eq 0) { return $false }      # a key pinned with no $SigsFrom checks every release
    if ($Release -cnotmatch '^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}\z') {
        Die "the release '$($Release -replace '[^\x20-\x7e]', '?')' is not a release number (n.n.n): stopped, nothing changed"
    }
    $byHand = (-not $Unattended -and $env:FOUNDRY_ALLOW_UNVERIFIED -eq "1")
    $loud = "!!! FOUNDRY_ALLOW_UNVERIFIED=1 uses it anyway on GitHub's TLS alone"
    if ($SigsFrom -and ([version]$Release) -lt ([version]$SigsFrom)) {
        # pinned, and a release before the first signed one: not signed (a downgrade)
        if ($byHand) {
            Warn "!!! v$Release's SHA256SUMS is NOT VERIFIED: releases before v$SigsFrom are not signed, and"
            Warn $loud
            return $false
        }
        if ($Unattended) {
            Die "v$Release is older than v${SigsFrom}, the first release signed by the release key: stopped, nothing changed (an unattended run never runs an unchecked installer: run install\slot.ps1 -Repair by hand)"
        }
        Die ("v$Release is older than v${SigsFrom}, the first release signed by the release key: stopped, " +
             "nothing changed. Run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
    }
    if (-not $Read) { return $false }
    $writeNew = {
        # a new file only (CreateNew: never one that is already there)
        param([string]$Path, [byte[]]$Bytes)
        $f = [IO.File]::Open($Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try { $f.Write($Bytes, 0, $Bytes.Length) } finally { $f.Dispose() }
    }
    $tmp = Join-Path ([IO.Path]::GetTempPath()) ("foundry-sig-" + [guid]::NewGuid().ToString("N"))
    try {
        # a private folder, made with its rights: SYSTEM, Administrators and this account, nothing
        # inherited
        if (Test-Path -LiteralPath $tmp) { Die "the temporary folder $tmp is already there: stopped, nothing changed" }
        $acl = New-Object System.Security.AccessControl.DirectorySecurity
        $acl.SetAccessRuleProtection($true, $false)
        foreach ($sid in @((New-Object System.Security.Principal.SecurityIdentifier "S-1-5-18"),
                           (New-Object System.Security.Principal.SecurityIdentifier "S-1-5-32-544"),
                           [System.Security.Principal.WindowsIdentity]::GetCurrent().User)) {
            $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($sid, "FullControl",
                "ContainerInherit,ObjectInherit", "None", "Allow")))
        }
        if ([IO.Directory].GetMethod("CreateDirectory", [Type[]]@([string], [System.Security.AccessControl.DirectorySecurity]))) {
            [void][IO.Directory]::CreateDirectory($tmp, $acl)
        } else {
            [void][System.IO.FileSystemAclExtensions]::Create((New-Object System.IO.DirectoryInfo $tmp), $acl)
        }
        $sig = Join-Path $tmp "SHA256SUMS.sig"
        $why = ""
        if ($null -eq $Sums) { $why = "unread" }
        else {
            try {
                $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 20 `
                    "https://github.com/Vipast82/foundry-router/releases/download/v$Release/SHA256SUMS.sig"
                $b = $r.Content
                if ($b -isnot [byte[]]) {
                    if ($r.RawContentStream) { $b = $r.RawContentStream.ToArray() } else { $b = $null }
                }
                if ($null -eq $b) { $why = "unread" } else { & $writeNew $sig ([byte[]]$b) }
            } catch {
                $code = 0
                try { $code = [int]$_.Exception.Response.StatusCode } catch { $code = 0 }
                if ($code -eq 404) { $why = "missing" } else { $why = "unread" }
            }
        }
        if ($why) {
            if ($why -eq "missing") { $what = "is not signed (no SHA256SUMS.sig)" }
            else { $what = "has a signature (SHA256SUMS.sig) that could not be read" }
            if ($byHand) {
                Warn "!!! v$Release's SHA256SUMS is NOT VERIFIED: it $what, and"
                Warn $loud
                return $false
            }
            if ($Unattended) {
                # not there yet or unreadable: the .sig may still be uploading, so the upgrade waits
                Write-Host ("`nX v$Release's SHA256SUMS.sig could not be read yet (a release's files appear a few minutes " +
                            "after its tag): the slot's upgrade tries again later, or run install\slot.ps1 -Repair by hand") -ForegroundColor Red
                exit 12
            }
            Die ("v$Release's SHA256SUMS ${what}: stopped, nothing changed. Try again in a few minutes " +
                 "(a release's files appear a few minutes after its tag), or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
        }
        $kg = Find-SshKeygen
        if (-not $kg) {
            $tool = ("no ssh-keygen with -Y verify was found (it needs OpenSSH 8.1 or newer: Windows 11 or a " +
                     "recent Windows 10 has it in System32\OpenSSH; or Git for Windows)")
            if ($byHand) {
                Warn "!!! v$Release's SHA256SUMS is NOT VERIFIED: $tool, and"
                Warn $loud
                return $false
            }
            if ($Unattended) {
                Die "cannot check v$Release's SHA256SUMS signature: ${tool}. Stopped, nothing changed: install one, then run install\slot.ps1 -Repair by hand"
            }
            Die "cannot check v$Release's SHA256SUMS signature: ${tool}. Stopped, nothing changed: install one, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1"
        }
        $lines = @()
        foreach ($k in $keys) {
            if (([string]$k).Trim() -match '^(ssh-ed25519) ([A-Za-z0-9+/]+={0,2})(\s.*)?$') {
                $lines += 'foundry-release namespaces="foundry-release" ' + $Matches[1] + ' ' + $Matches[2]
            } else { Die "a pinned release key is not an ssh-ed25519 public key: stopped, nothing changed" }
        }
        $allowed = Join-Path $tmp "allowed_signers"
        & $writeNew $allowed ([Text.Encoding]::ASCII.GetBytes(($lines -join "`n") + "`n"))
        $res = Invoke-Fed $kg ('-Y verify -f "' + $allowed + '" -I foundry-release -n foundry-release -s "' + $sig + '"') $Sums
        if ([int]$res[0] -ne 0) {
            Die "v$Release's SHA256SUMS does not verify against its signature by the release key (SHA256SUMS.sig): stopped, nothing changed"
        }
        # the signed text must name this release and this file (a signed SHA256SUMS of another
        # release, or another signed file, never passes)
        $signed = @(([Text.Encoding]::ASCII.GetString($Sums) -split "`n") | ForEach-Object { $_.TrimEnd("`r") })
        $rel = @($signed | Where-Object { $_.StartsWith("@release") })
        $fil = @($signed | Where-Object { $_.StartsWith("@file") })
        if ($rel.Count -ne 1 -or $rel[0] -cne "@release  $Release" -or $fil.Count -ne 1 -or $fil[0] -cne "@file  SHA256SUMS") {
            Die "v$Release's SHA256SUMS is signed, but its signed lines do not name it (@release  $Release and @file  SHA256SUMS): stopped, nothing changed"
        }
        Ok "v$Release's SHA256SUMS is signed by the release key"
        return $true
    } finally {
        Remove-Item -Recurse -Force -LiteralPath $tmp -ErrorAction SilentlyContinue
    }
}
function Invoke-Fed([string]$Exe, [string]$ArgLine, [byte[]]$In, [hashtable]$Vars, [string]$Dir, [int]$TimeoutMs = 60000) {
    # a program with the exact bytes $In on its standard input, $Vars in its environment alone,
    # started in $Dir: @(exit code, its output and errors, its output, its errors)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Exe
    $psi.Arguments = $ArgLine
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = $psi.StandardErrorEncoding = New-Object System.Text.UTF8Encoding($false)
    if ($Dir) { $psi.WorkingDirectory = $Dir }
    if ($Vars) { foreach ($k in $Vars.Keys) { $psi.EnvironmentVariables[[string]$k] = [string]$Vars[$k] } }
    # in a UTF-8 console (chcp 65001) PowerShell 5.1 would write a byte-order mark before $In
    $was = $null
    try {
        if ([Console]::InputEncoding.GetPreamble().Length) {
            $was = [Console]::InputEncoding
            [Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
        }
    } catch { }
    try { $p = [Diagnostics.Process]::Start($psi) }
    finally { if ($was) { try { [Console]::InputEncoding = $was } catch { } } }
    $o = $p.StandardOutput.ReadToEndAsync()
    $e = $p.StandardError.ReadToEndAsync()
    try { if ($In) { $p.StandardInput.BaseStream.Write($In, 0, $In.Length) }; $p.StandardInput.Close() } catch { }
    if (-not $p.WaitForExit($TimeoutMs)) { try { $p.Kill() } catch { }; return @(-1, "timed out", "", "timed out") }
    $p.WaitForExit()
    return @($p.ExitCode, ([string]$o.Result + [string]$e.Result), [string]$o.Result, [string]$e.Result)
}
function Find-SshKeygen {
    # ssh-keygen: never from PATH (this may run elevated). Windows' own OpenSSH client, then Git
    # for Windows', then OpenSSH in Program Files: the first that knows -Y verify (OpenSSH 8.1
    # on; Windows 10's inbox 7.7 does not); "" when none does
    $cands = @(([Environment]::SystemDirectory + "\OpenSSH\ssh-keygen.exe"))
    if ($env:ProgramFiles) {
        $cands += @(($env:ProgramFiles + "\Git\usr\bin\ssh-keygen.exe"), ($env:ProgramFiles + "\OpenSSH\ssh-keygen.exe"))
    }
    foreach ($cand in $cands) {
        if (-not (Test-Path -LiteralPath $cand -PathType Leaf)) { continue }
        try {
            $probe = Invoke-Fed $cand "-Y verify" $null
            if ([string]$probe[1] -match "verify" -and [string]$probe[1] -notmatch "unknown option|illegal option") { return $cand }
        } catch { }
    }
    return ""
}
function Read-ReleaseSources([string]$Release, [string]$List, [bool]$Trusted, [string]$Left = "", [switch]$Unattended) {
    # v0.181.363 (phase 8 R5b, the same text in workstation.ps1 and slot.ps1): Foundry at
    # v$Release from the router's release sources ($List: release_sources of its answer, JSON),
    # read and checked by install\release-fetch.py ($ReleaseFetch) into this run's private
    # folder ($work). Returns that repository's file:// address for git, or "" when there is
    # nothing to do (GitHub's default repository only and no release key pinned: $Repo is used as
    # before). $Trusted: the answer was read over https with the router's certificate pinned,
    # confirmed in this run, or trusted. Anything else stops the run here: exit 1, or 12 under -Unattended
    # when trying again later may help (the slot's upgrade waits, as for an unread SHA256SUMS).
    # $Left: what this run changed before, said on a stop. The list may hold a read token: it
    # goes to the program's standard input only, never into an argument, a file or a message
    if ($Release -cnotmatch '^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}\z') {
        Die "the router's release is not a release number (n.n.n): '$(Format-Shown $Release)'. Stopped, nothing fetched"
    }
    $launcher = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $launcher) { Die "py (Python 3.12) was not found: stopped, nothing fetched" }
    $file = Join-Path $work "release-fetch.py"
    $dest = Join-Path $work "release.git"
    [IO.File]::WriteAllText($file, $ReleaseFetch + "`n", (New-Object System.Text.UTF8Encoding($false)))
    # this call's environment only: the release keys of this script (never the caller's), the
    # ssh-keygen found by its full path, and its temporary files inside $work too
    $keys = @($ReleaseSigners | Where-Object { ([string]$_).Trim() })
    $vars = @{ RELEASE_SIGNERS = ($keys -join "`n"); SIGS_FROM = $SigsFrom; SSH_KEYGEN = ""
               TMPDIR = $work; TEMP = $work; TMP = $work }
    if ($keys.Count -gt 0) {
        $vars.SSH_KEYGEN = Find-SshKeygen
        # none found: a name that is not there, so the check stops and PATH is never searched
        if (-not $vars.SSH_KEYGEN) { $vars.SSH_KEYGEN = Join-Path $work "no-ssh-keygen.exe" }
    }
    if ($Unattended) { $vars.FOUNDRY_ALLOW_UNVERIFIED = "" }      # never unverified there
    if (-not $List) { $List = "{}" }
    $read = $(if ($Trusted) { "yes" } else { "no" })
    $r = Invoke-Fed $launcher.Path ('-3.12 "' + $file + '" ' + $Release + ' "' + $dest + '" ' + $read) `
        ([Text.Encoding]::UTF8.GetBytes($List)) $vars $work -1
    $rc = [int]$r[0]
    # its lines as this script's own ("!", a check mark), printable ASCII only
    foreach ($ln in ([string]$r[2] -split "`r?`n")) {
        if (-not $ln.Trim()) { continue }
        $mark = $ln.TrimStart()[0]
        $t = $ln.TrimStart().Substring(1).Trim() -replace '[^\x20-\x7e]', '?'
        if ($mark -eq '!') { Warn $t } elseif ([int]$mark -eq 0x2713) { Ok $t }
        else { Warn ($ln.Trim() -replace '[^\x20-\x7e]', '?') }
    }
    if ($rc -eq 10) { return "" }
    if ($rc -eq 0 -and (Test-Path -LiteralPath (Join-Path $dest "HEAD"))) {
        # git decodes %XX in an address; with file:///C:/ it finds no folder with a ' in its name
        return "file://" + $dest.Replace("\", "/").Replace("%", "%25")
    }
    $errs = @(([string]$r[3] -split "`r?`n") | Where-Object { $_.Trim() })
    $why = $(if ($errs.Count) { $errs[-1].Trim() } else { "" })
    if ($why -and [int]$why[0] -eq 0x2717) { $why = $why.Substring(1).Trim() }
    else { $why = "Foundry v$Release could not be read from the router's release sources (exit $rc) $why".Trim() + ": stopped, nothing changed" }
    $why = $why -replace '[^\x20-\x7e]', '?'
    if ($Left) { Warn $Left }
    if ($rc -eq 12 -and $Unattended) {
        Write-Host "`nX $why" -ForegroundColor Red
        exit 12
    }
    Die $why
}
$script:SumsText = $null
function Get-ReleaseSums([string]$Release) {
    if ($null -eq $script:SumsText) {
        $raw = $null
        $read = $false
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 20 `
                "https://github.com/Vipast82/foundry-router/releases/download/v$Release/SHA256SUMS"
            $s = $r.Content
            # v0.181.358 (D66): the exact bytes are kept for the signature check (Windows
            # PowerShell 5.1 gives the answer as text; its RawContentStream holds the bytes)
            if ($s -is [byte[]]) { $raw = [byte[]]$s; $s = [Text.Encoding]::ASCII.GetString($s) }
            elseif ($r.RawContentStream) { $raw = $r.RawContentStream.ToArray() }
            $script:SumsText = [string]$s
            $read = $true
        } catch { $script:SumsText = "" }
        # v0.181.358 (D66): once a release key is pinned, the SHA256SUMS read must carry its good
        # signature (and a release before the first signed one stops, read or not). Outside the
        # try: a stop is a stop. The text parsed is then the verified bytes'
        if (Test-SumsSignature $Release $raw -Read:$read) {
            $script:SumsText = [Text.Encoding]::ASCII.GetString($raw)
        }
    }
    return $script:SumsText
}
function Test-ReleaseAtLeast([string]$Release, [version]$Min) {
    # v0.181.358: a value that is not a release number (n.n.n) stops; it is never read as older
    if ($Release -cnotmatch '^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}\z') {
        Die "the router's release is not a release number (n.n.n): '$(Format-Shown $Release)'. Stopped, nothing changed"
    }
    return ([version]$Release) -ge $Min
}
function Test-PublishedHash([string]$File, [string]$Release, [string]$Path = "install/workstation.ps1",
                            [string]$Pinned = "") {
    $want = $Pinned
    $name = [regex]::Escape(($Path -split "/")[-1])
    if (-not $want) {
        foreach ($ln in ((Get-ReleaseSums $Release) -split "`n")) {
            if ($ln -match "^([0-9a-fA-F]{64})\s+\*?(\S*/)?$name\s*$") { $want = $Matches[1]; break }
        }
    }
    if (-not $want) {
        if (Test-ReleaseAtLeast $Release $SumsFrom) {
            if ($env:FOUNDRY_ALLOW_UNVERIFIED -eq "1") {
                Warn "!!! v$Release's $Path is NOT VERIFIED: its SHA256SUMS could not be read, and"
                Warn "!!! FOUNDRY_ALLOW_UNVERIFIED=1 uses it anyway on GitHub's TLS alone"
                return
            }
            Die ("cannot read v$Release's SHA256SUMS to check its ${Path}: stopped, nothing changed. " +
                 "Try again in a few minutes (a release's files appear a few minutes after its tag), " +
                 "pin the installer's hash with FOUNDRY_SETUP_SHA256=<hex>, or run unverified with " +
                 "FOUNDRY_ALLOW_UNVERIFIED=1")
        }
        Warn "v$Release publishes no SHA-256 for $Path (releases before v$SumsFrom): using it on GitHub's TLS alone"
        return
    }
    $got = (Get-FileHash -Algorithm SHA256 $File).Hash
    if ($got.ToLower() -ne $want.ToLower()) {
        Remove-Item -Force $File -ErrorAction SilentlyContinue
        Die "v$Release's $Path has SHA-256 $got, not the published ${want}: stopped, nothing changed"
    }
    Ok "v$Release's $Path matches its published SHA-256"
}
function Test-PublishedPins([string]$File, [string]$Release) {
    # an older installer reads pins.env, and its values become winget arguments: checked first
    if (-not (Test-Path $File)) { return }
    if (-not (Get-ReleaseSums $Release) -and (Test-ReleaseAtLeast $Release $SumsFrom)) {
        # no SHA256SUMS and the installer let through by hand (FOUNDRY_SETUP_SHA256 or
        # FOUNDRY_ALLOW_UNVERIFIED): this release reads its pins from its own checkout
        Remove-Item -Force $File
        Warn "v$Release's pins.env could not be checked: left out"
        return
    }
    Test-PublishedHash $File $Release "install/pins.env"
}

# v0.181.372: a folder made directly under C:\ lets every account of this PC change it
# (Authenticated Users: Modify), and the client, the coordinator and the machine-wide tool
# installs run the code in it. Only this account, administrators and SYSTEM may change it now
$RootTrusted = @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value, "S-1-5-32-544", "S-1-5-18",
                 "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464", "S-1-3-0", "S-1-3-4")
function Get-RootWriters([string]$Path) {
    # the SIDs besides $RootTrusted that may add, change or delete something in $Path
    $write = 0x2 -bor 0x4 -bor 0x40 -bor 0x10000 -bor 0x40000 -bor 0x80000 -bor 0x10000000 -bor 0x40000000
    return @((Get-Acl -LiteralPath $Path).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) |
             Where-Object { $_.AccessControlType -eq "Allow" -and ([int]$_.FileSystemRights -band $write) -and
                            $RootTrusted -notcontains $_.IdentityReference.Value } |
             ForEach-Object { $_.IdentityReference.Value } | Select-Object -Unique)
}
function Get-RootOwner([string]$Path) {
    try { return (Get-Acl -LiteralPath $Path).GetOwner([Security.Principal.SecurityIdentifier]).Value } catch { return "" }
}
function Get-RootStrangers([string]$Path) {
    # what other accounts made in the folders whose code or settings run as this account; the game
    # is not walked. At most 10
    $found = New-Object System.Collections.Generic.List[string]
    foreach ($d in "app", "venv", "bin", "state", "config", "profiles") {
        $p = Join-Path $Path $d
        if (-not (Test-Path -LiteralPath $p)) { continue }
        $todo = New-Object System.Collections.Generic.Stack[string]
        $todo.Push($p)
        while ($todo.Count -gt 0) {
            $e = $todo.Pop()
            $o = Get-RootOwner $e
            if ($RootTrusted -notcontains $o) {
                $found.Add("$e (" + $(if ($o) { "made by $o" } else { "its owner cannot be read" }) + ")")
                if ($found.Count -ge 10) { return $found.ToArray() }
            }
            $a = [IO.File]::GetAttributes($e)
            if (($a -band [IO.FileAttributes]::Directory) -and -not ($a -band [IO.FileAttributes]::ReparsePoint)) {
                foreach ($c in [IO.Directory]::GetFileSystemEntries($e)) { $todo.Push($c) }
            }
        }
    }
    return $found.ToArray()
}
function Stop-OnStrangers([string]$Path, [string[]]$Also = @()) {
    # every run: what others put there while the folder was open is still theirs after it is closed
    $foreign = @(Get-RootStrangers $Path) + $Also
    if ($foreign.Count -gt 0) {
        Die "$Path was open to other accounts of this PC and holds items they made: $($foreign -join '; '). Check and remove them, then run this again"
    }
}
function Protect-Root([string]$Path) {
    $there = Test-Path -LiteralPath $Path
    if ($there) {
        if ([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) {
            Die "$Path is a link (junction or symbolic link): remove it or give another folder with -Root, then run this again"
        }
        $o = Get-RootOwner $Path
        if ($RootTrusted -notcontains $o) {
            Die "$Path was made by another account ($(if ($o) { $o } else { 'its owner cannot be read' })): check it, remove it or give another folder with -Root, then run this again"
        }
    } else {
        New-Item -ItemType Directory -Force -Path $Path | Out-Null
    }
    $open = @(Get-RootWriters $Path)
    if (Test-Path -LiteralPath (Join-Path $Path "studio-slot")) {
        # a Studio slot's C:\Foundry has its own rules (install\slot.ps1), and by them nobody else
        # changes the folder itself. A studio-slot folder in an open one is no slot
        if ($open.Count -gt 0) {
            Die "$Path has a studio-slot folder, but other accounts of this PC may change it ($($open -join ', ')). With a Studio slot here: run install\slot.ps1 -Repair as administrator. Without one: remove $Path\studio-slot. Then run this again"
        }
        return
    }
    if ($open.Count -eq 0) { Stop-OnStrangers $Path; return }
    & icacls $Path /inheritance:r /grant:r "*$($RootTrusted[0]):(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /L /Q | Out-Null
    $code = $LASTEXITCODE; $global:LASTEXITCODE = 0
    # an entry somebody set on the folder itself is not inherited: it goes by name
    if ($code -eq 0) {
        foreach ($s in @(Get-RootWriters $Path)) { & icacls $Path /remove "*$s" /L /Q | Out-Null; $global:LASTEXITCODE = 0 }
    }
    $left = @(Get-RootWriters $Path)
    if ($code -ne 0 -or $left.Count -gt 0) {
        $say = "$Path can still be changed by other accounts of this PC ($(($open + $left | Select-Object -Unique) -join ', ')): run this script once in a PowerShell opened as administrator"
        if ($there) { Warn $say; return }
        Die $say
    }
    # closed: nobody else adds anything from here on. What they added before is found now
    $also = @()
    if (-not $there -and @(Get-ChildItem -Force -LiteralPath $Path).Count -gt 0) { $also += "$Path (something was put in it while it was made)" }
    Stop-OnStrangers $Path $also
    Ok "$Path can be changed only by this account and administrators"
    if ($there) {
        # a file of yours that somebody else changed keeps you as its owner: nothing shows it
        Warn "until now other accounts of this PC could change the files in it. If anybody else uses this PC: delete $Path\app and $Path\venv and run this again with a New code (Access -> Machines); your settings and games stay"
    }
}

# -Uninstall deletes under -Root: never a drive root, a system or a home folder, and only a
# folder that holds Foundry (config\ or app\.git)
function Test-SafeRoot([string]$R) {
    if (-not $R -or -not $R.Trim()) { Die "-Root is empty: refusing to uninstall (nothing removed)" }
    $full = [IO.Path]::GetFullPath($R).TrimEnd('\', '/')
    $top = [IO.Path]::GetPathRoot($full).TrimEnd('\', '/')
    if ($full -eq $top -or $full.Length -le 3) { Die "refusing to uninstall from $full (a drive root): nothing removed" }
    $homes = if ($env:USERPROFILE) { Split-Path $env:USERPROFILE } else { "" }
    foreach ($bad in @($env:USERPROFILE, $homes, $env:SystemRoot, $env:ProgramFiles, ${env:ProgramFiles(x86)},
                       $env:ProgramData, $env:APPDATA, $env:LOCALAPPDATA, $env:PUBLIC)) {
        if ($bad -and $full -ieq ([IO.Path]::GetFullPath($bad).TrimEnd('\', '/'))) {
            Die "refusing to uninstall from $full (a system or home folder): nothing removed"
        }
    }
    if (-not (Test-Path (Join-Path $full "config")) -and -not (Test-Path (Join-Path $full "app\.git"))) {
        Die "$full does not look like a Foundry root (no config\ or app\.git in it): nothing removed"
    }
    return $full
}

# The pins this script itself uses (the bootstrap): install\pins.env is the one list
# (tests/test_junction_install.py keeps these equal to it); a pins.env beside this script, then
# the release's own, is read over them. Every other tool's pin is in install\components.toml.
$Pins = @{
    GIT_WINDOWS_VERSION = "2.56.1.2"
    PYTHON_WINDOWS_VERSION = "3.12.10"
}
Read-Pins (Join-Path $PSScriptRoot "pins.env") $Pins

# the enrolment call in Python, as workstation.sh makes it: an https router is pinned to
# -Fingerprint (PowerShell 5.1 cannot pin a self-signed certificate); without one its certificate
# must pass the normal check, or is asked about. Values never printed.
$Helper = @'
import hashlib, http.client, json, os, socket, ssl, sys, urllib.parse
def http_said(status):
    # nothing here follows a redirect
    return (f"HTTP {status}, a redirect and not the router's own answer. Does your reverse proxy ask for "
            "its own sign-in? It must leave out the paths that machines use (docs/INSTALL_ROUTER.md, "
            "section 6)" if 300 <= status < 400 else f"HTTP {status}")
def conn(router, fp, ask=True):
    # (connection, the certificate to pin or "", trusted by the normal check)
    u = urllib.parse.urlsplit(router)
    if u.scheme != "https":
        return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30), "", False
    bad = ""
    if not fp:
        # no fingerprint: this machine's normal check (chain, name, dates). Passed: go on, nothing
        # is asked and nothing pinned. Only a certificate that fails it is shown and asked about
        c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30,
                                        context=ssl.create_default_context())
        try:
            c.connect()
            return c, "", True
        except ssl.SSLCertVerificationError as e:
            c.close()
            bad = e.verify_message or str(e)
            if os.environ.get("NO_PIN") == "1":     # -Fingerprint none: this check alone decides
                sys.exit("X the router's certificate is not trusted here (" + bad + "): stopped, nothing sent. "
                         "With -Fingerprint none only a trusted certificate counts: is the address your "
                         "DNS name, and its certificate in date")
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30, context=ctx)
    c.connect()
    got = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest().upper()
    got = ":".join(got[i:i + 2] for i in range(0, len(got), 2))
    if fp and fp.replace(":", "").upper() != got.replace(":", ""):
        sys.exit(f"X the router's certificate is {got}, not the one expected: stopped")
    if not fp and not ask:
        sys.exit(f"the router's certificate is not trusted here ({bad})")
    if not fp:
        # v0.181.365: on the console (stderr), never on stdout, which Invoke-Helper captures: the
        # question and the fingerprint are seen before an answer is read (slot.ps1 does the same)
        sys.stderr.write(f"   router certificate SHA-256: {got}\n"
                         f"   This PC does not trust it by itself ({bad}).\n"
                         "   If you gave your DNS name, stop: a trusted certificate asks nothing,\n"
                         "   so something is wrong there.\n"
                         "   Same as Access -> Secrets -> Transport shows? [y/N] ")
        sys.stderr.flush()
        if sys.stdin.readline().strip().lower() != "y":
            sys.exit("X stopped: certificate not confirmed")
    return c, got, False
def _owner_fields():
    # D28 (v0.181.323): whose Foundry client this PC already runs, so the router refuses
    # another user's code before it is spent (the same file foundry_client writes)
    p = os.environ.get("FOUNDRY_CLIENT_CONFIG") or os.path.join(
        os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming"),
        "FoundryClient", "client.toml")
    try:
        with open(os.path.join(os.path.dirname(p), "machine-owner"), encoding="utf-8") as f:
            had = f.read().strip()[:40]
    except OSError:
        had = ""
    try:                 # enrolled = a [workspace] project in client.toml (written at enrolment;
        with open(p, encoding="utf-8") as f:    # the client's first run writes none)
            enrolled = any(l.split("=")[0].strip() == "project"
                           and l.split("=", 1)[1].strip().strip('"\'') for l in f if "=" in l)
    except OSError:
        enrolled = False
    return {"machine_owner": had, "has_client": enrolled}
cmd = sys.argv[1]
router, fp, out = os.environ.get("ROUTER", ""), os.environ.get("FINGERPRINT", ""), os.environ.get("OUT", "")
if cmd == "health":
    try:
        c, _, _ = conn(router, fp, ask=False)
        c.request("GET", "/health"); d = json.loads(c.getresponse().read() or b"{}")
        print(d.get("version") or "")
    except (OSError, ValueError, SystemExit):
        print("")
elif cmd == "release":
    # v0.181.365 (R2b): the router's release before a code is used, whatever certificate it shows
    # (as the shell installers read it; the certificate is confirmed at the enrolment). It only says
    # which release's signature is checked first; nothing is sent
    try:
        u = urllib.parse.urlsplit(router)
        if u.scheme == "https":
            ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
            c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30, context=ctx)
        else:
            c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30)
        c.request("GET", "/health"); d = json.loads(c.getresponse().read(1 << 20) or b"{}")
        print(d.get("version") or "")
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        print("")
elif cmd == "enroll":
    try:
        c, pinned, trusted = conn(router, fp)
        c.request("POST", "/v1/foundry/enroll",
                  json.dumps({"code": os.environ["CODE"], "hostname": socket.gethostname(),
                              **_owner_fields()}),
                  {"Content-Type": "application/json", "User-Agent": "foundry-workstation-installer-win/1"})
        r = c.getresponse(); raw = r.read()
    except OSError as e:
        sys.exit(f"X cannot reach the router at {router} ({e})")
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        d = {}
    if r.status != 200:
        e = d.get("error") or {}
        sys.exit("X the router refused the code: "
                 + ((e.get("message") if isinstance(e, dict) else str(e)) or http_said(r.status)))
    if d.get("kind") != "workstation":
        sys.exit("X that code is not for a workstation (Add a workstation)")
    # v0.181.363 (R5b, as slot.ps1): the certificate pinned or confirmed in this run, "" over http.
    # v0.181.379: tls_trusted, the normal check passed. Both always over what the router sent
    d["router"], d["tls_pinned"], d["tls_trusted"] = router, pinned, trusted
    if not d.get("router_http") and router.startswith("http://"):
        d["router_http"] = router
    with open(out, "w", encoding="utf-8") as f:
        json.dump(d, f)
    kept = d.get("keys_kept") or []
    print(f"   OK  {'project added' if kept else 'enrolled'}: {d['machine']} for {d['project']}; "
          f"router v{d['router_version']}")
elif cmd == "pinned":
    # v0.181.363 (R5b): tls_pinned of an answer read by `workstation fetch`, which an older
    # client does not write. fetch reads https only with the certificate pinned, or (no
    # fingerprint) trusted; over http neither, whatever the answer says
    d = json.load(open(out, encoding="utf-8"))
    h = fp.replace(":", "").strip().upper()
    ok = router.startswith("https://") and len(h) == 64 and set(h) <= set("0123456789ABCDEF")
    d["tls_pinned"] = ":".join(h[i:i + 2] for i in range(0, 64, 2)) if ok else ""
    d["tls_trusted"] = router.startswith("https://") and not h
    with open(out, "w", encoding="utf-8") as f:
        json.dump(d, f)
elif cmd == "get":
    d = json.load(open(out, encoding="utf-8"))
    for k in sys.argv[2].split("."):
        d = d.get(k) if isinstance(d, dict) else None
    print(json.dumps(d) if isinstance(d, (list, dict)) else ("" if d is None else d))
'@

# v0.181.363 (phase 8 R5b): install\release-fetch.py, the same text in every installer (a test
# keeps them equal): Foundry at the router's release from its release sources, checked
$ReleaseFetch = @'
# ---- release fetch (phase 8 R5b): the same text in every installer (install/release-fetch.py)
"""Foundry at one release from the router's release sources, read and checked, in a bare
repository the installer then clones from. Standard library and git only.

    python release-fetch.py <release> <new folder> <trusted: yes|no>   (the list on stdin)

The list is the `release_sources` of an enrolment or repair answer, or GET
/v1/foundry/release-source. Trusted = read over https with the router's certificate pinned, or
trusted here; else only GitHub's default repository in it counts. Exit codes:
  0   the folder holds refs/tags/v<release> and refs/heads/main
  10  nothing to do: GitHub's default repository only and no release key (nothing was requested)
  12  stopped: no source, or no signature, could be read now. Try again later
  1   stopped: another certificate, different commits, a signature that does not fit
Environment: RELEASE_SIGNERS and SIGS_FROM (the installer's own constants), SSH_KEYGEN (its path
on Windows), FOUNDRY_ALLOW_UNVERIFIED=1 (GitHub only; never opens the LAN copy).
The read-only account's token goes to git through the environment and to the LAN server in a
header: never into an argument, a file or a message."""
import base64, hashlib, http.client, json, os, re, shutil, ssl, subprocess, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request

REPO, CAP = "Vipast82/foundry-router", 1 << 20
GITHUB = "https://github.com"
REPO_RE = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}"
HOST_RE = r"https://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?)(:\d{1,5})?"


class Away(Exception):
    """No usable answer from this source: the next one is tried."""


def stop(text, code=1):
    sys.stderr.write("\n\u2717 " + text + ": stopped, nothing changed\n")
    sys.exit(code)


def line(text, n=300):
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", str(text or "")).strip()[:n]


def note(text):
    print("   ! " + text, flush=True)


def ver(v):
    return tuple(int(x) for x in v.split("."))


class Source:
    def __init__(self, repo, host="", cert="", user="", token=""):
        self.repo, self.host, self.cert, self.user, self.token = repo, host, cert, user, token
        self.id = "local" if host else "github"
        self.name = f"the LAN copy ({host})" if host else "GitHub"
        self.web = f"{host or GITHUB}/{repo}"
        self.auth = "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode() \
            if user and token else ""

    def clean(self, text):
        t = str(text or "")
        if self.auth:
            t = t.replace(self.auth[6:], "[secret]").replace(self.token, "[secret]")
        return line(t)

    def connect(self):
        """A connection to the LAN server: its certificate is the pinned one, or the run stops."""
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        u = urllib.parse.urlsplit(self.host)
        c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=20, context=ctx)
        try:
            c.connect()
        except (OSError, http.client.HTTPException) as e:
            raise Away(line(e) or type(e).__name__)
        der = c.sock.getpeercert(binary_form=True) or b""
        got = hashlib.sha256(der).hexdigest()
        if got != self.cert:
            c.close()
            stop(f"{self.name} showed a certificate (SHA-256 {got}) that is not the pinned one "
                 f"({self.cert})")
        return c, der

    def read(self, url):
        """The body of one of this source's own files (404 = Away)."""
        end = time.monotonic() + 60
        try:
            if not self.host:
                with urllib.request.urlopen(url, timeout=20) as r:
                    return drain(r, end)
            for _ in range(5):
                c, _der = self.connect()
                try:
                    c.request("GET", url[len(self.host):], headers={
                        "User-Agent": "foundry-installer",
                        **({"Authorization": self.auth} if self.auth else {})})
                    r = c.getresponse()
                    loc = r.getheader("Location")
                    if r.status == 200:
                        return drain(r, end)
                    if r.status in (401, 403):
                        raise Away("it asks for a sign-in")
                    if r.status not in (301, 302, 303, 307, 308) or not loc:
                        raise Away(f"HTTP {r.status}")
                    url = urllib.parse.urljoin(url, loc)
                    if url.split("?")[0].rstrip("/").endswith("/user/login"):
                        raise Away("it asks for a sign-in")     # its page is no SHA256SUMS
                finally:
                    c.close()
                if not url.startswith(self.host + "/"):
                    raise Away("a redirect to another server")
            raise Away("too many redirects")
        except urllib.error.HTTPError as e:
            raise Away(f"HTTP {e.code}")
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise Away(self.clean(e) or type(e).__name__)


def drain(r, end):
    buf = b""
    while True:
        if time.monotonic() > end:
            raise Away("no answer within the time allowed")
        part = r.read1(65536)
        if not part:
            if getattr(r, "length", None):
                raise Away("the answer was cut off")
            return buf
        buf += part
        if len(buf) > CAP:
            raise Away("the answer is too large")


def sources(doc, trusted):
    """The list's usable entries, in its order (GitHub's default repository when none is)."""
    rows = doc.get("sources") if isinstance(doc, dict) else None
    out = []
    for e in rows if isinstance(rows, list) else []:
        e = e if isinstance(e, dict) else {}
        repo, cert, url = (str(e.get(k) or "") for k in ("repo", "cert_sha256", "git_url"))
        if not re.fullmatch(REPO_RE, repo) or ".." in repo or repo.endswith((".git", "/.")):
            continue
        if e.get("id") == "github" and (repo == REPO or trusted):
            src = Source(repo)
        elif e.get("id") == "local":
            host = url[:-len(repo) - 5] if url.endswith(f"/{repo}.git") else ""
            if not re.fullmatch(HOST_RE, host) or not re.fullmatch(r"[0-9a-fA-F]{64}", cert):
                note("the LAN copy in the router's list has no usable address or certificate")
                continue
            if not trusted:
                note("the router names a LAN copy, but its answer did not come over https with its "
                     "certificate pinned or trusted: only GitHub is used (give the router's https "
                     "address)")
                continue
            user, token = str(e.get("read_user") or ""), str(e.get("read_token") or "")
            if not (re.fullmatch(r"[A-Za-z0-9._-]{1,40}", user)
                    and re.fullmatch(r"[A-Za-z0-9]{20,128}", token)):
                user = token = ""
            src = Source(repo, host, cert.lower(), user, token)
        else:
            continue
        if all(src.id != s.id for s in out):
            out.append(src)
    return out or [Source(REPO)]


def git(dest, *args, env=None, timeout=900):
    """(exit code, output) of one git command in the folder."""
    full = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("GIT_SSL_", "GIT_TRACE", "GIT_CURL_", "GIT_CONFIG", "GIT_DIR", "GIT_WORK_TREE",
         "GIT_INDEX_FILE", "GIT_OBJECT", "GIT_ALTERNATE"))}
    full.update({"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "GCM_INTERACTIVE": "never",
                 "LC_ALL": "C", "GIT_HTTP_LOW_SPEED_LIMIT": "1000",
                 "GIT_HTTP_LOW_SPEED_TIME": "60", **(env or {})})
    # its output goes to a file: after a timeout a child of git may hold a pipe open for good
    with tempfile.TemporaryFile() as out:
        try:
            # --git-dir: -C would be refused where safe.bareRepository is explicit
            p = subprocess.run(["git", "--git-dir", dest, *args], env=full, timeout=timeout,
                               stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        except subprocess.TimeoutExpired:
            return 124, "git did not finish in time"
        except OSError as e:
            stop(f"git cannot be started ({line(e)})")
        out.seek(0)
        return p.returncode, out.read(CAP).decode("utf-8", "replace")


def lan_env(src, tmp):
    """git's settings for the LAN copy: the pinned certificate is its only authority. Bound to
    the repository's own address, so this machine's git settings cannot weaken them."""
    c, der = src.connect()
    c.close()
    ca, none = os.path.join(tmp, "ca.pem"), os.path.join(tmp, "none")
    os.makedirs(none, exist_ok=True)
    with open(ca, "w", encoding="ascii", newline="\n") as f:
        f.write(ssl.DER_cert_to_PEM_cert(der))
    at = f"http.{src.web}.git."
    kv = [("credential.helper", ""), (at + "sslCAInfo", ca.replace("\\", "/")),
          (at + "sslCAPath", none.replace("\\", "/")), (at + "sslVerify", "true"),
          (at + "followRedirects", "false"), (at + "proxy", ""), (at + "extraHeader", "")]
    if src.auth:
        kv.append((at + "extraHeader", "Authorization: " + src.auth))
    if os.name == "nt":
        kv.append((at + "sslBackend", "openssl"))           # schannel ignores sslCAInfo
    env = {"GIT_CONFIG_COUNT": str(len(kv))}
    for i, (k, v) in enumerate(kv):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def fetch(src, dest, tag, tmp):
    """The commit and the tag object of `tag` at this source, read into its own refs."""
    env = None
    if src.host:
        m = re.search(r"version (\d+)\.(\d+)", git(dest, "version")[1])
        if not m or (int(m[1]), int(m[2])) < (2, 31):
            raise Away("this machine's git is older than 2.31, which the LAN copy needs")
        env = lan_env(src, tmp)
    ns = f"refs/foundry/src/{src.id}"
    code, out = git(dest, "fetch", "--quiet", "--no-tags", src.web + ".git",
                    f"+refs/tags/{tag}:{ns}/tag", f"+refs/heads/main:{ns}/main", env=env)
    if code:
        if src.host:
            # only what can mean another certificate (not "has expired": that is the pinned one)
            if re.search(r"self[- ]signed certificate|unable to get (?:local )?issuer|"
                         r"unable to verify the first certificate", out, re.I):
                stop(f"git was shown another certificate by {src.name} than the pinned one")
            src.connect()[0].close()                        # changed meanwhile: this stops
        raise Away(f"it has no tag {tag}" if "find remote ref refs/tags/" in out
                   else src.clean(out) or f"git fetch exit {code}")
    got = []
    for ref in (f"{ns}/tag^{{commit}}", f"{ns}/tag"):
        code, oid = git(dest, "rev-parse", "--verify", "--quiet", ref)
        if code or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid.strip()):
            stop(f"the tag {tag} of {src.name} is not a commit")
        got.append(oid.strip())
    if git(dest, "merge-base", "--is-ancestor", got[0], f"{ns}/main")[0]:
        stop(f"{tag} is not on main of {src.name}")
    return got


def signed(src, release, commit, signers, tmp):
    """The release key's signature over this source's SHA256SUMS names the release, the file and
    the commit."""
    files = []
    for name in ("SHA256SUMS", "SHA256SUMS.sig"):
        files.append(src.read(f"{src.web}/releases/download/v{release}/{name}"))
    allowed, sig = os.path.join(tmp, "allowed"), os.path.join(tmp, "sig")
    with open(allowed, "w", encoding="ascii", newline="\n") as f:
        for key in signers:
            f.write(f'foundry-release namespaces="foundry-release" {key}\n')
    with open(sig, "wb") as f:
        f.write(files[1])
    # on Windows never from PATH: the installer names the one it found
    keygen = os.environ.get("SSH_KEYGEN") or ("" if os.name == "nt" else "ssh-keygen")
    try:
        if not keygen:
            raise OSError("no ssh-keygen")
        p = subprocess.run([keygen, "-Y", "verify", "-f", allowed, "-I", "foundry-release",
                            "-n", "foundry-release", "-s", sig], input=files[0], timeout=60,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if p.returncode and re.search(rb"(unknown|illegal|invalid) option", p.stderr):
            raise OSError("too old for -Y verify")
    except (OSError, subprocess.TimeoutExpired):
        why = "no ssh-keygen with -Y verify here"
        if os.environ.get("FOUNDRY_ALLOW_UNVERIFIED") == "1":
            raise Away(why) from None                # as an unread one: GitHub goes on, loudly
        stop(f"cannot check v{release}'s signature: {why}")
    if p.returncode:
        stop(f"v{release}'s SHA256SUMS from {src.name} is not signed by the release key")
    at = {}
    for ln in files[0].decode("utf-8", "replace").splitlines():
        parts = ln.split()
        if len(parts) == 2 and parts[0][0] == "@":
            at.setdefault(parts[0], []).append(parts[1])
    if at.get("@release") != [release] or at.get("@file") != ["SHA256SUMS"]:
        stop(f"v{release}'s SHA256SUMS from {src.name} is signed for another release or file")
    if at.get("@commit") != [commit]:
        stop(f"v{release}'s signed SHA256SUMS from {src.name} names another commit than its tag "
             f"({commit})")


def main():
    release, dest, trusted = sys.argv[1], sys.argv[2], sys.argv[3] == "yes"
    if not re.fullmatch(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", release):
        stop("the release is not a release number (n.n.n)")
    signers = [k.strip() for k in os.environ.get("RELEASE_SIGNERS", "").splitlines() if k.strip()]
    since = os.environ.get("SIGS_FROM", "").strip()
    allow = os.environ.get("FOUNDRY_ALLOW_UNVERIFIED") == "1"
    try:
        doc = json.loads(sys.stdin.buffer.read(CAP) or b"{}")
    except (ValueError, RecursionError):
        doc = {}
    srcs = sources(doc, trusted)
    if len(srcs) == 1 and not srcs[0].host and srcs[0].repo == REPO and not signers:
        sys.exit(10)
    old = bool(signers and since and ver(release) < ver(since))
    if old and not allow:
        stop(f"v{release} is older than v{since}, the first signed release. Use a router at "
             f"v{since} or later, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
    tag, tmp = f"v{release}", tempfile.mkdtemp(prefix="foundry-rel-")
    try:
        os.mkdir(dest, 0o755)
        if git(dest, "init", "--quiet", "--bare")[0]:
            stop("git could not make a folder for the release")
        got = []
        for src in srcs:
            try:
                got.append((src, *fetch(src, dest, tag, tmp)))
            except Away as e:
                note(f"{src.name} did not give {tag}: {e}")
        if not got:
            stop(f"cannot download Foundry {tag} from any source", 12)
        if len({g[1] for g in got}) > 1:
            stop(f"the release sources name different commits for {tag}: "
                 + ", ".join(f"{g[0].name} {g[1]}" for g in got))
        commit, why, checked = got[0][1], [], False
        for src, *_ in got if signers and not old else []:
            try:
                signed(src, release, commit, signers, tmp)
                checked = True
                break
            except Away as e:
                why.append(f"{src.name}: {e}")
        if not checked:
            if all(g[0].host for g in got):
                stop(f"only {got[0][0].name} answered, and it counts alone only with a signature "
                     "by the release key" + (f" ({'; '.join(why)})" if why else
                     f". v{release} is older than the first signed release" if old else
                     ", which this installer does not know yet"), 12)
            if why and not allow:
                stop(f"the signed SHA256SUMS of {tag} could not be read ({'; '.join(why)})", 12)
            if why or old:
                note(f"!!! {tag} is NOT VERIFIED by a signature ({'; '.join(why) or 'too old'}): "
                     "FOUNDRY_ALLOW_UNVERIFIED=1 goes on anyway")
        # only what was compared: main is the tag's commit, and the tag object is GitHub's (it
        # holds a name of its own) or none. The LAN server's own main never leaves this folder
        obj = next((g[2] for g in got if not g[0].host), commit)
        for args in (("update-ref", f"refs/tags/{tag}", obj),
                     ("update-ref", "refs/heads/main", commit),
                     ("symbolic-ref", "HEAD", "refs/heads/main")):
            if git(dest, *args)[0]:
                stop("git could not write the release's refs")
        for src in srcs:
            for name in ("tag", "main"):
                git(dest, "update-ref", "-d", f"refs/foundry/src/{src.id}/{name}")
        print(f"   \u2713 Foundry {tag} read from " + " and ".join(g[0].name for g in got)
              + (", signed by the release key" if checked else "")
              + (": the same commit" if len(got) > 1 else ""), flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")
main()
# ---- end release fetch
'@

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
         ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$app = Join-Path $Root "app"
$venv = Join-Path $Root "venv"
$py = Join-Path $venv "Scripts\python.exe"
# v0.181.363 (R5b): Foundry from -Repo, or with FOUNDRY_REPO set: the router's list is not read
$repoGiven = $PSBoundParameters.ContainsKey("Repo") -or [bool]$env:FOUNDRY_REPO
$origin = $Repo                        # a fresh checkout's origin, wherever it was read from

# ------------------------------------------------------------------------------- -Uninstall
if (-not $Uninstall -and ($State -or $Game)) { Die "-State and -Game go with -Uninstall only" }
if ($Uninstall) {
    if (-not $State -or -not $Game) {
        Die "-Uninstall needs -State keep|delete AND -Game keep|delete: nothing is assumed"
    }
    $Root = Test-SafeRoot $Root
    $app = Join-Path $Root "app"
    $venv = Join-Path $Root "venv"
    $py = Join-Path $venv "Scripts\python.exe"
    $gone = @($app, $venv)
    if ($State -eq "delete") {
        $gone += @((Join-Path $Root "state"), (Join-Path $Root "config"), (Join-Path $Root "profiles"),
                   (Join-Path $env:APPDATA "FoundryClient"))
    }
    if ($Game -eq "delete") { $gone += (Join-Path $Root "game") }
    Write-Host "`nUninstalling Foundry from this PC ($Root)" -ForegroundColor White
    Write-Host "   state and settings: $State; the game checkout(s): $Game"
    Write-Host "   these folders are deleted:"
    foreach ($d in $gone) { Write-Host "     $d" }
    Write-Host "   the tools: only what Foundry installed (provision --uninstall); Git, Python and"
    Write-Host "   anything that was on this PC before stay"
    if (-not $Yes) {
        $ans = Read-Host "Type UNINSTALL to go ahead"
        if ($ans -ne "UNINSTALL") { Die "stopped, nothing changed" }
    }
    if (Test-Client) { Die "quit the Foundry Client first (tray icon -> Quit), then run this again" }
    if ((Test-Path $py) -and -not $SkipTools) {
        # v0.181.435: a tool in use is never removed, and without Foundry nothing removes it later:
        # said before anything is deleted (the plan; exit 3 = a tool is in use)
        Push-Location $app
        & $py -m foundry_client provision --uninstall --dry-run --components $Components
        $inUse = $LASTEXITCODE -eq 3
        $global:LASTEXITCODE = 0
        Pop-Location
        if ($inUse) {
            Warn "the tools marked 'stays' above are still in use. They would stay on this PC, and Foundry could not remove them later"
            $ans = ""
            if (-not $Yes) { $ans = Read-Host "Type KEEP to go on and leave them here" }
            if ($ans -ne "KEEP") { Die "stopped, nothing was deleted. Start the Foundry Client, press Stop at what runs (Status), quit it and run this again, or add -SkipTools to keep the tools" }
        }
    }
    if (Test-Path $py) {
        Push-Location $app
        & $py -m foundry_client remove-autostart | Out-Null
        Test-Exit "remove-autostart" -Soft
        if (-not $SkipTools) {
            & $py -m foundry_client provision --uninstall --components $Components
            Test-Exit "removing the tools" -Soft
        }
        Pop-Location
    } else { Warn "no ${py}: the tools stay (Components -> Remove in the Foundry Client, or uninstall them yourself)" }
    foreach ($d in @($app, $venv)) { if (Test-Path $d) { Remove-Item -Recurse -Force $d; Ok "removed $d" } }
    # v0.181.313: the foundry-workstation command and its PATH entry
    $bin = Join-Path $Root "bin"
    if (Test-Path (Join-Path $bin "foundry-workstation.cmd")) {
        Remove-Item -Force (Join-Path $bin "foundry-workstation.cmd")
        if (-not (Get-ChildItem $bin -Force | Select-Object -First 1)) { Remove-Item -Force $bin }
        $kept = (Get-UserPathRaw) -split ";" | Where-Object { $_ -and $_ -ne $bin }
        Set-UserPathRaw ($kept -join ";")
        Ok "removed foundry-workstation (and $bin from your PATH)"
    }
    if ($State -eq "delete") {
        foreach ($d in @((Join-Path $Root "state"), (Join-Path $Root "config"), (Join-Path $Root "profiles"),
                         (Join-Path $env:APPDATA "FoundryClient"))) {
            if (Test-Path $d) { Remove-Item -Recurse -Force $d; Ok "removed $d" }
        }
        Warn "the keys in Windows Credential Manager (entries starting with foundry) stay: remove them there if you want"
    } else { Ok "kept the state and settings ($Root\state, $Root\config, $env:APPDATA\FoundryClient)" }
    $games = Join-Path $Root "game"
    if ($Game -eq "delete") { if (Test-Path $games) { Remove-Item -Recurse -Force $games; Ok "removed $games" } }
    else { Ok "kept the game checkout(s) in $games" }
    Write-Host "`nDone. The router was not told: Access -> Machines -> Revoke (or Delete) this workstation." -ForegroundColor White
    Write-Host "The Foundry Client app itself: Settings -> Apps -> Foundry Client -> Uninstall (when you installed it with FoundryClientSetup.exe)."
    exit 0
}

Write-Host "`nFoundry workstation installer (Windows)" -ForegroundColor White
if ($admin) {
    # B12: per-user things (npm's global folder, the secret store, start at sign-in) would land
    # in the administrator's profile, not yours
    Warn "this runs elevated: Kilo, OpenCode, the keys and start at sign-in go to THIS account ($env:USERNAME). Run it from a normal PowerShell to install them for yourself."
}
if ($Import -and -not (Test-Path $Import)) { Die "-Import: no file $Import" }
# before anything in it runs (the venv's Python, two lines on)
if (Test-Path -LiteralPath $Root) { Protect-Root $Root }
# an enrolment already here (client.toml and its coordinator key): repair / upgrade needs no code
$enrolled = $null
$chk = $null
$inService = $false                    # v0.181.312: a machine already in service (re-enrolled too)
if (Test-Path $py) {
    $chk = & $py -m foundry_client workstation fetch --check
    if ($LASTEXITCODE -eq 0 -and $chk) {
        $inService = $true
        if (-not $Reenrol) { $enrolled = $chk | ConvertFrom-Json }
    }
    $global:LASTEXITCODE = 0
}
if ($Repair -and -not $enrolled) { Die "-Repair: this machine is not enrolled yet (run it with a code)" }
# v0.181.379: "none" = this PC moves to a router address with a trusted certificate: the stored
# fingerprint is forgotten and its files follow the address (workstation move-router, below)
$noPin = $Fingerprint -eq "none"       # and only the normal check decides: nothing is asked
$move = $noPin
if ($move) {
    if ((Add-Scheme $Router) -notlike "https://*") { Die "-Fingerprint none goes with your router's DNS name: -Router https://<name>" }
    $Fingerprint = ""
}
# the pinned https address it knows (only when that answered just now), else as before
if (-not $Router -and -not $Fingerprint -and $enrolled -and $enrolled.router_https) {
    $Router = [string]$enrolled.router_https; $Fingerprint = [string]$enrolled.router_fingerprint
}
if (-not $Router -and $enrolled) { $Router = [string]$enrolled.backend_url }
if (-not $Router) { $Router = Read-Host "Foundry router address (e.g. http://192.168.0.10:11435)" }
if (-not $Router) { Die "no router address (-Router http://<router>:11435)" }
$Router = $Router.TrimEnd("/")
$named = $Router; $Router = Add-Scheme $named
if (-not $Router) { Die "${named}: write http:// or https:// before it (for example https://$named)" }
if ($Fingerprint -and $Router -notlike "https://*") { Warn "-Fingerprint counts only with the router's https address (-Router https://<router>:11436): not used" }

# ------------------------------------------------------------------------------ 1. bootstrap
Say "1/5 Git and Python"
Update-SessionPath
$needPy = $true
if (Get-Command py -ErrorAction SilentlyContinue) {
    $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    $null = & py -3.12 --version 2>$null
    $needPy = ($LASTEXITCODE -ne 0)
    $ErrorActionPreference = $old; $global:LASTEXITCODE = 0
}
$boot = @()
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { $boot += ,@("Git.Git", $Pins.GIT_WINDOWS_VERSION) }
if ($needPy) { $boot += ,@("Python.Python.3.12", $Pins.PYTHON_WINDOWS_VERSION) }
foreach ($w in $boot) {
    # machine-wide: Windows asks for administrator rights for this package
    $wargs = @("install", "--id", $w[0], "-e", "--silent", "--accept-package-agreements",
               "--accept-source-agreements", "--disable-interactivity", "--scope", "machine")
    if ($w[1]) { $wargs += @("--version", $w[1]) }
    & winget @wargs | Out-Null
    # winget answers non-zero when the package is already there: the checks below decide
    Test-Exit "winget install $($w[0])" -Soft
}
Update-SessionPath
foreach ($t in @("git", "py")) {
    if (-not (Get-Command $t -ErrorAction SilentlyContinue)) { Die "$t was not found after the install (open a new PowerShell and run this again)" }
}
Ok "git, python 3.12"

$work = Join-Path $env:TEMP ("foundry-ws-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $work | Out-Null
& icacls $work /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" "SYSTEM:(OI)(CI)F" | Out-Null
Test-Exit "icacls $work"
$api = Join-Path $work "api.py"
[IO.File]::WriteAllText($api, $Helper, $Utf8)
# the answer holds the keys until they are stored: a private folder, deleted at the end
$enrollFile = Join-Path $work "enroll.json"
function Invoke-Helper([string[]]$HelperArgs) {
    $env:ROUTER = $Router; $env:FINGERPRINT = $Fingerprint; $env:OUT = $enrollFile
    $env:NO_PIN = $(if ($noPin) { "1" } else { "" })
    $out = & py -3.12 $api @HelperArgs
    $code = $LASTEXITCODE
    Remove-Item Env:ROUTER, Env:FINGERPRINT, Env:OUT, Env:NO_PIN -ErrorAction SilentlyContinue
    $global:LASTEXITCODE = $code
    return $out
}

# v0.181.379: Windows fetches a public root certificate the first time one of its own programs meets
# it, and Python sees only the roots that are there. So one request of Windows's own to the router
# before its certificate is checked the normal way (no -Fingerprint). Its answer is not used
function Update-RootCertificates {
    if ($Fingerprint -or $Router -notlike "https://*") { return }
    try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -MaximumRedirection 0 "$Router/health" | Out-Null } catch { }
}
Update-RootCertificates

try {
    # this installer must match the router's release (as workstation.sh): the router's own copy
    # runs instead, before a code is asked for (a code works once)
    # (this copy and its SHA256SUMS always come from GitHub: the router is not trusted yet)
    if (-not $Matched -and -not $env:FOUNDRY_REPO) {
        $rv = [string](Invoke-Helper @("health"))
        # v0.181.358 (as slot.ps1's A-H3): a release number only, before it goes into a URL (over
        # an http router a forged "x/../.." would fetch another repository's script and run it)
        if ($rv -and $rv -cnotmatch '^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}\z') { Die "the router's release is not a release number (n.n.n): '$(Format-Shown $rv)'. Stopped, nothing fetched" }
        if ($rv) {
            $new = Join-Path $work "workstation.ps1"
            $fetched = $false
            try {
                Invoke-WebRequest -UseBasicParsing -OutFile $new `
                    "https://raw.githubusercontent.com/Vipast82/foundry-router/v$rv/install/workstation.ps1"
                try { Invoke-WebRequest -UseBasicParsing -OutFile (Join-Path $work "pins.env") `
                    "https://raw.githubusercontent.com/Vipast82/foundry-router/v$rv/install/pins.env" } catch {
                    Remove-Item -Force (Join-Path $work "pins.env") -ErrorAction SilentlyContinue }
                $fetched = $true
            } catch { Warn "could not fetch the router's installer v$rv ($($_.Exception.Message)): carrying on with this one" }
            if ($fetched -and (Get-FileHash $new).Hash -ne (Get-FileHash $PSCommandPath).Hash) {
                Test-PublishedHash $new $rv "install/workstation.ps1" ([string]$env:FOUNDRY_SETUP_SHA256)
                Test-PublishedPins (Join-Path $work "pins.env") $rv
                Write-Host "   this installer is not the router's (v$rv): running v$rv's installer"
                $params = @{} + $PSBoundParameters
                $params["Router"] = $Router
                if ($Fingerprint) { $params["Fingerprint"] = $Fingerprint }
                $params["Matched"] = $true
                & $new @params
                exit $LASTEXITCODE
            }
        }
    }

    # ------------------------------------------------------------------------------ 2. enroll
    $code = ""
    $left = ""
    if ($CodeFile) {
        $code = (Get-Content -Raw -Encoding UTF8 $CodeFile).Trim()
    } elseif (-not $Repair) {
        $q = if ($enrolled) { "Enrollment code (another project, or New code to re-enrol), or Enter to repair / upgrade" }
             else { "One-time code from Access -> Machines -> Add a workstation" }
        $s = Read-Host $q -AsSecureString
        $code = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
            [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s))
    }
    if ($code) {
        Say "2/5 enrollment"
        if (@($ReleaseSigners | Where-Object { ([string]$_).Trim() }).Count -gt 0 -and -not $repoGiven) {
            # v0.181.365 (R2b): the code works once, and Foundry's own signature check comes after
            # the enrolment: a release that is not signed (or still being built) stops here first
            $first = [string](Invoke-Helper @("release"))
            if ($first -cmatch '^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}\z') {
                Write-Host "   v${first}: its signature is checked before the code is used (after a stop here the same code still works)"
                if (-not (Get-ReleaseSums $first) -and $env:FOUNDRY_ALLOW_UNVERIFIED -ne "1") {
                    Die "cannot read v$first's SHA256SUMS (a release's files appear a few minutes after its tag): stopped, nothing changed, the code is not used"
                }
            }
        }
        $env:CODE = $code
        Invoke-Helper @("enroll")
        $rc = $LASTEXITCODE
        Remove-Item Env:CODE -ErrorAction SilentlyContinue
        $code = $null
        if ($rc -ne 0) { Die "enrollment refused (a code works once; make a New code)" }
        $left = "the code is used now: make a New code (Access -> Machines) before you run this again"
    } elseif ($enrolled) {
        Say "2/5 repairing / upgrading with this machine's enrolment (no code)"
        $fargs = @("-m", "foundry_client", "workstation", "fetch", "--out", $enrollFile, "--router", $Router)
        if ($Fingerprint) { $fargs += @("--fingerprint", $Fingerprint) }
        if ($Project) { $fargs += @("--project", $Project) }
        & $py @fargs | Out-Null
        Test-Exit "reading this machine's enrolment from the router (revoked? run again with a New code)"
        Invoke-Helper @("pinned")
        Test-Exit "reading the router's answer"
        Ok "enrolment read again"
    } else {
        Die "no enrollment code"
    }
    $en = Get-Content -Raw -Encoding UTF8 $enrollFile | ConvertFrom-Json
    $version = [string]$en.router_version

    # ------------------------------------------------------------------------------ 3. Foundry
    Say "3/5 Foundry v$version, the game, the settings"
    $running = Test-Client
    $updating = $false
    # v0.181.363 (R5b): only when Foundry is really cloned or fetched here, the router's
    # release sources are read first (a stop changes nothing); $Repo is then the checked
    # repository in $work, and the commands stay the same
    function Select-ReleaseRepo {
        if ($repoGiven) { return $Repo }
        $list = [string](Invoke-Helper @("get", "release_sources"))
        Test-Exit "reading the router's release sources"
        $trusted = [bool][string](Invoke-Helper @("get", "tls_pinned")) -or [string](Invoke-Helper @("get", "tls_trusted")) -eq "True"
        $from = Read-ReleaseSources $version $list $trusted $left
        if ($from) { return $from }
        return $Repo
    }
    if (-not (Test-Path (Join-Path $app ".git"))) {
        $Repo = Select-ReleaseRepo
        if (-not (Test-Path -LiteralPath $Root)) { Protect-Root $Root }
        & git -c advice.detachedHead=false clone -q --branch "v$version" -- $Repo $app
        Test-Exit "git clone $Repo (v$version)"
        if ($Repo -ne $origin) { & git -C $app remote set-url origin $origin; Test-Exit "git remote set-url origin" }
    } elseif ((Get-ExactTag $app) -eq "v$version") {
        Ok "Foundry is at v$version already"
    } elseif ($running) {
        # the coordinator runs from this checkout: the client's own update moves it at a gap
        # (restarting the coordinator and the client, rolling back on a failure)
        & $py -m foundry_client workstation update --tag "v$version" | Out-Null
        if ($LASTEXITCODE -eq 0) { $updating = $true; Ok "the running client moves Foundry to v$version at the next gap (Client page -> Update)" }
        else { Warn "the client's update to v$version did not start: the checkout stays where it is while the coordinator runs (quit the client and run this again)"; $global:LASTEXITCODE = 0 }
    } else {
        $Repo = Select-ReleaseRepo
        & git -C $app fetch -q -f $Repo "+refs/tags/v$($version):refs/tags/v$($version)"
        Test-Exit "git fetch v$version"
        & git -C $app -c advice.detachedHead=false checkout -q --force "v$version"
        Test-Exit "git checkout v$version"
    }
    Read-Pins (Join-Path $app "install\pins.env") $Pins
    if (-not (Test-Path $py)) { & py -3.12 -m venv $venv; Test-Exit "python -m venv" }
    if (-not $updating) {
        & $py -m pip install -q --upgrade pip
        Test-Exit "pip install --upgrade pip" -Soft
        & $py -m pip install -q -e "$app[client]"
        Test-Exit "pip install Foundry"
    }
    Ok "Foundry in $app (Python in $venv)"
    if (-not $updating) {
        # v0.181.312: this PC against the router's recommended specs (Fleet -> Setup). Below the
        # minimum asks first on a new install; a machine already in service (its keys and
        # client.toml here: repair, update, another project, a re-enrolment) only gets the warning
        Say "recommended specs"
        $sargs = @("-m", "foundry_client", "workstation", "spec-check", "--enrollment", $enrollFile,
                   "--root", $Root, "--router", $Router)
        if ($InstallAnyway) { $sargs += "--install-anyway" }
        if ($inService) { $sargs += "--warn-only" }
        & $py @sargs
        if ($LASTEXITCODE -eq 3) { Die "below the recommended minimum. The code is used now: make a New code (Access -> Machines) and run it again with -InstallAnyway to install anyway" }
        $global:LASTEXITCODE = 0
    }
    Push-Location $app
    $raw = & $py -m foundry_client workstation apply --enrollment $enrollFile --root $Root --secret-store $SecretStore
    Test-Exit "storing the keys and settings"
    $summary = ($raw -join "`n") | ConvertFrom-Json
    Ok "keys $(if ($summary.keys_changed) { 'stored' } else { 'kept' }) ($($summary.secret_store) store); projects here: $(@($summary.projects) -join ', ') (default: $($summary.default_project))"
    if ($updating -and $en.tls_pinned -and -not $summary.PSObject.Properties["router_https"] -and
            @($en.release_sources.sources | Where-Object { $_.id -eq "local" }).Count) {
        Warn "the client here is older than v0.181.363 and cannot keep the router's https address: run this installer once more after it has updated, or Update now never reads the LAN copy"
    }
    $game = $summary.layout.game
    if (-not (Test-Path (Join-Path $game ".git"))) {
        if ($summary.repo.kind -eq "none" -and -not $en.keys.FOUNDRY_COORDINATOR_KEY) {
            # a repair with the game folder gone: its repo key once more (only on request)
            $fargs = @("-m", "foundry_client", "workstation", "fetch", "--out", $enrollFile, "--router", $Router,
                       "--project", $en.project, "--repo-key")
            if ($Fingerprint) { $fargs += @("--fingerprint", $Fingerprint) }
            & $py @fargs | Out-Null
            if ($LASTEXITCODE -eq 0) {
                Invoke-Helper @("pinned")
                $raw = & $py -m foundry_client workstation apply --enrollment $enrollFile --root $Root --secret-store $SecretStore
                if ($LASTEXITCODE -eq 0) { $summary = ($raw -join "`n") | ConvertFrom-Json }
            }
            $global:LASTEXITCODE = 0
        }
        $clone = $en.game.clone_url
        if (-not $clone) { $clone = Read-Host "The game's clone URL (set workspace.clone_url on the router to skip this)" }
        if (-not $clone) { Die "no clone URL for $($en.project)" }
        # v0.181.305: the clone and checkout ssh commands (a pinned host key when the router
        # has one) and the push URL come from the summary
        if ($summary.repo.clone_ssh) {
            $env:GIT_SSH_COMMAND = $summary.repo.clone_ssh
        } elseif ($summary.repo.kind -eq "ssh") {
            $env:GIT_SSH_COMMAND = "ssh -i `"$($summary.repo.path)`" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
        }
        $branch = if ($en.game.branch) { $en.game.branch } else { "main" }
        $gitc = @(); if ($summary.repo.kind -eq "https") { $gitc = @("-c", "credential.helper=store") }
        # v0.181.379: another machine holds the whole history (Fleet names it): this one takes the
        # commits and today's files, and git fetches an old file when it is read
        $part = @(); if ($en.game.recent_only -eq $true -and -not $FullCopy) { $part = @("--filter=blob:none") }
        & git @gitc clone -q @part --branch $branch -- $clone $game
        Test-Exit "cloning $clone (a private repo needs workspace.repo_key_secret on the router)"
        Remove-Item Env:GIT_SSH_COMMAND -ErrorAction SilentlyContinue
        if ($summary.repo.core_ssh) {
            & git -C $game config core.sshCommand $summary.repo.core_ssh
            Test-Exit "git config core.sshCommand"
        } elseif ($summary.repo.kind -eq "ssh") {
            & git -C $game config core.sshCommand "ssh -i `"$($summary.repo.path)`" -o IdentitiesOnly=yes"
            Test-Exit "git config core.sshCommand"
        }
        if ($summary.repo.kind -eq "https") { & git -C $game config credential.helper store; Test-Exit "git config credential.helper" }
        if ($summary.repo.push_url) { & git -C $game config remote.origin.pushurl $summary.repo.push_url; Test-Exit "git config remote.origin.pushurl" }
    }
    $prof = (& $py -m foundry_client workstation profile --enrollment $enrollFile --root $Root) -join "`n" | ConvertFrom-Json
    Test-Exit "writing project.toml / kilo.jsonc"
    Ok "game in $game; written: $(if (@($prof.written).Count) { @($prof.written) -join ', ' } else { 'nothing (kept as they were)' })"
    foreach ($pr in @($prof.problems)) { if ($pr) { Warn $pr } }
    if (@($summary.coding_clients) -contains "opencode") { Ok "coding client: OpenCode (components.opencode on; opencode.jsonc)" }

    $moved = $false
    if ($move) {
        # the address it had: the apply step above fills the new one in over the client's default
        $oldArgs = @()
        if ($chk) { $o = [string]($chk | ConvertFrom-Json).backend_url; if ($o) { $oldArgs = @("--old", $o) } }
        $mv = & $py -m foundry_client workstation move-router --router $Router --root $Root @oldArgs
        if ($LASTEXITCODE -eq 0) {
            $moved = $true
            Ok "this PC uses $Router from now on, and keeps no fingerprint"
            foreach ($f in @((($mv -join "`n") | ConvertFrom-Json).left)) { if ($f) { Warn "$f names another router address: look at it by hand" } }
        } else { Warn "this PC still uses its old address: run this installer again with the same options"; $global:LASTEXITCODE = 0 }
    }

    # ------------------------------------------------------------------------------- 4. tools
    Say "4/5 the tools (install\components.toml)"
    $toolsLeft = @()                   # v0.181.435: what stayed as it was, for the last words
    if (-not $SkipTools) {
        # machine-wide steps (Node, PowerShell) through one short elevated helper: Windows asks
        # once; the per-user ones (Kilo, OpenCode, the Studio MCP server, rokit and the game's
        # tools, the Studio plugins, Blender in your tools folder) run as you
        $env:FOUNDRY_PROVISION_LEFT = Join-Path $work "tools-left.txt"
        & $py -m foundry_client provision --apply --components $Components --enrollment $enrollFile --game $game
        if ($LASTEXITCODE -ne 0) {
            if (Test-Path $env:FOUNDRY_PROVISION_LEFT) { $toolsLeft = @([IO.File]::ReadAllLines($env:FOUNDRY_PROVISION_LEFT) | Where-Object { $_ }) }
            if (-not $toolsLeft.Count) { $toolsLeft = @("failed`tsome tools (the FAIL lines above name them)") }
            Warn "some tools were not installed or changed (the FAIL lines above): the end of this run says what to do"
            $global:LASTEXITCODE = 0
        }
        Remove-Item Env:FOUNDRY_PROVISION_LEFT -ErrorAction SilentlyContinue
        Update-SessionPath
    } else {
        Warn "-SkipTools: no tools installed or checked"
    }
    if ($Import) {
        # the work from the old workstation (workstation.sh --import); nothing runs yet here
        if ($running) { Die "-Import: quit the Foundry Client first (the import replaces its state)" }
        $s = Read-Host "The export's passphrase" -AsSecureString
        $pass = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
            [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s))
        $OutputEncoding = New-Object System.Text.UTF8Encoding($false)    # 5.1 pipes ASCII otherwise
        $pass | & $py -m foundry_client workstation import $Import --root $Root --passphrase-stdin
        $rc = $LASTEXITCODE
        $pass = $null
        if ($rc -ne 0) { Die "the import failed (exit $rc)" }
        Ok "the work from the old workstation is here"
    }
    Pop-Location
} finally {
    Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
}

# ---------------------------------------------------------------------------------- 5. client
Say "5/5 the Foundry Client"
# v0.181.313: one command for update / repair / status / uninstall from now on, on your PATH
$fw = Join-Path $app "install\foundry-workstation.ps1"
if (Test-Path $fw) {
    try {
        $bin = Join-Path $Root "bin"
        New-Item -ItemType Directory -Force $bin | Out-Null
        if ($fw -match '[^\x20-\x7e]') { throw "the folder name has characters a .cmd file cannot hold" }
        # (goto) first: cmd stops reading this file, so an uninstall that deletes it ends clean
        Set-Content -Encoding ASCII -Path (Join-Path $bin "foundry-workstation.cmd") -Value `
            "@(goto) 2>nul & powershell -NoProfile -ExecutionPolicy Bypass -File `"$fw`" %*"
        $userPath = Get-UserPathRaw
        if (-not (($userPath -split ";") -contains $bin)) {
            Set-UserPathRaw ((@($userPath, $bin) | Where-Object { $_ }) -join ";")
        }
        Ok "foundry-workstation update | repair | status | uninstall (a new terminal finds it)"
    } catch { Warn "could not put foundry-workstation on your PATH ($($_.Exception.Message)): run $fw" }
}
Push-Location $app
if ($AtBoot) {
    & $py -m foundry_client install-autostart --at-boot
    Test-Exit "install-autostart --at-boot (run from an administrator terminal)" -Soft
} else {
    & $py -m foundry_client install-autostart | Out-Null
    Test-Exit "install-autostart" -Soft
}
if ($running -and ($summary.keys_changed -or $moved)) {
    # (re-)enrolled: the old keys are revoked; the client and the coordinator, Kilo and OpenCode
    # it started come back with the new ones
    & $py -m foundry_client workstation restart | Out-Null
    Test-Exit "restarting the running client" -Soft
    Ok "the running client restarted with the new settings"
} elseif (-not $running -and -not $NoStart) {
    Start-Process -FilePath (Join-Path $venv "Scripts\pythonw.exe") -ArgumentList "-m", "foundry_client", "run" -WorkingDirectory $app
}
if (-not $NoStart) {
    $up = $false
    foreach ($i in 1..45) { if (Test-Client) { $up = $true; break }; Start-Sleep -Seconds 2 }
    if ($up -and $summary.default_project -eq $en.project) {
        & $py -m foundry_client apply-kilo-config --no-reload | Out-Null
        Test-Exit "apply-kilo-config (run it once the client is up)" -Soft
        if ($LASTEXITCODE -eq 0) { Ok "Kilo's role rules written into kilo.jsonc" }
    } elseif ($up) {
        & $py -m foundry_client coordinator --state "$Root\state" --profiles "$app\foundry_coordinator\projects" `
            kilo-config $en.project --path "$($summary.layout.game)/kilo.jsonc" --apply | Out-Null
        Test-Exit "kilo-config for $($en.project)" -Soft
    } else {
        Warn "the client did not answer yet: run 'foundry-client apply-kilo-config' once it is up"
    }
    & $py -m foundry_client doctor
    Test-Exit "doctor" -Soft
}
& $py -m foundry_client doctor --platform
Test-Exit "doctor --platform" -Soft
Pop-Location
Write-Host "`nDone$(if (@($toolsLeft).Count) { ', but not with all tools (see the end)' }). On Access -> Machines -> Workstations: if another workstation still runs $($en.project), this one is on standby until you press Make active there." -ForegroundColor White
# ---- v0.181.435: the tools that stayed as they were, and the way to change them
function Show-ToolsLeft([string[]]$Left) {
    if (-not @($Left).Count) { return }
    Write-Host "`nNot everything is at this release. These tools stayed as they were:" -ForegroundColor Yellow
    foreach ($l in $Left) { Write-Host "   - $(($l -split "`t", 2)[1])" }
    if (@($Left | Where-Object { $_ -like "use*" }).Count) {
        Write-Host "   Foundry runs on this PC, and a tool in use is not changed. At a quiet moment, and after"
        Write-Host "   an update that is still under way, press Stop at what runs (Foundry Client, Status), run"
        Write-Host "   this installer again with -Repair, then press Start there."
    }
    if (@($Left | Where-Object { $_ -like "failed*" }).Count) {
        Write-Host "   What failed: the FAIL lines above say why. Then run this installer again with -Repair."
    }
}
# ---- end
Show-ToolsLeft @($toolsLeft)
exit 0                  # a soft warning above (doctor) is not the installer failing
