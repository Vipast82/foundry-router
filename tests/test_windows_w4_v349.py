"""v0.181.349 (D49 W4): the router's Fleet view of a Windows slot, the installer and the runbook.

Router side: the coordinator's heartbeat carries a Windows slot's Studio version, its scripts'
release and, when they are older than the last release that changed the slot's scripts or installer, scripts_behind; Fleet shows them on the
slot's row (Access -> Fleet). A Linux slot's row gets none of these keys. Slot side (text):
install\\slot.ps1 checks the PC against the recommended specs right after its tools and before
the account and ACL steps (-InstallAnyway lets a red result go on; a re-run only warns), saves
the router's thresholds in specs.json and writes C:\\Foundry\\bin\\.release; its DRAFT note
stays until the pilot. docs/WINDOWS_SLOT_RUNBOOK.md (new) gives the owner's steps from a bare PC
to a pilot gate, and INSTALL_SLOTS.md links it.

ASSUMED INTERFACE (the spec leaves these names open):
- The coordinator heartbeat's tracks.<project>.slots.<sid> may carry studio_version, scripts
  (a bare X.Y.Z) and scripts_behind (text); foundry_router/fleet.py copies each, when present,
  onto the slot's row under the same names (a Linux row gets no default for them);
  index.html's fleetRow shows r.studio_version, r.scripts and r.scripts_behind, the texts
  through esc() (esc(r.studio_version), esc(r.scripts_behind)).
- install/slot.ps1: `[switch]$InstallAnyway` in its param block; the spec step (running
  foundry_client.slot_specs) sits after `Say "1/N tools"` and before `Say "3/N ssh ...`; it
  checks exit code 4 (`-eq 4`), stops with a Die naming the LOW lines and -InstallAnyway,
  passes --slots and warns (Warn) on a re-run; specs.json is written by the installer;
  `.release` is written in the bin folder ($bin) from $version.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from foundry_router import fleet as F
from tests.test_slot_pool_v307 import _inline, _slot  # noqa: F401  (_inline is autouse)

ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
NEW_KEYS = ("studio_version", "scripts", "scripts_behind")
BEHIND = ("slot scripts v0.181.340, these need v0.181.349: run install\\slot.ps1 -Repair on it "
          "as its administrator when it is idle (with -StudioUser again if it runs Studio gates)")


def _beat(svc, project, slots):
    svc.control.heartbeat({"source": {"id": "coordinator:ws", "kind": "coordinator",
                                      "version": "0.181.349"},
                           "contract": "foundry.cc.v1", "coordinator_version": "0.181.349",
                           "features": ["slot_pool"], "projects": [project],
                           "tracks": {project: {"slots": slots}}},
                          {"client_id": "coord", "projects": []})


def _row(client, sid="slot-2"):
    rows = client.get(F.A).json()
    rows = rows.get("machines") or rows.get("rows") or rows
    return next(x for x in rows if x.get("slot") == sid)


def _windows(svc):
    svc.machines.db.execute("UPDATE machines SET os='windows' WHERE name='slot-2'")
    svc.automation.put_slot("animaluprising", "slot-2", {
        "os": "windows", "host": "slotadmin@192.168.0.52", "studio_gate": True,
        "lanes_user": "slotlanes"}, "test")


# ------------------------------------------------------------------------- Fleet

def test_fleet_shows_a_windows_slots_studio_version_and_scripts(app, client):
    svc = _slot(app, client)
    _windows(svc)
    _beat(svc, "animaluprising", {"slot-2": {
        "os": "windows", "studio": "native", "studio_version": "0.704.0.7040123",
        "scripts": "0.181.340", "scripts_behind": BEHIND}})
    r = _row(client)
    assert r["os"] == "windows"
    assert r["studio_version"] == "0.704.0.7040123"
    assert r["scripts"] == "0.181.340"
    assert r["scripts_behind"] == BEHIND
    # scripts of this release: no scripts_behind on the row
    _beat(svc, "animaluprising", {"slot-2": {"os": "windows", "studio": "native",
                                             "studio_version": "0.704.0.7040123",
                                             "scripts": "0.181.349"}})
    r = _row(client)
    assert r["scripts"] == "0.181.349" and not r.get("scripts_behind")


def test_a_linux_slots_fleet_row_gets_none_of_the_new_keys(app, client):
    svc = _slot(app, client)
    _beat(svc, "animaluprising", {"slot-2": {"os": "linux", "studio": "container",
                                             "disk_pct": 41, "foundry": "0.181.349"}})
    r = _row(client)
    assert r["disk_pct"] == 41
    assert not set(NEW_KEYS) & set(r)


def test_the_fleet_page_shows_them():
    start = UI.index("function fleetRow(")
    body = UI[start:UI.index("\nfunction ", start + 10)]
    for k in NEW_KEYS:
        assert f"r.{k}" in body, k
    assert "esc(r.studio_version)" in body and "esc(r.scripts_behind)" in body
    # review fixes: the status read's age and its stale text, a slot with no release mark
    assert "esc(fleetAgo(r.status_at))" in body and "esc(r.status_stale)" in body
    assert "scripts: no release mark" in body


def _warn(client, kind):
    return [w for w in client.get(F.A).json()["warnings"] if w.get("kind") == kind]


def test_fleet_warns_about_old_windows_scripts_with_the_fix(app, client):
    """Review fix: scripts_behind becomes a Fleet warning the owner and the Lead act on."""
    svc = _slot(app, client)
    _windows(svc)
    _beat(svc, "animaluprising", {"slot-2": {"os": "windows", "scripts": "0.181.340",
                                             "scripts_behind": BEHIND}})
    w = _warn(client, "windows_scripts_old")
    assert len(w) == 1 and w[0]["machine"] == "slot-2"
    assert w[0]["fix"] == BEHIND and BEHIND in w[0]["text"]
    # no release mark: the same warning, the coordinator's text
    none = ("slot scripts older than v0.181.349 (no release mark): run install\\slot.ps1 -Repair "
            "on it as its administrator when it is idle (with -StudioUser again if it runs "
            "Studio gates)")
    _beat(svc, "animaluprising", {"slot-2": {"os": "windows", "scripts_behind": none}})
    w = _warn(client, "windows_scripts_old")
    assert len(w) == 1 and w[0]["fix"] == none
    assert _row(client)["scripts_behind"] == none and not _row(client).get("scripts")
    # up to date: none
    _beat(svc, "animaluprising", {"slot-2": {"os": "windows", "scripts": "0.181.349"}})
    assert not _warn(client, "windows_scripts_old")


def test_fleet_warns_about_a_slot_below_the_minimum_naming_its_low_rows(app, client):
    svc = _slot(app, client)
    red = {"level": "red", "ts": 5.0,
           "rows": [{"label": "RAM", "have": "8 GB", "level": "red", "text": "below"},
                    {"label": "Disk size", "have": "100 GB", "level": "red", "text": "below"},
                    {"label": "CPU cores", "have": "8", "level": "ok", "text": ""},
                    {"label": "GPU", "have": "none", "level": "yellow", "text": ""}]}
    _beat(svc, "animaluprising", {"slot-2": {"specs": red}})
    w = _warn(client, "slot_specs_red")
    assert len(w) == 1 and w[0]["machine"] == "slot-2"
    assert w[0]["rows"] == ["RAM", "Disk size"]
    assert w[0]["fix"] == ("a slot below the minimum (RAM, Disk size): fix those or remove it "
                           "from the pool")
    assert w[0]["text"] == f"slot-2's spec check is LOW: {w[0]['fix']}."
    # a red check whose rows name nothing red: the fix still reads as a sentence
    _beat(svc, "animaluprising", {"slot-2": {"specs": {"level": "red", "rows": []}}})
    w = _warn(client, "slot_specs_red")
    assert len(w) == 1 and w[0]["rows"] == []
    assert w[0]["fix"] == "a slot below the minimum: fix what it lacks or remove it from the pool"
    assert w[0]["text"] == f"slot-2's spec check is LOW: {w[0]['fix']}."
    # yellow (under the recommended): no warning
    _beat(svc, "animaluprising", {"slot-2": {"specs": {**red, "level": "yellow"}}})
    assert not _warn(client, "slot_specs_red")


def test_fleet_shows_when_the_status_was_read_and_when_it_is_old(app, client):
    svc = _slot(app, client)
    _windows(svc)
    stale = "status not read since 2026-12-17 09:40"
    _beat(svc, "animaluprising", {"slot-2": {"os": "windows", "scripts": "0.181.349",
                                             "status_at": 1765964400.0, "status_stale": stale}})
    r = _row(client)
    assert r["status_at"] == 1765964400.0 and r["status_stale"] == stale
    # odd values are dropped
    _beat(svc, "animaluprising", {"slot-2": {"os": "windows", "status_at": "soon",
                                             "status_stale": 7}})
    r = _row(client)
    assert "status_at" not in r and "status_stale" not in r


# ------------------------------------------------------------------------- the installer

def _ps() -> str:
    return (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")


def _steps(ps):
    tools = re.search(r'Say "1/\d+ tools"', ps).start()
    ssh = re.search(r'Say "\d+/\d+ ssh', ps).start()
    return tools, ssh


def test_the_installer_checks_the_specs_after_its_tools_and_before_the_accounts():
    ps = _ps()
    params = ps[ps.index("param("):ps.index('$ErrorActionPreference = "Stop"')]
    assert re.search(r"\[switch\]\$InstallAnyway\b", params)
    tools, ssh = _steps(ps)
    at = ps.index("slot_specs", tools)
    assert at < ssh
    # after C:\Foundry's own lock (review: moved before it), before step 5 locks it again with
    # the lanes and Studio grants, and before the lanes account's keys
    assert ps.index("& icacls $Root /setowner") < at < ps.rindex("& icacls $Root /setowner")
    assert at < ps.index("& icacls $lanesAk") and at < ps.index("Grant-AccountFolder $d $lanesAcct.Sid")
    block = ps[tools:ssh]
    assert "$InstallAnyway" in block and re.search(r"-eq\s+4\b", block)
    # red without the switch stops, naming the LOW lines and the switch
    assert re.search(r'Die "[^"\n]*LOW[^"\n]*-InstallAnyway|Die "[^"\n]*-InstallAnyway[^"\n]*LOW',
                     block), block
    # a re-run (a slot in service) checks one slot and only warns
    assert "--slots" in block and "Warn " in block


def test_the_installer_saves_the_routers_thresholds_and_its_release():
    ps = _ps()
    body = ps[ps.index("[CmdletBinding()]"):]
    assert "specs.json" in body
    binat = ps.index('$bin = Join-Path $Root "bin"')
    rel = ps.index(".release", binat)
    around = ps[max(0, rel - 200):rel + 200]
    assert "$version" in around
    # the DRAFT note stays (lifted only after the pilot: an owner step)
    head = ps[:ps.index("[CmdletBinding()]")]
    assert "DRAFT" in head


def _spec_block(ps):
    a = ps.index("# ------------------------------------------------------------------------- 2b.")
    return ps[a:re.search(r'Say "\d+/\d+ ssh', ps).start()]


def test_the_installer_locks_c_foundry_before_it_writes_or_runs_anything_there():
    # review (W4): C:\Foundry inherited C:\'s Authenticated Users: Modify until step 5, and the
    # spec step (2b) could stop the run before it; a later run then ran C:\Foundry's python
    ps = _ps()
    body = ps[ps.index("$admin = ([Security.Principal"):]
    # early: the root only, /L; step 5: the same grants again (and the lanes and Studio ones)
    early_lock = ('& icacls $Root /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" '
                  '"*S-1-5-18:(OI)(CI)F" `\n        "*S-1-5-32-545:(OI)(CI)RX" /L | Out-Null')
    root_lock = ('& icacls $Root /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" '
                 '"*S-1-5-18:(OI)(CI)F" `\n        "*S-1-5-32-545:(OI)(CI)RX" | Out-Null')
    owner = '& icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null'
    walk = ('foreach ($d in (Join-Path $Root "lanes"), (Join-Path $Root "secrets"),\n'
            '                   (Join-Path $slotDir "work"), (Join-Path $slotDir "state"),\n'
            '                   (Join-Path $slotDir "rokit")) { Assert-NoReparse $d }')
    assert body.count(early_lock) == 1 and body.count(root_lock) == 1
    assert body.count(owner) == 2 and body.count(walk) == 2
    early = body.index(early_lock)
    step5 = body.index(root_lock)
    assert early < step5
    # review (W4, second pass): the early one strips the DACL first (no /T), then the owners;
    # v0.181.354 (D62, A-L6): the owner check before the link walk, then the recursive owner
    assert early < body.index("$foreign = @(Get-ForeignOwned") < body.index(walk) < body.index(owner)
    assert "/inheritance:r" not in body[early:body.index(owner)].replace(early_lock, "")
    # C:\Foundry itself must not be a link; it is made (or found) just before
    head = body.index("C:\\Foundry, locked first")
    pre = body[head:body.index(walk)]
    assert "[IO.FileAttributes]::ReparsePoint" in pre and 'Die "$Root is a link' in pre
    assert pre.index("ReparsePoint") < pre.index("New-Item -ItemType Directory -Force -Path $Root")
    # before the enrolment writes in it, before specs.json and before any python runs there
    for later in ("Write-Private $keyFile", "WriteAllText($slotJson",
                  'Invoke-Helper @("specs-file"', "& $specPy @specArgs",
                  "& py -3.12 @specArgs", 'Say "3/8 ssh'):
        assert early < body.index(later), later
    assert body.index('Say "4/8 Foundry') < step5
    # the lanes and Studio grants stay in step 5, after it locks the root again
    assert step5 < body.index("Grant-AccountFolder $d $lanesAcct.Sid")     # v0.181.351
    assert step5 < body.index('/deny "*$($studio.Sid):(OI)(CI)RX"')
    # an entry another account set on the root itself goes too (/grant:r keeps others')
    blk = body[early:body.index("2. enroll", early)]
    assert "GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier])" in blk
    assert '& icacls $Root /remove "*$otherSid" /L' in blk


def test_c_foundrys_own_python_runs_only_after_a_complete_run():
    ps = _ps()
    blk = _spec_block(ps)
    # the mark: in HKLM (administrators only), read before the spec step
    assert '$doneKey = "HKLM:\\SOFTWARE\\Foundry\\StudioSlot"' in ps
    assert ps.index("$lastComplete = [string](Get-ItemProperty -LiteralPath $doneKey") < \
        ps.index(blk)
    assert re.search(r"\$specTrusted = \$specInService -and \[bool\]\$lastComplete -and", blk)
    # the installed python only when trusted; else the release's copy in the private folder
    assert blk.index("if ($specTrusted) {") < blk.index("& $specPy @specArgs") < \
        blk.index("} else {") < blk.index("& py -3.12 @specArgs")
    assert "if ($specInService -and (Test-Path" not in blk
    # written once, only at the end of a run (after the doctor), never in C:\Foundry
    assert ps.count("-Name CompleteRun -Value $version") == 1
    end = ps.index("-Name CompleteRun -Value $version")
    assert ps.index("& $py -m foundry_client doctor --platform") < end < \
        ps.index("} finally {\n    Remove-Item -Recurse -Force $work")
    assert ps.index("New-Item -Path $doneKey -Force") > ps.index('Say "8/8 ready"')


def test_the_spec_check_runs_in_the_private_folder():
    blk = _spec_block(_ps())
    push = blk.index("Push-Location $work")
    pop = blk.index("} finally { Pop-Location }")
    for run in ("& $specPy @specArgs", "& py -3.12 @specArgs", "& git -c advice.detachedHead=false clone"):
        assert push < blk.index(run) < pop, run
    # no stop inside the pushed folder
    assert "Die " not in blk[push:pop]


def test_a_spec_check_that_did_not_run_stops_a_new_slot():
    blk = _spec_block(_ps())
    tail = blk[blk.index("if ($specRc -eq 4) {"):]
    # red: what changed is named (the enrolment, the lock, specs.json, specs-result.json)
    red = re.search(r'Die "this PC is below[^\n]*', tail).group(0)
    assert "$specLeft" in red and "-InstallAnyway" in red
    assert "Nothing past the enrolment changed" not in blk
    left = re.search(r'\$specLeft = "[^\n]*', blk).group(0)
    for s in ("specs.json", "specs-result.json", "slot.json", "lock of $Root"):
        assert s in left, s
    # did not run (rc not 0 / 4): in service warns, -InstallAnyway warns, a new slot stops
    after = tail[tail.index("} elseif ($specRc -eq 0) {"):]
    assert re.search(r'\} elseif \(\$specInService\) \{\s*Warn "the spec check did not run', after)
    assert re.search(r'\} elseif \(\$InstallAnyway\) \{\s*Warn "the spec check did not run', after)
    die = re.search(r'\} else \{\s*(Die "the spec check did not run[^\n]*)', after).group(1)
    assert "-InstallAnyway" in die
    assert after.index("$specInService") < after.index("$InstallAnyway") < after.index(die)
    # the advice names the command and how to run it
    assert ('$specAdvice = "in Git Bash run as administrator: '
            'C:/Foundry/bin/foundry-slot spec-check"') in blk
    assert "as this account once the install is done" not in blk
    # a clone that failed is named as such
    assert "git could not clone v$version" in blk


def _early(ps):
    a = ps.index("C:\\Foundry, locked first")
    return ps[a:ps.index("# ------------------------------------------------------------------------------ 2. enroll", a)]


def test_the_owner_walk_runs_before_the_early_setowner_and_only_without_the_mark():
    """Review (W4): with no CompleteRun mark, C:\\Foundry's items are checked for a foreign
    owner before the early /setowner hides who made them; with it, no second recursive walk.
    Second pass: the root's DACL is stripped first (no account writes in it between the check
    and the /setowner), and the root's own owner is always checked, also when it is empty."""
    ps = _ps()
    blk = _early(ps)
    links = blk.index("{ Assert-NoReparse $d }")
    acl = blk.index("& icacls $Root /inheritance:r /grant:r")
    others = blk.index('& icacls $Root /remove "*$otherSid" /L /C /Q')
    owner_read = blk.index("$rootOwner = (Get-Acl -LiteralPath $Root).GetOwner([Security.Principal.SecurityIdentifier]).Value")
    mark = blk.index("$lastComplete = [string](Get-ItemProperty -LiteralPath $doneKey")
    root_check = blk.index("if ($trusted -notcontains $rootOwner) {")
    nomark = blk.index("if (-not $lastComplete) {")
    walk = blk.index("$foreign = @(Get-ForeignOwned $Root $trusted $alsoIn)")
    deep = blk.index('& icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null')
    other = blk.index("} else {", walk)
    shallow = blk.index('& icacls $Root /setowner "*S-1-5-32-544" /L /C /Q | Out-Null')
    # the DACL (and other accounts' entries on the root), the root's owner and the mark, the
    # root owner check (always), the walk (no mark), the link check (v0.181.354, A-L6: after the
    # read-only owner check, as it takes back a folder that shuts administrators out), then the
    # /setowner
    assert acl < others < owner_read < mark < root_check < nomark < walk < links < deep < other < shallow
    assert blk.count("& icacls $Root /inheritance:r") == 1
    assert blk.count("& icacls $Root /setowner") == 2
    assert blk.count('/setowner "*S-1-5-32-544" /T') == 1
    # the DACL: the root only (no /T), /L
    acl_cmd = blk[acl:blk.index("| Out-Null", acl)]
    assert "/T" not in acl_cmd and acl_cmd.rstrip().endswith("/L")
    # the root owner check is outside the mark's branch and the empty-folder skip
    die = re.search(r'Die "\$Root itself is owned by \$who[^\n]*', blk).group(0)
    assert root_check < blk.index(die) < nomark
    assert "Check it, remove $Root (or move it aside) and run this again" in die
    # only when C:\Foundry is not empty
    assert "Get-ChildItem -Force -LiteralPath $Root" in blk[nomark:walk]
    assert "if ($rootUsed) {" in blk[nomark:walk]
    # the trusted owners: administrators, SYSTEM, TrustedInstaller (and this account)
    trusted = blk[blk.index("$trusted = @("):root_check]
    for sid in ("S-1-5-32-544", "S-1-5-18",
                "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464", "$meSid"):
        assert sid in trusted, sid
    assert blk.count("$trusted = @(") == 1
    # the lanes and Studio accounts only in their own folders, only when this run names them
    also = blk[nomark:walk]
    assert 'if ($PSBoundParameters.ContainsKey("LanesUser") -and $lanesAcct) {' in also
    assert '$alsoIn[(Join-Path $slotDir "relay")] = @($studio.Sid)' in also
    assert "$oldLanesSid" not in blk[mark:walk] and "$known" not in blk[mark:walk]
    # a foreign owner stops the run, naming the items and what to do
    die = re.search(r'Die "\$Root holds items another account made[^\n]*', blk).group(0)
    for s in ("$($foreign -join '; ')", "Check them, remove $Root (or move it aside) and run this again"):
        assert s in die, s
    # the mark's read is not also left below the lock
    assert ps.count("$lastComplete = [string](Get-ItemProperty") == 1


def test_the_owner_walk_never_follows_a_link_and_names_at_most_ten():
    ps = _ps()
    fn = ps[ps.index("function Get-ForeignOwned("):ps.index("function Lock-LanesFolder(")]
    assert '$full = "\\\\?\\" + $full' in fn
    assert "[IO.FileAttributes]::ReparsePoint" in fn and '"a link (junction or symbolic link)"' in fn
    # a link is reported, never listed into: the children are pushed only when nothing is wrong
    assert fn.index("ReparsePoint") < fn.index("if (-not $why -and $e -is [IO.DirectoryInfo]) {") < \
        fn.index("$e.GetFileSystemInfos()")
    assert "GetAccessControl($p, [Security.AccessControl.AccessControlSections]::Owner)" in fn
    assert "GetOwner([Security.Principal.SecurityIdentifier])" in fn
    assert '"its owner cannot be read"' in fn and '"cannot be listed"' in fn
    assert re.search(r"\$found\.Count -ge 10\) \{ \$found\.Add\(\"\.\.\. and more\"\); break \}", fn)
    # a folder named in $AlsoIn allows its accounts below it only
    assert '$show.StartsWith($k + "\\", [StringComparison]::OrdinalIgnoreCase)' in fn


def test_a_spec_stop_names_studio_user_again():
    blk = _spec_block(_ps())
    again = ("run it again with the same options plus -Repair -InstallAnyway (give -StudioUser "
             "again: the installer does not keep it)")
    red = re.search(r'Die "this PC is below[^\n]*', blk).group(0)
    norun = re.search(r'Die "the spec check did not run[^\n]*', blk).group(0)
    assert again in red and again in norun
    assert "run it again with the same options plus -Repair;" in norun


def test_the_complete_run_mark_write_only_warns():
    ps = _ps()
    end = ps.index("-Name CompleteRun -Value $version")
    tail = ps[ps.index('Say "8/8 ready"'):ps.index("} finally {\n    Remove-Item -Recurse -Force $work")]
    t = tail.index("    try {\n        if (-not (Test-Path -LiteralPath $doneKey))")
    c = tail.index("    } catch {\n        Warn \"could not record this complete run in $doneKey")
    at = tail.index("-Name CompleteRun -Value $version")
    assert t < tail.index("New-Item -Path $doneKey -Force") < at < c
    assert ps.index('Say "8/8 ready"') < end
    # review (W4, second pass): C:\Foundry's creation time goes beside it, in the same try
    ticks = tail.index("$rootTicks = [string](Get-Item -LiteralPath $Root -Force -ErrorAction Stop).CreationTimeUtc.Ticks")
    rc = tail.index("-Name RootCreated -Value $rootTicks -PropertyType String -Force")
    assert t < ticks < rc < c
    assert ps.count("-Name RootCreated -Value") == 1


def test_the_mark_counts_only_for_the_same_c_foundry():
    """Review (W4, second pass): the mark is per machine; a C:\\Foundry removed and made again
    (by another account) must not skip the owner walk. The mark counts only when C:\\Foundry was
    there before the run, is owned by administrators or SYSTEM, and has the creation time stored
    with it (RootCreated); a mark without RootCreated counts as absent."""
    blk = _early(_ps())
    found = blk.index("$rootFound = Test-Path -LiteralPath $Root")
    made = blk.index("New-Item -ItemType Directory -Force -Path $Root")
    assert found < made
    mark = blk.index("$lastComplete = [string](Get-ItemProperty -LiteralPath $doneKey")
    nomark = blk.index("if (-not $lastComplete) {")
    check = blk[mark:nomark]
    assert "-Name RootCreated -ErrorAction Stop).RootCreated" in check
    assert "(Get-Item -LiteralPath $Root -Force -ErrorAction Stop).CreationTimeUtc.Ticks" in check
    cond = re.search(r"if \(-not \(\$rootFound -and \$markCreated -and \$rootCreated -and "
                     r"\(\$markCreated -eq \$rootCreated\) -and\s+"
                     r"\(@\(\"S-1-5-32-544\", \"S-1-5-18\"\) -contains \$rootOwner\)\)\) \{", check)
    assert cond, check
    after = check[cond.end():]
    assert after.index('$lastComplete = ""') < after.index("}")
    # the root's owner is read before the mark is judged, after the DACL strip
    assert blk.index("& icacls $Root /inheritance:r") < blk.index("$rootOwner = (Get-Acl") < mark
    # the spec check trusts C:\Foundry's python only on that judged mark
    ps = _ps()
    assert ps.index("if (-not $lastComplete) {") < ps.index("$specTrusted = $specInService -and [bool]$lastComplete")


PS51 =r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
SHELLS = [x for x in (shutil.which("pwsh"), PS51 if Path(PS51).exists() else None) if x]


@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
def test_both_powershells_parse_the_installer(shell):
    ps = _ps()
    assert "$InstallAnyway" in ps
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command",
                        "$e=$null; [void][System.Management.Automation.Language.Parser]::"
                        f"ParseFile('{ROOT / 'install' / 'slot.ps1'}',[ref]$null,[ref]$e); "
                        "if ($e) { $e | % { $_.Message } }; $e.Count"],
                       capture_output=True, text=True, timeout=120)
    assert r.stdout.strip().splitlines()[-1] == "0", r.stdout + r.stderr


# ------------------------------------------------------------------------- the runbook

def _runbook() -> str:
    return (ROOT / "docs" / "WINDOWS_SLOT_RUNBOOK.md").read_text(encoding="utf-8")


def test_the_runbook_exists_and_install_slots_links_it():
    assert _runbook().strip()
    slots = (ROOT / "docs" / "INSTALL_SLOTS.md").read_text(encoding="utf-8")
    assert "WINDOWS_SLOT_RUNBOOK.md" in slots


def test_the_runbook_names_the_owners_steps_in_order():
    t = _runbook()
    low = t.lower()
    # the three accounts and what each needs
    for s in ("-StudioUser", "-LanesUser", "Rokit", "Remote Desktop", "install\\slot.ps1"):
        assert s in t, s
    assert re.search(r"auto-?logon", low)
    # Developer Mode off, Git 2.46 or newer, the execution policy
    i = t.index("Developer Mode")
    assert "off" in t[max(0, i - 300):i + 300].lower()
    assert "2.46" in t
    assert re.search(r"execution ?policy", low)
    # Defender exclusions: only the lanes and the game copies, the owner's choice
    i = t.index("Defender")
    near = t[max(0, i - 800):i + 800].lower()
    assert "optional" in near or "choice" in near
    assert "C:\\Foundry\\lanes" in t and "studio-slot\\work" in t
    # the smoke checklist, after the install steps
    m = re.search(r"(?im)^#+ .*smoke.*$", t)
    assert m, "no smoke checklist heading"
    assert t.index("-LanesUser") < m.start()
    smoke = t[m.start():]
    for s in ("status", "doctor", "spec-check", "lane", "Studio gate", "mcp_push", "reseed"):
        assert s in smoke, s
    assert re.search(r"account check|account-only", smoke)


def test_the_runbook_covers_remote_desktop_the_download_and_a_release():
    t = _runbook()
    # Remote Desktop: NLA kept on, 3389 never forwarded beyond the LAN
    assert "Network Level Authentication on" in t
    i = t.index("3389")
    assert "never forward" in t[max(0, i - 60):i + 60].lower() and "LAN" in t[i:i + 80]
    # the download goes to the admin account's own temp folder first
    cd = t.index("cd $env:TEMP")
    assert cd < t.index("Invoke-WebRequest", cd) < t.index("-OutFile slot.ps1", cd)
    assert "irm https://" not in t
    # a -Repair keeps the Studio gate only with -StudioUser again
    assert t.count("-Repair -StudioUser <studio account>") >= 2
    # after a Foundry release: scripts behind, -Repair as the admin when idle, a red spec check
    m = re.search(r"(?im)^#+ .*after a foundry release.*$", t)
    assert m, "no 'After a Foundry release' section"
    rel = t[m.start():]
    assert "behind" in rel and "-Repair" in rel and "idle" in rel and "admin" in rel
    assert "last release that changed" in rel
    i = rel.index("red spec check")
    assert "C:/Foundry/bin/foundry-slot spec-check" in rel[i:]
    assert "Git Bash run as administrator" in rel[i:]


def test_the_runbook_names_studio_user_again_and_the_hourly_spec_check():
    t = _runbook()
    # section 6 step 3: the same options plus -Repair -InstallAnyway, -StudioUser again
    s6 = t[t.index("## 6."):t.index("## 7.")]
    step3 = s6[s6.index("\n3. "):s6.index("\n4. ")]
    assert ("run it\n   again with the same options plus `-Repair -InstallAnyway` (give "
            "`-StudioUser` again: the\n   installer does not keep it)") in step3
    # a stop for items another account made: check them, remove C:\Foundry, a new code
    assert "remove `C:\\Foundry` (or move it aside)" in step3 and "new code" in step3
    # the coordinator runs spec-check itself each hour; no hand check needed
    rel = t[t.index("**A red spec check.**"):]
    assert "The coordinator runs `foundry-slot spec-check` itself on the slot each hour" in rel
    assert "You need not check again by hand." in rel
    smoke = t[t.index("## 7."):t.index("## 8.")]
    assert "the coordinator runs the same check itself" in smoke
    assert "after the next hourly upkeep" not in t


def test_install_slots_names_the_owner_check():
    t = (ROOT / "docs" / "INSTALL_SLOTS.md").read_text(encoding="utf-8")
    sec = t[t.index("**Owner check before the first complete run.**"):]
    sec = sec[:sec.index("\n- **")]
    for s in ("`app\\.git`", "`core.fsmonitor`", "TrustedInstaller", "never follows a link",
              "before its first `/setowner`", "up to 10", "(or move it aside)",
              "A slot installed before v0.181.349 passes", "only warns"):
        assert s in sec, s
    assert "is never trusted here" in sec
    # review (W4, second pass): the order, the root's owner always, the mark bound to the folder
    flat = " ".join(sec.split())
    order = [flat.index(s) for s in ("First the link checks.", "Then the DACL of `C:\\Foundry` itself (not `/T`)",
                                     "Then the owners.", "Then the `/setowner`.")]
    assert order == sorted(order)
    assert "The owner of `C:\\Foundry` itself is always checked, also when it is empty." in flat
    for s in ("`RootCreated`, UTC ticks", "was there before the run",
              "owned by Administrators or SYSTEM", "removed and made again (by any account) has no mark"):
        assert s in flat, s
    up = t[t.index("**Upkeep, specs and the Studio version (v0.181.349"):]
    assert "coordinator's upkeep runs it itself on an idle Windows slot" in up


def test_install_slots_names_kept_thresholds_and_when_scripts_are_behind():
    t = (ROOT / "docs" / "INSTALL_SLOTS.md").read_text(encoding="utf-8")
    sec = t[t.index("**Upkeep, specs and the Studio version (v0.181.349"):]
    sec = sec[:sec.index("\n## ")]
    assert "leaves an earlier `specs.json` in place" in sec
    assert "the defaults apply only when there is" in sec
    assert "run `install\\slot.ps1 -Repair` on the slot as its administrator when it" in sec
    assert "last release that" in sec and "not every Foundry release" in sec
    assert "older than the coordinator" not in sec
