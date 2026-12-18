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
    [string]$Fingerprint = "",         # an https router's certificate SHA-256 (self-signed)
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
# D66 (v0.181.358): R2b pins the release key here. It is never taken from the environment.
$ReleaseSigners = @()
$SigsFrom = ""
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
    $run = {
        # a program with the exact bytes $In on its standard input: @(exit code, its output)
        param([string]$Exe, [string]$ArgLine, [byte[]]$In)
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $Exe
        $psi.Arguments = $ArgLine
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardInput = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $p = [Diagnostics.Process]::Start($psi)
        $o = $p.StandardOutput.ReadToEndAsync()
        $e = $p.StandardError.ReadToEndAsync()
        try { if ($In) { $p.StandardInput.BaseStream.Write($In, 0, $In.Length) }; $p.StandardInput.Close() } catch { }
        if (-not $p.WaitForExit(60000)) { try { $p.Kill() } catch { }; return @(-1, "timed out") }
        $p.WaitForExit()
        return @($p.ExitCode, ([string]$o.Result + [string]$e.Result))
    }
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
        # ssh-keygen: never from PATH (this may run elevated). Windows' own OpenSSH client, then Git
        # for Windows', then OpenSSH in Program Files: the first that knows -Y verify (OpenSSH 8.1
        # on; Windows 10's inbox 7.7 does not)
        $cands = @(([Environment]::SystemDirectory + "\OpenSSH\ssh-keygen.exe"))
        if ($env:ProgramFiles) {
            $cands += @(($env:ProgramFiles + "\Git\usr\bin\ssh-keygen.exe"), ($env:ProgramFiles + "\OpenSSH\ssh-keygen.exe"))
        }
        $kg = ""
        foreach ($cand in $cands) {
            if (-not (Test-Path -LiteralPath $cand -PathType Leaf)) { continue }
            try {
                $probe = & $run $cand "-Y verify" $null
                if ([string]$probe[1] -match "verify" -and [string]$probe[1] -notmatch "unknown option|illegal option") { $kg = $cand; break }
            } catch { }
        }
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
        $res = & $run $kg ('-Y verify -f "' + $allowed + '" -I foundry-release -n foundry-release -s "' + $sig + '"') $Sums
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
# -Fingerprint (PowerShell 5.1 cannot pin a self-signed certificate). Values never printed.
$Helper = @'
import hashlib, http.client, json, os, socket, ssl, sys, urllib.parse
def conn(router, fp):
    u = urllib.parse.urlsplit(router)
    if u.scheme != "https":
        return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30)
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30, context=ctx)
    c.connect()
    got = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest().upper()
    got = ":".join(got[i:i + 2] for i in range(0, len(got), 2))
    if fp and fp.replace(":", "").upper() != got.replace(":", ""):
        sys.exit(f"X the router's certificate is {got}, not the one expected: stopped")
    if not fp:
        print(f"   router certificate SHA-256: {got}")
        if input("   Same as Access -> Secrets -> Transport shows? [y/N] ").strip().lower() != "y":
            sys.exit("X stopped: certificate not confirmed")
    return c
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
        c = conn(router, (fp or "x") if router.startswith("https") else "")
        c.request("GET", "/health"); d = json.loads(c.getresponse().read() or b"{}")
        print(d.get("version") or "")
    except (OSError, ValueError, SystemExit):
        print("")
elif cmd == "enroll":
    try:
        c = conn(router, fp)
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
                 + ((e.get("message") if isinstance(e, dict) else str(e)) or f"HTTP {r.status}"))
    if d.get("kind") != "workstation":
        sys.exit("X that code is not for a workstation (Add a workstation)")
    d["router"] = router
    if not d.get("router_http") and router.startswith("http://"):
        d["router_http"] = router
    with open(out, "w", encoding="utf-8") as f:
        json.dump(d, f)
    kept = d.get("keys_kept") or []
    print(f"   OK  {'project added' if kept else 'enrolled'}: {d['machine']} for {d['project']}; "
          f"router v{d['router_version']}")
elif cmd == "get":
    d = json.load(open(out, encoding="utf-8"))
    for k in sys.argv[2].split("."):
        d = d.get(k) if isinstance(d, dict) else None
    print(json.dumps(d) if isinstance(d, (list, dict)) else ("" if d is None else d))
'@

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
         ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$app = Join-Path $Root "app"
$venv = Join-Path $Root "venv"
$py = Join-Path $venv "Scripts\python.exe"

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
# an enrolment already here (client.toml and its coordinator key): repair / upgrade needs no code
$enrolled = $null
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
if (-not $Router -and $enrolled) { $Router = [string]$enrolled.backend_url }
if (-not $Router) { $Router = Read-Host "Foundry router address (e.g. http://192.168.0.10:11435)" }
if (-not $Router) { Die "no router address (-Router http://<router>:11435)" }
$Router = $Router.TrimEnd("/")
if ($Router -notmatch "^https?://") { $Router = "http://$Router" }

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
    $out = & py -3.12 $api @HelperArgs
    $code = $LASTEXITCODE
    Remove-Item Env:ROUTER, Env:FINGERPRINT, Env:OUT -ErrorAction SilentlyContinue
    $global:LASTEXITCODE = $code
    return $out
}

try {
    # this installer must match the router's release (as workstation.sh): the router's own copy
    # runs instead, before a code is asked for (a code works once)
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
                $params["Matched"] = $true
                & $new @params
                exit $LASTEXITCODE
            }
        }
    }

    # ------------------------------------------------------------------------------ 2. enroll
    $code = ""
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
        $env:CODE = $code
        Invoke-Helper @("enroll")
        $rc = $LASTEXITCODE
        Remove-Item Env:CODE -ErrorAction SilentlyContinue
        $code = $null
        if ($rc -ne 0) { Die "enrollment refused (a code works once; make a New code)" }
    } elseif ($enrolled) {
        Say "2/5 repairing / upgrading with this machine's enrolment (no code)"
        $fargs = @("-m", "foundry_client", "workstation", "fetch", "--out", $enrollFile, "--router", $Router)
        if ($Fingerprint) { $fargs += @("--fingerprint", $Fingerprint) }
        if ($Project) { $fargs += @("--project", $Project) }
        & $py @fargs | Out-Null
        Test-Exit "reading this machine's enrolment from the router (revoked? run again with a New code)"
        Ok "enrolment read again"
    } else {
        Die "no enrollment code"
    }
    $en = Get-Content -Raw -Encoding UTF8 $enrollFile | ConvertFrom-Json
    $version = [string]$en.router_version

    # ------------------------------------------------------------------------------ 3. Foundry
    Say "3/5 Foundry v$version, the game, the settings"
    New-Item -ItemType Directory -Force -Path $Root | Out-Null
    $running = Test-Client
    $updating = $false
    if (-not (Test-Path (Join-Path $app ".git"))) {
        & git -c advice.detachedHead=false clone -q --branch "v$version" -- $Repo $app
        Test-Exit "git clone $Repo (v$version)"
    } elseif ((Get-ExactTag $app) -eq "v$version") {
        Ok "Foundry is at v$version already"
    } elseif ($running) {
        # the coordinator runs from this checkout: the client's own update moves it at a gap
        # (restarting the coordinator and the client, rolling back on a failure)
        & $py -m foundry_client workstation update --tag "v$version" | Out-Null
        if ($LASTEXITCODE -eq 0) { $updating = $true; Ok "the running client moves Foundry to v$version at the next gap (Client page -> Update)" }
        else { Warn "the client's update to v$version did not start: the checkout stays where it is while the coordinator runs (quit the client and run this again)"; $global:LASTEXITCODE = 0 }
    } else {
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
    $game = $summary.layout.game
    if (-not (Test-Path (Join-Path $game ".git"))) {
        if ($summary.repo.kind -eq "none" -and -not $en.keys.FOUNDRY_COORDINATOR_KEY) {
            # a repair with the game folder gone: its repo key once more (only on request)
            $fargs = @("-m", "foundry_client", "workstation", "fetch", "--out", $enrollFile, "--router", $Router,
                       "--project", $en.project, "--repo-key")
            if ($Fingerprint) { $fargs += @("--fingerprint", $Fingerprint) }
            & $py @fargs | Out-Null
            if ($LASTEXITCODE -eq 0) {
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
        & git @gitc clone -q --branch $branch -- $clone $game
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

    # ------------------------------------------------------------------------------- 4. tools
    Say "4/5 the tools (install\components.toml)"
    if (-not $SkipTools) {
        # machine-wide steps (Node, PowerShell) through one short elevated helper: Windows asks
        # once; the per-user ones (Kilo, OpenCode, the Studio MCP server, rokit and the game's
        # tools, the Studio plugins, Blender in your tools folder) run as you
        & $py -m foundry_client provision --apply --components $Components --enrollment $enrollFile --game $game
        Test-Exit "the tools (run 'foundry-client provision --apply' again, or Components in the Foundry Client)" -Soft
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
if ($running -and $summary.keys_changed) {
    # (re-)enrolled: the old keys are revoked; the client and the coordinator, Kilo and OpenCode
    # it started come back with the new ones
    & $py -m foundry_client workstation restart | Out-Null
    Test-Exit "restarting the running client" -Soft
    Ok "the running client restarted with the new keys"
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
Write-Host "`nDone. On Access -> Machines -> Workstations: if another workstation still runs $($en.project), this one is on standby until you press Make active there." -ForegroundColor White
exit 0                  # a soft warning above (doctor) is not the installer failing
