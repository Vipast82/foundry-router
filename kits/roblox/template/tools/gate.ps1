<#
gate.ps1 - the one-command gate runner (host side).

Runs the mechanical closeout gates for one sprint, in order, and appends
every step's RAW output under "=== GATE <step> ===" to
docs/progress/<ID>_EVIDENCE_RAW.log (append, never overwrite). Nothing is
summarised by the model: raw command output + one PASS/FAIL verdict line per
step (the step body owns the verdict line; it must be the body's last
non-empty line, starting with "PASS" or "FAIL").

ASCII-only source (Windows PowerShell 5.1 reads a BOM-less script as ANSI, which garbled every
non-ASCII character); text files are read as UTF-8 explicitly. Runs under pwsh 7 (preferred) and
stays PowerShell 5.1-safe (no ??, no ternary, no &&). Context: AGENT_RULES.md (testing,
evidence, boot gate and tier rules).

Usage (repo root):
  pwsh -File tools/gate.ps1 -Sprint SAMPLE-1 `
       -Files src/server/Services/SampleService.lua `
       -Suites SampleService -Regression none -Tier A
  # The NEXT step prints the exact MCP calls the session makes next. After the
  # Studio side, the session writes the raw Studio lines to
  # docs/progress/<ID>_studio_lines.txt and finishes:
  pwsh -File tools/gate.ps1 -Sprint SAMPLE-1 -Files src/server/Services/SampleService.lua `
       -Tier A -Finish -StudioFile docs/progress/SAMPLE-1_studio_lines.txt

Parameters:
  -Sprint <ID>        sprint id (names the evidence log + gate_expect jsons + verdicts json)
  -Files <p1,p2,...>  files under test: must be committed and clean (AGENT_RULES.md 13)
  -Suites <ids>       suite ids from tests/RegressionIndex.lua (validated: -Suites and any
                      -Files tests/<id>_check.lua or tests/checks/<id>_check.lua must have
                      an index row; file = "checks/<name>" rows are mounted by the tests/checks/
                      folder mount)
  -Regression <v>     none | subset:<name> | full | a comma list of suite ids - the NEXT
                      step builds its call list from the index
  -Tier A|B|C         evidence tier (AGENT_RULES.md); C adds the NO-CODE step and is the
                      only tier that may finish without -StudioFile
  -Finish             append the summary block (host verdicts + the Studio
                      lines pasted verbatim) and print GATE <ID> PASS|FAIL
  -StudioFile <path>  with -Finish: the raw Studio lines to paste verbatim
  -Note <text>        label a gate run in the log (e.g. a seeded negative
                      control run) - log only, never committed state

Freshness: the host steps stamp <ID>_gate_verdicts.json (headSha) with the full
HEAD; -Finish refuses a verdict file from another HEAD, refuses a Tier A/B run without
-StudioFile, and requires both boot-gate PASS lines plus at least one SUITE / GATE suite
/ GATE regression verdict line inside the Studio file.
Gate results by content: a verdict file stamped with an earlier commit is
still accepted when EVERY file changed between that commit and HEAD (git diff --name-only
--no-renames <stamp> HEAD) is under docs/progress/, docs/memory/ or .plan/ - the evidence
log, memory notes and plan files a session commits after the host half. -Finish then logs
and prints
  PASS: GATE HEAD <head12> (verdicts at <stamp12>; only evidence/memory/plan files changed: <N>)
so the gate is bound to the HEAD it finished on. Any other changed file (src/, tests/, tools/,
default.project.json, ...) or an unknown stamp is still refused as stale.

Studio-lines convention (so -Finish can machine-read the pasted block):
  - a line starting with "FAIL: GATE" at column 0 is a gate failure (a step
    verdict owned by the gate runner);
  - designed/seeded FAIL lines (suite output, e.g. "FAIL: SampleService c4 ..." from a
    negative-control run) are EVIDENCE, not gate failures; the step's own
    "PASS/FAIL: GATE ..." verdict line decides the gate.
#>
param(
    [Parameter(Mandatory = $true)][string]$Sprint,
    [Parameter(Mandatory = $true)][string[]]$Files,
    [string[]]$Suites = @(),
    [string]$Regression = 'none',
    [ValidateSet('A', 'B', 'C')][string]$Tier = 'A',
    [switch]$Finish,
    [string]$StudioFile = '',
    [string]$Note = ''
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$log = Join-Path $root "docs/progress/${Sprint}_EVIDENCE_RAW.log"
$verdictPath = Join-Path $root "docs/progress/${Sprint}_gate_verdicts.json"
Set-Location $root

# -Files may arrive as one comma-joined string (`pwsh -File` does not split
# [string[]] params the way a session call does); normalise to a flat array.
$Files = @($Files | ForEach-Object { [string[]](($_ -split ',')) } | Where-Object { $_ -ne '' } | ForEach-Object { $_.Trim() })
$Suites = @($Suites | ForEach-Object { [string[]](($_ -split ',')) } | Where-Object { $_ -ne '' } | ForEach-Object { $_.Trim() })

# problems found while resolving the index / selection (never printed as suite ids)
$script:gateProblems = @()
$script:gateRows = $null
$script:gateSelected = $null
$script:gateHead = ''
$script:verdicts = @{}

# The evidence log is a LF, BOM-less UTF-8 file (tools/guard/eol.py checks it);
# Add-Content -Encoding utf8 rewrote it as CRLF + BOM and tripped the EOL gate.
function Write-Log([string]$Line) {
    [IO.File]::AppendAllText($log, $Line + "`n", (New-Object System.Text.UTF8Encoding($false)))
}

function Save-Verdicts {
    $obj = [ordered]@{
        headSha = $script:gateHead
        sprint = $Sprint
        tier = $Tier
    }
    foreach ($k in ($script:verdicts.Keys | Sort-Object)) {
        $obj[$k] = [bool]$script:verdicts[$k]
    }
    # ConvertTo-Json emits CRLF; the verdicts file is tracked under
    # `* text=auto eol=lf`, so a CRLF working copy made the crlf row
    # false-FAIL on git's renormalization warning. Write it LF.
    $json = ($obj | ConvertTo-Json -Depth 3) -replace "`r`n", "`n"
    [IO.File]::WriteAllText($verdictPath, $json, (New-Object System.Text.UTF8Encoding($false)))
}

# One gate step: header, raw output, verdict from the body's last non-empty
# line. The verdict persists to <ID>_gate_verdicts.json so a separate
# -Finish invocation can summarise it.
function Invoke-GateStep([string]$Name, [scriptblock]$Body) {
    Write-Log "=== GATE $Name ==="
    $out = @()
    foreach ($item in (& $Body 2>&1)) {
        $s = $item.ToString()
        $out += , $s
        Write-Log $s
    }
    $verdict = $null
    for ($i = $out.Count - 1; $i -ge 0; $i--) {
        if ($out[$i].Trim() -ne '') {
            $verdict = $out[$i]
            break
        }
    }
    if ($verdict -ne $null -and $verdict -match '^PASS') {
        $script:verdicts[$Name] = $true
    } else {
        $script:verdicts[$Name] = $false
    }
    Save-Verdicts
    $out
}

# Names of the steps whose verdict is false so far (a failed step starts no Lune).
function Get-FailedSteps {
    @($script:verdicts.Keys | Where-Object { $script:verdicts[$_] -ne $true } | Sort-Object)
}

function Invoke-Git([string[]]$GitArgs) {
    $o = @()
    foreach ($item in (git @GitArgs 2>&1)) {
        $o += , $item.ToString()
    }
    $o
}

# The index rows hold plain Lua strings; Split-LuaStrings reads them by scanning
# quotes (a step string may contain () and escaped quotes, so a word-only regex
# silently drops it).
function Split-LuaStrings([string]$Text) {
    $out = @()
    $i = 0
    while ($i -lt $Text.Length) {
        if ($Text[$i] -eq [char]34) {
            $i += 1
            $s = ''
            while ($i -lt $Text.Length) {
                $c = $Text[$i]
                if ($c -eq [char]92) {
                    if ($i + 1 -lt $Text.Length) { $s += $Text[$i + 1] }
                    $i += 2
                    continue
                }
                if ($c -eq [char]34) { break }
                $s += $c
                $i += 1
            }
            $out += , $s
        }
        $i += 1
    }
    $out
}

# The RegressionIndex file is the single source of truth for WHICH
# suites a gate run covers (which ones, on which VM, with which pinned expectPass).
# The numbered CALL plan itself is still generated IN STUDIO by GateRunner.run
# (it holds the live mounts); gate.ps1 never re-derives payloads.
function Get-GateIndex([string]$IndexPath) {
    if (-not (Test-Path $IndexPath)) {
        $script:gateProblems += 'FAIL: GATE index - tests/RegressionIndex.lua not found'
        return
    }
    $rows = @()
    $cur = $null
    $depth = 0
    $inSteps = $false
    foreach ($line in (Get-Content -LiteralPath $IndexPath -Encoding UTF8)) {
        $t = $line.Trim()
        if ($cur -eq $null) {
            if ($t -match '^\{[ ]*$') { $cur = [ordered]@{ steps = @() }; $depth = 1; $inSteps = $false }
            continue
        }
        $opens = ([regex]::Matches($t, '\{')).Count
        $closes = ([regex]::Matches($t, '\}')).Count
        if ($inSteps) {
            if ($t.StartsWith([string][char]34)) { foreach ($s in (Split-LuaStrings $t)) { $cur.steps += $s } }
            $depth += $opens - $closes
            if ($depth -le 1) { $inSteps = $false }
            continue
        }
        if ($t -match '^id = "([^"]+)"') { $cur.id = $matches[1]; continue }
        if ($t -match '^file = "([^"]+)"') { $cur.file = $matches[1]; continue }
        if ($t -match '^vm = "([^"]+)"') { $cur.vm = $matches[1]; continue }
        if ($t -match '^loader = "([^"]+)"') { $cur.loader = $matches[1]; continue }
        if ($t -match '^steps = \{ (.*) \},?[ ]*$') {
            foreach ($s in (Split-LuaStrings $matches[1])) { $cur.steps += $s }
            continue
        }
        if ($t -match '^steps = \{') { $inSteps = $true; $depth += $opens - $closes; continue }
        if ($t -match '^expectPass = (nil|[0-9]+)') { $cur.expectPass = $matches[1]; continue }
        if ($t -match '^designedFails = ([0-9]+)') { $cur.designedFails = [int]$matches[1]; continue }
        if ($t -match '^mounts = \{') { $depth += $opens - $closes; continue }
        $depth += $opens - $closes
        if ($depth -le 0) {
            if ($cur.Contains('id') -and $cur.Contains('file')) { $rows += [pscustomobject]$cur }
            $cur = $null
        }
    }
    Write-Output $rows
}

# The PASS lines a check file says it prints: M.EXPECTS = { "...", one per line }. $null = no list.
function Get-GateExpects([string]$CheckPath) {
    if (-not (Test-Path -LiteralPath $CheckPath)) { return $null }
    $names = @()
    $in = $false
    foreach ($line in (Get-Content -LiteralPath $CheckPath -Encoding UTF8)) {
        $t = $line.Trim()
        if (-not $in) {
            if ($t -cnotmatch '^(?:\w+\.|local\s+)?EXPECTS\s*=\s*\{(.*)$') { continue }
            $in = $true
            $t = $matches[1].Trim()
        }
        # only strings and commas count, so a quote in a comment is no name
        while ($t -match '^(?:"((?:[^"\\]|\\.)*)"|''((?:[^''\\]|\\.)*)'')\s*[,;]?\s*(.*)$') {
            $names += ([string]$matches[1] + [string]$matches[2])
            $t = [string]$matches[3]
        }
        if ($t.StartsWith('}')) { return , $names }
    }
    return $null
}

# -Regression values: none | subset:<name> | full | a comma/space list of suite ids
# (the same selection grammar GateRunner.run accepts). Problems go to $script:gateProblems
# so a failed selection can never be mistaken for a suite list.
function Get-GateSelection([string]$Regression, $Rows, [string]$IndexPath) {
    if ($Regression -eq 'none') { return @() }
    # a row that has never had a green run (expectPass = nil) stays OUT of full.
    if ($Regression -eq 'full') { return @($Rows | Where-Object { ([string]$_.expectPass) -ne 'nil' }) }
    $byId = @{}
    foreach ($r in $Rows) { $byId[$r.id] = $r }
    if ($Regression -match '^subset:(.+)$') {
        $name = $matches[1]
        $start = -1
        $all = @(Get-Content -LiteralPath $IndexPath -Encoding UTF8)
        for ($k = 0; $k -lt $all.Count; $k++) { if ($all[$k].Trim() -match ('^' + [regex]::Escape($name) + ' = \{')) { $start = $k; break } }
        if ($start -lt 0) { $script:gateProblems += "FAIL: GATE selection - unknown subset '$name' in tests/RegressionIndex.lua"; return @() }
        # A subset body may be written inline (economy = { "S10", ... }) or one id per
        # line (ui = { ... }), so the ids are read with the same Lua-string scanner the
        # entries use, starting at the opening line itself.
        $ids = @()
        for ($k = $start; $k -lt $all.Count; $k++) {
            $t = $all[$k].Trim()
            if ($k -gt $start -and $t -match '^\},?[ ]*$') { break }
            foreach ($m in (Split-LuaStrings $t)) { $ids += $m }
            if ($k -eq $start -and $t -match '\},?[ ]*$') { break }
        }
        $out = @()
        foreach ($id in $ids) {
            if ($byId.ContainsKey($id)) { $out += $byId[$id] }
            else { $script:gateProblems += "FAIL: GATE selection - subset '$name' names '$id', which has no index row" }
        }
        return $out
    }
    $out = @()
    foreach ($id in ($Regression -split '[, ]+' | Where-Object { $_ -ne '' })) {
        if ($byId.ContainsKey($id)) { $out += $byId[$id] }
        else { $script:gateProblems += "FAIL: GATE selection - '$id' has no index row (every gate run must be indexed)" }
    }
    return $out
}


if (-not $Finish) {
    if ($Note -ne '') { Write-Log "GATE RUN NOTE: $Note" }
    Write-Log "GATE RUN sprint=$Sprint tier=$Tier regression=$Regression suites=[$($Suites -join ',')] files=[$($Files -join ',')]"

    Invoke-GateStep 'HEAD' {
        $head = (Invoke-Git @('rev-parse', '--short', 'HEAD') -join '')
        $headFull = (Invoke-Git @('rev-parse', 'HEAD') -join '')
        $abbrev = (Invoke-Git @('config', '--get', 'core.abbrev') -join '')
        $head
        # The verdict file is stamped with the full HEAD; the short form only has to be a
        # valid abbreviation of it (core.abbrev may make it longer than 7 chars).
        if ($head -match '^[0-9a-f]{7,40}$' -and $headFull.StartsWith($head)) {
            $script:gateHead = $headFull
            "INFO: HEAD $head full=$headFull core.abbrev=$abbrev"
            "PASS: GATE HEAD $head"
        } else {
            'FAIL: GATE HEAD - git rev-parse failed or the abbreviation is not a prefix of HEAD'
        }
    }

    # The files under test are committed (no working-tree changes).
    Invoke-GateStep 'clean tree' {
        $gitArgs = @('status', '--porcelain', '--') + $Files
        $d = @(Invoke-Git $gitArgs | Where-Object { $_ -ne '' })
        if ($d.Count -gt 0) {
            $d
            'FAIL: GATE clean tree - files under test not committed (AGENT_RULES.md 13)'
        } else {
            'PASS: GATE clean tree'
        }
    }


    # The index and the -Regression selection are resolved ONCE and cached, so a bad
    # selection fails once (index suites and NEXT read the same rows).
    Invoke-GateStep 'index suites' {
        $indexPath = Join-Path $root 'tests/RegressionIndex.lua'
        $rows = @(Get-GateIndex $indexPath)
        $selected = @(Get-GateSelection $Regression $rows $indexPath)
        $script:gateRows = $rows
        $script:gateSelected = $selected
        $problems = @($script:gateProblems)
        $ids = @{}
        foreach ($r in $rows) { $ids[$r.id] = $true }
        $selectedIds = @{}
        foreach ($r in $selected) { $selectedIds[$r.id] = $true }
        $debt = @()
        $declared = @(Select-String -LiteralPath $indexPath -Pattern '^\s+id = "').Count
        # local declaredLists = true: expectPass is the length of the check's own EXPECTS list
        $lists = [bool](Select-String -LiteralPath $indexPath -Pattern '^local declaredLists = true' -Quiet)
        foreach ($f in $Files) {
            # a new check file may live in the tests/checks/ folder mount (tests/checks/<Name>_check.lua)
            if ($f -match '^tests/(?:checks/)?([A-Za-z0-9_]+)_check\.lua$') {
                $stem = $matches[1]
                if (-not $ids.ContainsKey($stem)) { $problems += "FAIL: GATE index suites - $f has no RegressionIndex row (indexed = it has an id row)" }
            }
        }
        foreach ($s in $Suites) {
            $s = $s.Trim()
            if ($s -eq '') { $problems += 'FAIL: GATE index suites - -Suites has an empty entry'; continue }
            if (-not $ids.ContainsKey($s)) { $problems += "FAIL: GATE index suites - -Suites $s has no index row" }
        }
        foreach ($r in $rows) {
            if (-not $r.file) { $problems += "FAIL: GATE index suites - row $($r.id) has no file field" }
            if (-not $r.vm) { $problems += "FAIL: GATE index suites - row $($r.id) has no vm field" }
            if ($r.steps.Count -eq 0) { $problems += "FAIL: GATE index suites - row $($r.id) has no steps" }
            if (-not $r.PSObject.Properties['expectPass']) { $problems += "FAIL: GATE index suites - row $($r.id) has no expectPass field" }
            elseif ($r.expectPass -eq 'nil') { $problems += "INFO: GATE index suites - $($r.id) expectPass UNPINNED (out of full until its first green run)" }
            $testFile = Join-Path $root ('tests/' + $r.file + '.lua')
            if ($lists -and $selectedIds.ContainsKey($r.id) -and (Test-Path -LiteralPath $testFile)) {
                $names = Get-GateExpects $testFile
                if ($null -eq $names) { $problems += "FAIL: GATE index suites - $($r.id): tests/$($r.file).lua has no EXPECTS list of the PASS lines it prints" }
                elseif (@($names | Select-Object -Unique).Count -ne $names.Count) { $problems += "FAIL: GATE index suites - $($r.id): EXPECTS in tests/$($r.file).lua names a line twice" }
                elseif ([string]$r.expectPass -ne 'nil' -and [int]$r.expectPass -ne $names.Count) { $problems += "FAIL: GATE index suites - $($r.id): expectPass is $($r.expectPass), but EXPECTS in tests/$($r.file).lua names $($names.Count) lines" }
            }
            # A row this run actually selects must exist and be mountable (FAIL). A row it
            # does not select is reported as debt (INFO + the MOUNT-DEBT line); the debt blocks
            # only the runs that select them.
            $isSel = $selectedIds.ContainsKey($r.id)
            $lvl = $(if ($isSel) { 'FAIL: GATE index suites -' } else { 'INFO: GATE index suites -' })
            if (-not (Test-Path $testFile)) {
                $problems += ($lvl + ' ' + $r.id + ': tests/' + $r.file + '.lua is not in the repo (mounted = the file exists and Rojo mounts it)')
                if (-not $isSel) { $debt += $r.id }
            }
            if ($r.loader -eq 'mounted' -and ([string]$r.file).StartsWith('checks/')) {
                # file = "checks/<name>": mounted by the tests/checks/ FOLDER mount (GateRunner resolves
                # it under ServerScriptService.Checks / StarterPlayerScripts.Checks), no per-file mount
                $folderMount = (Select-String -LiteralPath (Join-Path $root 'default.project.json') -Pattern '"tests/checks/?"' -Quiet)
                if (-not $folderMount) {
                    $problems += ($lvl + ' ' + $r.id + ': file=' + $r.file + ' needs the tests/checks/ folder mount, which default.project.json does not have')
                    if (-not $isSel) { $debt += $r.id }
                }
            } elseif ($r.loader -eq 'mounted') {
                $mountedInProject = (Select-String -LiteralPath (Join-Path $root 'default.project.json') -Pattern ([regex]::Escape('tests/' + $r.file + '.lua')) -Quiet)
                $runnerKey = '["tests/' + $r.file + '.lua"]'
                $mountedInRunner = (Select-String -LiteralPath (Join-Path $root 'tests/GateData.lua') -Pattern ([regex]::Escape($runnerKey)) -Quiet)
                if (-not $mountedInProject -and -not $mountedInRunner) {
                    $problems += ($lvl + ' ' + $r.id + ': loader=mounted but tests/' + $r.file + '.lua is mounted in neither default.project.json nor GateData.MOUNTED_TESTS')
                    if (-not $isSel) { $debt += $r.id }
                }
            }
        }
        if ($selected.Count -eq 0 -and $Regression -ne 'none') { $problems += 'FAIL: GATE index suites - the -Regression selection resolved to no suites' }
        $unpinned = @($selected | Where-Object { $_.expectPass -eq 'nil' })
        foreach ($u in $unpinned) { $problems += "FAIL: GATE index suites - $($u.id) is selected but unpinned (a gate run gates on a pinned expectPass)" }
        "INDEX rows=$($rows.Count) declared=$declared selected=$($selected.Count) fullPinned=$(($rows | Where-Object { ([string]$_.expectPass) -ne 'nil' }).Count) suites=[$($Suites -join ',')]"
        if ($declared -ne $rows.Count) { $problems += "FAIL: GATE index suites - the parser read $($rows.Count) rows but tests/RegressionIndex.lua declares $declared (index drift)" }
        if ($debt.Count -gt 0) { "INFO: GATE index suites - MOUNT-DEBT $($debt.Count) indexed row(s) not mountable yet : $(($debt | Sort-Object) -join ' ')" }
        foreach ($p in $problems) { $p }
        $bad = @($problems | Where-Object { $_ -like 'FAIL:*' })
        if ($bad.Count -eq 0) { 'PASS: GATE index suites' } else { 'FAIL: GATE index suites - see the lines above' }
    }

    # CRLF trap (AGENT_RULES.md): an EOL-only churn must not masquerade as a
    # content diff. The two stat outputs must be identical.
    Invoke-GateStep 'crlf' {
        $a = (Invoke-Git @('diff', '--stat')) -join "`n"
        $b = (Invoke-Git @('diff', '--stat', '--ignore-cr-at-eol')) -join "`n"
        if ($a -eq $b) {
            'PASS: GATE crlf'
        } else {
            'diff --stat:'
            $a
            'diff --stat --ignore-cr-at-eol:'
            $b
            'FAIL: GATE crlf - CRLF-only churn in the working tree'
        }
    }

    # Hash the git blobs of the files under test + the full tracked
    # src/+tests/ map (the Studio side reads both; GateRunner skips
    # unmounted paths itself).
    Invoke-GateStep 'hash expect' {
        $expectPath = "docs/progress/${Sprint}_gate_expect.json"
        $fullPath = "docs/progress/${Sprint}_gate_expect_full.json"
        $pathsArgs = @{ Rev = 'HEAD'; Paths = $Files; Json = $expectPath }
        $allArgs = @{ Rev = 'HEAD'; All = $true; Json = $fullPath }
        $r1 = @(& "$root/tools/hash_fnv.ps1" @pathsArgs 2>&1 | ForEach-Object { $_.ToString() })
        $r1
        $r2 = @(& "$root/tools/hash_fnv.ps1" @allArgs 2>&1 | ForEach-Object { $_.ToString() })
        # the full map is ~190 REV lines; the JSON is the canonical copy -
        # keep only the summary/error lines in the log
        $r2 | Where-Object { $_ -match '^(HASH_FNV|ERROR)' }
        $n1 = $null
        foreach ($l in $r1) { if ($l -match '^HASH_FNV (\d+) files at [0-9a-f]+ PASS$') { $n1 = $Matches[1] } }
        $n2 = $null
        foreach ($l in $r2) { if ($l -match '^HASH_FNV (\d+) files at [0-9a-f]+ PASS$') { $n2 = $Matches[1] } }
        if ($n1 -ne $null -and $n2 -ne $null) {
            "PASS: GATE hash expect written ($n1 files) - full map $n2 files at ${Sprint}_gate_expect_full.json"
        } else {
            'FAIL: GATE hash expect - hash_fnv.ps1 did not report PASS for both maps'
        }
    }

    # Tier C: no change under src/ or tests/ since the previous commit.
    if ($Tier -eq 'C') {
        Invoke-GateStep 'no code' {
            $d = Invoke-Git @('diff', '--stat', 'HEAD~1', '--', 'src', 'tests')
            if ($d.Count -gt 0) {
                $d
                'FAIL: GATE no code - src/tests changed since the previous commit (tier C)'
            } else {
                'PASS: GATE no code'
            }
        }
    }

    # AGENT_RULES.md: pure-module specs before any Studio run. The suite and its negative control
    # start together (two lune processes) with --quiet; the COMPLETE default output of each goes to
    # tmp/guard/lune/<head12>-<specs|negative>.log (gitignored) and the evidence log only gets the
    # problem lines, the final LUNE / NEGATIVE CONTROL line and that path. While the suite runs, its
    # 'LUNE PROGRESS <done>/<total> pass=<p> fail=<f>' lines go to the console (Write-Host), never to
    # the evidence log. With the per-spec cache a current run takes seconds, so there is no skip flag.
    $script:luneRuns = @{}
    # A failed earlier step (HEAD, clean tree, index suites, crlf, hash expect, no code) starts no
    # Lune process: -Finish and the coordinator refuse the run anyway. The two Lune steps then print one
    # SKIP line each (not PASS, so their verdict is false). INFO lines never count: only verdicts do.
    # The specs run passes --bail (stop scheduling after the first failing spec file).
    $script:skipLune = @(Get-FailedSteps)
    $luneCmd = Get-Command lune -ErrorAction SilentlyContinue
    if ($null -ne $luneCmd -and $script:skipLune.Count -eq 0) {
        $h12 = $(if ($script:gateHead.Length -ge 12) { $script:gateHead.Substring(0, 12) } else { 'nohead' })
        $luneDir = Join-Path $root 'tmp/guard/lune'
        [void](New-Item -ItemType Directory -Force -Path $luneDir)
        foreach ($mode in @('specs', 'negative')) {
            $rel = "tmp/guard/lune/$h12-$mode.log"
            $outF = Join-Path $luneDir "$h12-$mode.out"
            $errF = Join-Path $luneDir "$h12-$mode.err"
            foreach ($f in @((Join-Path $root $rel), $outF, $errF)) { if (Test-Path $f) { Remove-Item -LiteralPath $f -Force } }
            $argv = @('run', 'tests/lune/run.luau', '--')
            if ($mode -eq 'negative') { $argv += '--negative' }
            if ($mode -eq 'specs') { $argv += '--bail' }
            $argv += @('--quiet', "--log=$rel")
            $p = Start-Process -FilePath $luneCmd.Source -ArgumentList $argv -WorkingDirectory $root -NoNewWindow -PassThru `
                -RedirectStandardOutput $outF -RedirectStandardError $errF
            [void]$p.Handle # keeps ExitCode readable after exit (Start-Process -PassThru quirk)
            $script:luneRuns[$mode] = @{ proc = $p; log = $rel; out = $outF; err = $errF }
        }
    }

    # Wait for one lune run; returns its evidence lines (problem lines + summary + LOG path).
    function Get-LuneEvidence([string]$Mode, [string]$SummaryPattern, [bool]$ShowProgress) {
        $run = $script:luneRuns[$Mode]
        $seen = 0
        while ($true) {
            $done = $run.proc.HasExited
            if ($ShowProgress -and (Test-Path $run.out)) {
                $cur = @(Get-Content -LiteralPath $run.out -Encoding UTF8 -ErrorAction SilentlyContinue)
                for ($i = $seen; $i -lt $cur.Count; $i++) {
                    if ($cur[$i] -match '^LUNE PROGRESS ') { Write-Host $cur[$i] }
                }
                $seen = $cur.Count
            }
            if ($done) { break }
            Start-Sleep -Milliseconds 500
        }
        $run.proc.WaitForExit()
        $o = @()
        if (Test-Path $run.out) { $o = @(Get-Content -LiteralPath $run.out -Encoding UTF8) }
        $o = @($o | Where-Object { $_ -notmatch '^LUNE PROGRESS ' -and $_.Trim() -ne '' })
        $o
        $hasSummary = @($o | Where-Object { $_ -match $SummaryPattern }).Count -gt 0
        if (-not $hasSummary -and (Test-Path $run.err)) {
            # no final line: the runner itself failed - its stderr is the only diagnosis
            Get-Content -LiteralPath $run.err -Encoding UTF8 | Select-Object -Last 40
        }
        "LUNE LOG: $($run.log) (complete output; exit $($run.proc.ExitCode))"
    }

    Invoke-GateStep 'lune' {
        if ($script:skipLune.Count -gt 0) {
            "SKIP: GATE lune - not run: an earlier step failed ($($script:skipLune -join ', '))"
        } elseif ($null -eq $luneCmd) {
            'FAIL: GATE lune - lune not on PATH; run rokit install'
        } else {
            $o = @(Get-LuneEvidence 'specs' '^LUNE \d+/\d+ (PASS|FAIL)' $true)
            $o
            # the runner's own line is the last one of that form (a spec can print one too), and
            # a run that then failed is not a pass
            $last = [string](@($o | Where-Object { $_ -match '^LUNE \d+/\d+ (PASS|FAIL)' }) | Select-Object -Last 1)
            $pass = $last -match '^LUNE \d+/\d+ PASS' -and $script:luneRuns['specs'].proc.ExitCode -eq 0
            if ($pass) { 'PASS: GATE lune' } else { 'FAIL: GATE lune - see the LUNE line above' }
        }
    }

    Invoke-GateStep 'lune negative control' {
        if ($script:skipLune.Count -gt 0) {
            "SKIP: GATE lune negative control - not run: an earlier step failed ($($script:skipLune -join ', '))"
        } elseif ($null -eq $luneCmd) {
            'FAIL: GATE lune negative control - lune not on PATH; run rokit install'
        } else {
            $o = @(Get-LuneEvidence 'negative' '^NEGATIVE CONTROL (PASS|FAIL)' $false)
            $o
            $last = [string](@($o | Where-Object { $_ -match '^NEGATIVE CONTROL (PASS|FAIL)' }) | Select-Object -Last 1)
            $pass = $last -match '^NEGATIVE CONTROL PASS' -and $script:luneRuns['negative'].proc.ExitCode -eq 0
            if ($pass) { 'PASS: GATE lune negative control' } else { 'FAIL: GATE lune negative control - see the output above' }
        }
    }

    # The exact MCP calls the session makes next - printed, not improvised.
    # The call list is BUILT FROM tests/RegressionIndex.lua (subset:<name> |
    # full | a suite-id list). The numbered CALL plan itself is printed IN STUDIO by
    # GateRunner.run, which holds the live mounts - the host side never re-derives it.
    Invoke-GateStep 'NEXT' {
        $rows = @($script:gateRows)
        $selected = @($script:gateSelected)
        $selFail = @($script:gateProblems | Where-Object { $_ -like 'FAIL:*' })
        if ($selFail.Count -gt 0) {
            $selFail
            'FAIL: GATE NEXT - the -Regression selection did not resolve from tests/RegressionIndex.lua (see the lines above)'
            return
        }
        $gateLines = @(
            'BOOT GATE FIRST - execute in the play session own VMs, before any suite CALL:',
            '  1. robloxstudio-mcp eval_server_runtime: return (require(game:GetService("ServerScriptService"):WaitForChild("GateRunner")).boot())',
            '  2. robloxstudio-mcp eval_client_runtime: return (require(game:GetService("StarterPlayer"):WaitForChild("StarterPlayerScripts"):WaitForChild("GateRunner")).boot())',
            '  rules: a FAIL: GATE boot line sinks the whole run; an execute_luau peer can only ever print BOOT_STATE, never a boot PASS; expect PASS: BOOT counts == EXPECTED_BOOT on both sides.',
            '  a solo playtest must be running first (robloxstudio-mcp solo_playtest start mode=play) whenever a selected row has vm=server or vm=client.',
            ('GATE RULES: execute every CALL the plan prints, in order, via the tool named on it; capture every raw result; obey the NOTE lines (tightBefore windows back-to-back in one tool response; DYNARG values pasted from the marked earlier CALL); an offstudio row stays SKIP (host output is SKIP evidence, never a PASS); write the raw CALL lines to docs/progress/' + $Sprint + '_studio_lines.txt.'),
            'FINISH (no -ExecutionPolicy Bypass: an agent safety check refuses that form):',
            ('  pwsh -File tools/gate.ps1 -Sprint ' + $Sprint + ' -Files ' + ($Files -join ',') + ' -Suites ' + ($Suites -join ',') + ' -Regression ' + $Regression + ' -Tier ' + $Tier + ' -Finish -StudioFile docs/progress/' + $Sprint + '_studio_lines.txt'),
            'SCRIPTED ALTERNATIVE (when the prompt says SCRIPTED STUDIO GATE, docs/rules/SESSION_CORE.md): make none of the calls above and no -Finish; end the turn with this block and the coordinator runs host half -> every CALL (studio_gate calls, it takes studio.lock) -> -Finish at your HEAD, then sends only the failing rows:',
            ('  ```STUDIO_GATE {"suites": "' + ($Suites -join ',') + '", "regression": "' + $Regression + '", "tier": "' + $Tier + '", "rerun": "failed"} ```')
        )
        $sel = $Regression
        if ($sel -match '^subset:(.+)$') { $sel = $matches[1] }
        $planLines = @()
        $unpinned = @()
        $dyn = @()
        $bridge = @()
        $vms = @{}
        $callNo = 2
        foreach ($r in $selected) {
            $vms[$r.vm] = $true
            if ($r.expectPass -eq 'nil') { $unpinned = @($unpinned) + $r }
            if ($r.loader -eq 'bridge' -or ($r.steps.Count -eq 1 -and $r.steps[0] -eq 'main')) { $bridge += $r.id }
            foreach ($st in $r.steps) {
                $callNo += 1
                if ($st -eq 'main') {
                    $planLines += ('  CALL ' + $callNo + ' [vm=' + $r.vm + '] MANUAL (whole-file runbook) :: run tests/' + $r.file + '.lua per its header in a fresh ' + $r.vm.ToUpper() + ' VM; capture every raw PASS:/FAIL: line as CALL ' + $callNo)
                } elseif ($st -match '<') {
                    $dyn += ('  CALL ' + $callNo + ' [vm=' + $r.vm + '] DYNARG (' + $r.id + '.' + $st + ') :: paste the <token> value from the marked earlier CALL output, then execute')
                } else {
                    $planLines += ('  CALL ' + $callNo + ' [vm=' + $r.vm + '] :: ' + $r.id + '.' + $st + ' via ' + $r.vm + ' VM')
                }
            }
        }
        $planCall = '  R1. Roblox_Studio execute_luau (datamodel Edit): return (require(game:GetService("ServerScriptService"):WaitForChild("GateRunner")).run("' + $sel + '")) - this is the authoritative numbered CALL plan (CALL 1-2 are the boot gates); execute each printed CALL in order via the tool named on it'
        $planTally = '  R3. Roblox_Studio execute_luau (datamodel Edit): (require(game:GetService("ServerScriptService"):WaitForChild("GateRunner")).tally("' + $sel + '", {[<callNumber>] = "<raw lines of that CALL>", ...})) - SUITE lines, one PASS:/FAIL:/SKIP: GATE suite line per suite, and the GATE regression line; all of them go into the -StudioFile'
        $out = @()
        $out += 'The exact calls this sprint makes next (nothing improvised; the suite list comes from tests/RegressionIndex.lua):'
        $out += $gateLines
        if ($Regression -ne 'none') {
            $out += ('REGRESSION ' + $Regression + ' - ' + $selected.Count + ' suite(s) resolved from the index (rows=' + $rows.Count + '):')
            foreach ($r in $selected) {
                $out += ('  SUITE ' + $r.id + ' file=tests/' + $r.file + '.lua vm=' + $r.vm + ' steps=' + $r.steps.Count + ' expectPass=' + $r.expectPass + ' designedFails=' + $r.designedFails + ' loader=' + $r.loader)
            }
            if ($planLines.Count -gt 0 -or $dyn.Count -gt 0) {
                $out += ('  host preview of the same plan (' + $callNo + ' calls incl. the boot gates; GateRunner.run in STUDIO is authoritative):')
                $out += $planLines
                $out += $dyn
            }
            if ($bridge.Count -gt 0) { $out += ('  bridge/whole-file rows (run per their header runbook): ' + ($bridge -join ', ')) }
            $out += $planCall
            $out += $planTally
            if ($vms.ContainsKey('server') -or $vms.ContainsKey('client')) { $out += '  NOTE a fresh solo playtest is required for the server/client rows; start it before R1.' }
            if ($unpinned.Count -gt 0) { $out += ('  WARNING unpinned rows selected (expectPass = nil, never pinned from a guess): ' + (($unpinned | ForEach-Object { $_.id }) -join ', ')) }
        }
        $out += ('PASS: GATE NEXT (call list built from RegressionIndex for sprint ' + $Sprint + ', suites [' + ($Suites -join ', ') + '], regression ' + $Regression + ')')
        $out
    }
    'GATE ' + $Sprint + ' (host steps) - verdicts so far: ' + (($script:verdicts.Keys | Sort-Object | ForEach-Object { $_ + '=' + $(if ($script:verdicts[$_]) { 'PASS' } else { 'FAIL' }) }) -join ', ')
    exit 0
}

# ---- -Finish: the summary block -------------------------------------------------
# A verdict file is only usable on the HEAD that produced it (headSha), and a
# Tier A/B run is nothing without its Studio lines.
if ($Note -ne '') { Write-Log "GATE RUN NOTE: $Note" }
Write-Log '=== GATE FINISH ==='
$allPass = $true
$haveVerdicts = $false
$headNow = (Invoke-Git @('rev-parse', 'HEAD') -join '')
if (Test-Path $verdictPath) {
    $verdicts = (Get-Content $verdictPath -Raw) | ConvertFrom-Json
    $stamp = [string]$verdicts.headSha
    if ($stamp -eq '') {
        Write-Log "VERDICT FAIL: GATE verdicts stale - $($Sprint)_gate_verdicts.json carries no HEAD stamp (re-run the gate steps on $headNow)"
        $allPass = $false
    } elseif ($stamp -ne $headNow) {
        # accept when only evidence / memory / plan files changed since the stamp
        $diffOk = $false
        $changed = @()
        try {
            if ($stamp -match '^[0-9a-f]{7,64}$') {
                $diffOut = @(git diff --name-only --no-renames $stamp $headNow -- 2>&1 | ForEach-Object { $_.ToString() })
                $diffOk = ($LASTEXITCODE -eq 0)
                $changed = @($diffOut | Where-Object { $_ -ne '' })
            }
        } catch {
            $diffOk = $false
        }
        $codeChanged = @($changed | Where-Object { $_ -notmatch '^(docs/progress/|docs/memory/|\.plan/)' })
        if ($diffOk -and $codeChanged.Count -eq 0) {
            $haveVerdicts = $true
            $headLine = 'PASS: GATE HEAD ' + $headNow.Substring(0, 12) + ' (verdicts at ' + $stamp.Substring(0, [Math]::Min(12, $stamp.Length)) + '; only evidence/memory/plan files changed: ' + $changed.Count + ')'
            Write-Log $headLine
            Write-Output $headLine
        } elseif (-not $diffOk) {
            Write-Log "VERDICT FAIL: GATE verdicts stale - verdicts stamped $stamp, HEAD is $headNow, and git cannot diff the two (re-run the gate steps)"
            $allPass = $false
        } else {
            $shown = @($codeChanged | Select-Object -First 10)
            $more = $(if ($codeChanged.Count -gt 10) { ' (+' + ($codeChanged.Count - 10) + ' more)' } else { '' })
            Write-Log ("VERDICT FAIL: GATE verdicts stale - verdicts stamped $stamp, HEAD is $headNow; " + $codeChanged.Count + ' changed file(s) outside docs/progress/, docs/memory/, .plan/: ' + ($shown -join ', ') + $more + ' (re-run the gate steps)')
            $allPass = $false
        }
    } else {
        $haveVerdicts = $true
    }
    if ($haveVerdicts -and [string]$verdicts.tier -ne $Tier) {
        # tier C needs no Studio lines: only host steps run as tier C may be finished as one
        Write-Log "VERDICT FAIL: GATE tier - the host steps ran as tier $($verdicts.tier), -Finish says $Tier (run the gate steps again with this tier)"
        $allPass = $false
    }
    if ($haveVerdicts) {
        # the file is written after each step: a run that was stopped half way holds only the
        # steps before it, all of them true
        $steps = @('HEAD', 'clean tree', 'index suites', 'crlf', 'hash expect', 'lune', 'lune negative control', 'NEXT')
        if ([string]$verdicts.tier -eq 'C') { $steps += 'no code' }
        $have = @($verdicts.PSObject.Properties | ForEach-Object { $_.Name })
        foreach ($s in $steps) {
            if ($have -notcontains $s) {
                Write-Log "VERDICT FAIL: GATE $s - the host steps did not finish: no result for it (run the gate steps again)"
                $allPass = $false
            }
        }
        $verdicts.PSObject.Properties | Where-Object { $_.Name -notin @('headSha', 'sprint', 'tier') } | ForEach-Object {
            if ($_.Value) {
                Write-Log "VERDICT PASS: GATE $($_.Name)"
            } else {
                Write-Log "VERDICT FAIL: GATE $($_.Name)"
                $allPass = $false
            }
        }
    }
} else {
    Write-Log 'VERDICT FAIL: no gate verdicts found (run the gate steps first)'
    $allPass = $false
}
if ($StudioFile -eq '') {
    if ($Tier -eq 'C') {
        Write-Log 'NOTE: tier C - no Studio lines required for this run'
    } else {
        Write-Log "VERDICT FAIL: GATE Studio evidence - tier $Tier needs -StudioFile with the raw Studio lines (a gate cannot pass without them)"
        $allPass = $false
    }
} elseif (-not (Test-Path $StudioFile)) {
    Write-Log "VERDICT FAIL: -StudioFile not found ($StudioFile)"
    $allPass = $false
} else {
    # explicit UTF-8: the coordinator writes this file as UTF-8 (em dashes in its FAIL lines); a
    # default-encoding read on Windows PowerShell 5.1 turned them into mojibake (the "ASCII paste defect")
    $studioPath = $StudioFile
    if (-not [IO.Path]::IsPathRooted($studioPath)) { $studioPath = Join-Path $root $studioPath }
    $studio = @([IO.File]::ReadAllLines($studioPath, [Text.UTF8Encoding]::new($false)))
    foreach ($l in $studio) { Write-Log $l }
    $studioFail = 0
    $suiteLines = 0
    $ranLines = 0
    $regressionLines = 0
    $bootPass = 0
    $bootFail = 0
    $lastRetry = -1
    for ($i = 0; $i -lt $studio.Count; $i++) {
        if ($studio[$i] -match '^RETRY \S+: the first run had only tool errors') { $lastRetry = $i }
    }
    $supersededErrors = 0
    for ($i = 0; $i -lt $studio.Count; $i++) {
        $l = $studio[$i]
        if ($i -lt $lastRetry -and $l -match '^FAIL: GATE call \d+ error - ERROR: ') {
            $supersededErrors += 1
            continue
        }
        if ($l -match '^FAIL: GATE[\[\] ]') { $studioFail += 1 }
        if ($l -match '^SUITE ') { $suiteLines += 1 }
        if ($l -match '^(PASS|FAIL|SKIP): GATE suite ') { $suiteLines += 1 }
        if ($l -match '^(PASS|FAIL): GATE suite ' -or $l -match '^SUITE .* VERDICT (PASS|FAIL)\b') { $ranLines += 1 }
        if ($l -match '^GATE regression ') { $regressionLines += 1 }
        if ($l -match '^PASS: BOOT counts') { $bootPass += 1 }
        if ($l -match '^FAIL: GATE boot') { $bootFail += 1 }
    }
    if ($studioFail -gt 0) { $allPass = $false }
    Write-Log "STUDIO LINES: $($studio.Count) lines, $studioFail gate-FAIL verdict lines"
    if ($supersededErrors -gt 0) { Write-Log "INFO: $supersededErrors tool-error FAIL line(s) before the coordinator RETRY marker are superseded by the retried run" }
    if ($suiteLines -gt 0 -and $ranLines -eq 0) { Write-Log 'INFO: GATE studio lines - nothing ran: every suite is SKIP, so this run proves no suite' }
    if ($Tier -ne 'C') {
        if ($bootPass -lt 2 -or $bootFail -gt 0) {
            Write-Log "VERDICT FAIL: GATE studio lines - the Studio file carries $bootPass boot PASS and $bootFail boot FAIL line(s); a run needs both boot gates green"
            $allPass = $false
        }
        if ($suiteLines -eq 0 -and $regressionLines -eq 0) {
            Write-Log 'VERDICT FAIL: GATE studio lines - no SUITE / GATE suite / GATE regression verdict line found in the Studio file (missing Studio evidence)'
            $allPass = $false
        }
    }
}
$final = 'GATE ' + $Sprint + ' ' + $(if ($allPass) { 'PASS' } else { 'FAIL' })
Write-Log $final
Write-Output $final
if (-not $allPass) { exit 1 }
exit 0
