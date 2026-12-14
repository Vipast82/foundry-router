<#
hash_fnv.ps1 - FNV-1a 32 of committed file bytes (git blobs), for the live-vs-HEAD hash verify.

Arithmetic: 64-bit integers split into 16-bit halves so PowerShell 5.1 never overflows.
The Luau side (tests/GateRunner.lua verifyLive) hashes each live Script.Source the same
way and compares with the map this script writes.

Usage (repo root; PowerShell 7 - Windows PowerShell 5.1 also works where scripts may run):
  pwsh -NoProfile -File tools/hash_fnv.ps1 -SelfTest
  pwsh -NoProfile -File tools/hash_fnv.ps1 -Paths src/server/Services/SampleService.lua,tests/checks/SampleService_check.lua
  pwsh -NoProfile -File tools/hash_fnv.ps1 -All                  # every tracked .lua/.luau under src/ and tests/
  pwsh -NoProfile -File tools/hash_fnv.ps1 -All -Rev HEAD -Json docs/progress/<ID>_hashes.json
-Paths takes a comma list (under -File it arrives as one string; it is split here).
All blobs come from one `git cat-file --batch` process (fast even for -All).
-PurePs hashes with the PowerShell loop instead of the compiled twin (slow; for cross-checks).

Output lines:  REV <path> <hash8> (<bytes> bytes)   then   HASH_FNV <n> files PASS|FAIL
-Json writes {"rev": "<sha>", "files": {"<path>": "<hash8>", ...}} (UTF-8, no BOM, LF).
Exit code 1 on any git error or a failed self-test.
#>
param(
    [string]$Rev = 'HEAD',
    [string[]]$Paths = @(),
    [switch]$All,
    [string]$Json = '',
    [string]$Repo = '',
    [switch]$SelfTest,
    [switch]$PurePs
)
$ErrorActionPreference = 'Stop'
if ($Repo -eq '') { $Repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path }

# The PowerShell byte loop below costs ~10 s for -All; a compiled twin (same FNV-1a 32) does it in
# well under a second. The self-test checks the two agree; -PurePs forces the loop.
$script:FastFnv = $false
if (-not $PurePs) {
    try {
        if (-not ('AuFnv32' -as [type])) {
            Add-Type -TypeDefinition @'
public static class AuFnv32 {
    public static string Hash(byte[] data) {
        uint h = 2166136261;
        foreach (byte b in data) { h ^= b; h = unchecked(h * 16777619); }
        return h.ToString("x8");
    }
}
'@
        }
        $script:FastFnv = $true
    } catch {
        $script:FastFnv = $false
    }
}

function Get-Fnv32([byte[]]$Bytes) {
    if ($script:FastFnv) { return [AuFnv32]::Hash($Bytes) }
    return Get-Fnv32Ps $Bytes
}

function Get-Fnv32Ps([byte[]]$Bytes) {
    [int64]$h = 2166136261
    foreach ($b in $Bytes) {
        $h = [int64]([int64]$h -bxor [int64]$b)
        $lo = $h % 65536
        $hi = ($h - $lo) / 65536
        $mlo = ($lo * 16777619) % 4294967296
        $mhi = ($hi * 16777619) % 4294967296
        $h = ($mlo + $mhi * 65536) % 4294967296
    }
    return $h.ToString('x8')
}

function Invoke-GitBytes([string[]]$GitArgs) {
    $proc = New-Object System.Diagnostics.Process
    $psi = $proc.StartInfo
    $psi.FileName = 'git'
    $psi.Arguments = ($GitArgs -join ' ')
    $psi.WorkingDirectory = $Repo
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    [void]$proc.Start()
    $ms = New-Object System.IO.MemoryStream
    $proc.StandardOutput.BaseStream.CopyTo($ms)
    $err = $proc.StandardError.ReadToEnd()
    $proc.WaitForExit()
    if ($proc.ExitCode -ne 0) { throw ("git " + $psi.Arguments + " failed: " + $err.Trim()) }
    return ,$ms.ToArray()
}

if ($SelfTest) {
    $vectors = @(
        @('', '811c9dc5'), @('a', 'e40c292c'), @('foobar', 'bf9cf968'),
        @("local x = 1`n", ''), @('Roblox game', '')
    )
    $ok = $true
    foreach ($v in $vectors) {
        $got = Get-Fnv32 ([Text.Encoding]::UTF8.GetBytes($v[0]))
        if ($v[1] -ne '') {
            $pass = ($got -eq $v[1])
            $ok = $ok -and $pass
            Write-Output ("{0}: fnv1a32('{1}') = {2} expect {3}" -f $(if ($pass) { 'PASS' } else { 'FAIL' }), $v[0], $got, $v[1])
        } else {
            Write-Output ("INFO: fnv1a32('{0}') = {1}" -f ($v[0] -replace "`n", '\n'), $got)
        }
    }
    $utf = Get-Fnv32 ([Text.Encoding]::UTF8.GetBytes([string][char]0x00E9))
    Write-Output ("INFO: fnv1a32(U+00E9 as UTF-8 C3 A9) = " + $utf)
    if ($script:FastFnv) {
        $sample = [Text.Encoding]::UTF8.GetBytes(("local x = 1`n" * 50) + [string][char]0x00E9)
        $pass = ((Get-Fnv32Ps $sample) -eq [AuFnv32]::Hash($sample))
        $ok = $ok -and $pass
        Write-Output ("{0}: compiled FNV == PowerShell loop" -f $(if ($pass) { 'PASS' } else { 'FAIL' }))
    } else {
        Write-Output 'INFO: compiled FNV not loaded; PowerShell loop in use'
    }
    Write-Output ("HASH_FNV SELFTEST " + $(if ($ok) { 'PASS' } else { 'FAIL' }))
    if (-not $ok) { exit 1 }
    exit 0
}

if ($All) {
    $listed = [Text.Encoding]::UTF8.GetString((Invoke-GitBytes @('ls-tree', '-r', '--name-only', $Rev, '--', 'src', 'tests')))
    $Paths = @($listed -split "`n" | Where-Object { $_ -match '\.(lua|luau)$' } | Sort-Object)
}
# `-File hash_fnv.ps1 -Paths a,b,c` arrives as ONE string 'a,b,c' (only -Command splits arrays): split it.
$Paths = @($Paths | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim().Replace('\', '/') } | Where-Object { $_ -ne '' })
if ($Paths.Count -eq 0) { Write-Output 'usage: -Paths a,b | -All | -SelfTest'; exit 1 }

$sha = ([Text.Encoding]::ASCII.GetString((Invoke-GitBytes @('rev-parse', $Rev)))).Trim()
$map = [ordered]@{}
$fail = 0
# One `git cat-file --batch` process for every file (one git process per file took
# ~40 s for -All). git flushes each object, so we write one request and read its answer in turn.
$proc = New-Object System.Diagnostics.Process
$psi = $proc.StartInfo
$psi.FileName = 'git'
$psi.Arguments = 'cat-file --batch'
$psi.WorkingDirectory = $Repo
$psi.UseShellExecute = $false
$psi.RedirectStandardInput = $true
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $false
[void]$proc.Start()
$stdin = $proc.StandardInput.BaseStream
$stdout = $proc.StandardOutput.BaseStream
$utf8 = New-Object System.Text.UTF8Encoding($false)
foreach ($rel in $Paths) {
    $req = $utf8.GetBytes($Rev + ':' + $rel + "`n")
    $stdin.Write($req, 0, $req.Length)
    $stdin.Flush()
    $hb = New-Object System.IO.MemoryStream
    while ($true) {
        $c = $stdout.ReadByte()
        if ($c -lt 0 -or $c -eq 10) { break }
        $hb.WriteByte([byte]$c)
    }
    $header = $utf8.GetString($hb.ToArray())
    $parts = $header.Split(' ')
    if ($parts.Count -eq 3 -and $parts[2] -match '^\d+$') {
        $size = [int]$parts[2]
        $bytes = New-Object byte[] $size
        $got = 0
        while ($got -lt $size) {
            $n = $stdout.Read($bytes, $got, $size - $got)
            if ($n -le 0) { break }
            $got += $n
        }
        [void]$stdout.ReadByte()   # the LF after each object
        if ($parts[1] -ne 'blob') {
            $fail++
            Write-Output ("ERROR {0} not a blob ({1})" -f $rel, $parts[1])
            continue
        }
        $h = Get-Fnv32 $bytes
        $map[$rel] = $h
        Write-Output ("REV {0} {1} ({2} bytes)" -f $rel, $h, $bytes.Length)
    } else {
        $fail++
        Write-Output ("ERROR {0} {1}" -f $rel, $header)
    }
}
$stdin.Close()
$proc.WaitForExit()
if ($Json -ne '') {
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append("{`n `"rev`": `"$sha`",`n `"files`": {")
    $i = 0
    foreach ($k in $map.Keys) {
        $sep = $(if ($i -gt 0) { ',' } else { '' })
        [void]$sb.Append("$sep`n  `"$k`": `"$($map[$k])`"")
        $i++
    }
    [void]$sb.Append("`n }`n}`n")
    $jsonPath = $(if ([IO.Path]::IsPathRooted($Json)) { $Json } else { Join-Path (Get-Location) $Json })
    [IO.File]::WriteAllText($jsonPath,$sb.ToString(), (New-Object System.Text.UTF8Encoding($false)))
}
Write-Output ("HASH_FNV {0} files at {1} {2}" -f $map.Count, $sha.Substring(0, 7), $(if ($fail -eq 0) { 'PASS' } else { "FAIL ($fail errors)" }))
if ($fail -ne 0) { exit 1 }
