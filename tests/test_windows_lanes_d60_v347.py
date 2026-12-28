"""v0.181.347 (D60): a Windows slot's lanes and gate pipeline run as a third, non-admin "lanes"
account. Its installer names it when it reports ready ({"lanes_user": "<account>"}), and the
owner can set it in the slot's Settings on Access -> Machines. It is kept only while set, and
only for coordinators that know it (an older one refuses a slot with a key it does not know)."""
from pathlib import Path

from tests.test_machines_install import _add_slot, _deployed
from tests.test_windows_studio_gate_v345 import _coordinator, _enrol, _slot

ROOT = Path(__file__).resolve().parents[1]


def test_a_windows_slots_installer_reports_its_lanes_account_at_ready(app, client):
    _deployed(app)
    h = _enrol(client, _add_slot(client, os="windows", ssh_user="slotadmin"))
    r = client.post("/v1/foundry/secrets/ready", headers=h,
                    json={"studio_gate": False, "lanes_user": "slotlanes"})
    assert r.status_code == 200 and r.json()["lanes_user"] == "slotlanes", r.text
    assert _slot(app)["lanes_user"] == "slotlanes" and _slot(app)["enabled"] is True
    # the studio gate answer is unchanged by it
    assert "studio_gate" not in _slot(app) and r.json()["studio_gate"] is False
    # an installer of v0.181.346 sends studio_gate only: the lanes account stays
    r = client.post("/v1/foundry/secrets/ready", headers=h, json={"studio_gate": False})
    assert r.status_code == 200 and "lanes_user" not in r.json()
    assert _slot(app)["lanes_user"] == "slotlanes"
    # v0.181.351 (C-1, C-3): once stored, the slot key never removes or changes it (an admin
    # does, on Access -> Machines); the same account again is fine
    r = client.post("/v1/foundry/secrets/ready", headers=h, json={"lanes_user": ""})
    assert r.status_code == 409 and _slot(app)["lanes_user"] == "slotlanes"
    r = client.post("/v1/foundry/secrets/ready", headers=h, json={"lanes_user": "SlotLanes"})
    assert r.status_code == 200 and r.json()["lanes_user"] == "slotlanes"
    assert client.post("/admin/api/machines/slot-2/host",
                       json={"lanes_user": ""}).status_code == 200
    assert "lanes_user" not in _slot(app)
    # not an account name (it goes into an ssh target): refused, nothing stored
    for bad in ("x@evil", "a b", "-oProxyCommand=x", "a" * 21, "../x"):
        r = client.post("/v1/foundry/secrets/ready", headers=h, json={"lanes_user": bad})
        assert r.status_code == 400 and "lanes_user" not in _slot(app), bad
    # a coordinator older than this release would refuse the key: left out, said why
    _coordinator(app, "0.181.346")
    r = client.post("/v1/foundry/secrets/ready", headers=h, json={"lanes_user": "slotlanes"})
    assert r.status_code == 200 and "lanes_user" not in _slot(app)
    assert "older than v0.181.347" in r.json()["note"] and r.json()["lanes_user"] == ""
    _coordinator(app, "0.181.347")
    r = client.post("/v1/foundry/secrets/ready", headers=h,
                    json={"studio_gate": True, "lanes_user": "slotlanes"})
    assert _slot(app)["lanes_user"] == "slotlanes" and _slot(app)["studio_gate"] is True
    assert "note" not in r.json()


def test_a_linux_slots_ready_ignores_the_lanes_account(app, client):
    _deployed(app)
    h = _enrol(client, client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-3", "ip": "192.168.0.53"}))
    r = client.post("/v1/foundry/secrets/ready", headers=h, json={"lanes_user": "slotlanes"})
    assert r.status_code == 200 and "lanes_user" not in _slot(app, "slot-3")


def test_the_owner_sets_the_lanes_account_in_the_slots_settings(app, client):
    _deployed(app)
    _add_slot(client, os="windows", ssh_user="slotadmin")
    r = client.post("/admin/api/machines/slot-2/host", json={"lanes_user": " slotlanes "})
    assert r.status_code == 200 and r.json()["vnc"]["lanes_user"] == "slotlanes", r.text
    assert _slot(app)["lanes_user"] == "slotlanes"
    listed = {x["name"]: x for x in client.get("/admin/api/machines").json()["machines"]}
    assert listed["slot-2"]["vnc"]["lanes_user"] == "slotlanes"
    # the dialog sends the Studio gate switch and the account together: empty removes it
    r = client.post("/admin/api/machines/slot-2/host", json={"studio_gate": False,
                                                              "lanes_user": ""})
    assert r.status_code == 200 and "lanes_user" not in _slot(app)
    r = client.post("/admin/api/machines/slot-2/host", json={"lanes_user": "bad name"})
    assert r.status_code == 400 and "lanes_user" not in _slot(app)
    _coordinator(app, "0.181.346")
    r = client.post("/admin/api/machines/slot-2/host", json={"lanes_user": "slotlanes"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "old_coordinator"
    # never from the add routes, and a Linux slot has no such setting
    r = client.post("/admin/api/machines", json={"kind": "slot", "project": "animaluprising",
                                                 "slot": "slot-3", "ip": "192.168.0.53",
                                                 "lanes_user": "slotlanes"})
    assert r.status_code == 200 and "lanes_user" not in _slot(app, "slot-3")
    r = client.post("/admin/api/machines/slot-3/host", json={"lanes_user": "slotlanes"})
    assert r.status_code == 400 and "only a Windows slot" in r.text


def test_the_admin_account_is_never_the_lanes_account(app, client):
    _deployed(app)
    h = _enrol(client, _add_slot(client, os="windows", ssh_user="slotadmin"))
    r = client.post("/v1/foundry/secrets/ready", headers=h, json={"lanes_user": "SlotAdmin"})
    assert r.status_code == 400 and "must not be the administrator" in r.text
    assert "lanes_user" not in _slot(app)
    r = client.post("/admin/api/machines/slot-2/host", json={"lanes_user": "slotadmin"})
    assert r.status_code == 400 and "lanes_user" not in _slot(app)
    assert client.post("/admin/api/machines/slot-2/host",
                       json={"lanes_user": "slotlanes"}).status_code == 200


def test_the_ready_event_keeps_the_stored_state_with_a_note(app, client):
    _deployed(app)
    h = _enrol(client, _add_slot(client, os="windows", ssh_user="slotadmin"))
    _coordinator(app, "0.181.346")       # knows studio_gate, not lanes_user
    r = client.post("/v1/foundry/secrets/ready", headers=h,
                    json={"studio_gate": True, "lanes_user": "slotlanes"})
    assert r.status_code == 200 and _slot(app)["studio_gate"] is True
    ev = [e for e in app.state.services.machines.events() if e["event"] == "ready"][0]   # newest
    assert ev["detail"].startswith("Studio gate on; ") and "older than v0.181.347" in ev["detail"]


def test_the_setting_is_in_the_schema_the_page_and_the_installer():
    from foundry_automation import schema as SCH
    f = {x[0]: x for x in SCH.SLOT_FIELDS}["lanes_user"]
    assert f[1] == "str" and f[2] == ""
    SCH.slots_table("p", {"w": {"os": "windows", "host": "a@h", "lanes_user": "slotlanes"}})
    for bad in ("a@b", "x y", "-o", "a" * 21):
        try:
            SCH.slots_table("p", {"w": {"os": "windows", "host": "a@h", "lanes_user": bad}})
        except SCH.SettingsError as e:
            assert "lanes_user" in str(e)
        else:
            raise AssertionError(bad)
    page = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="mv-lanesuser"' in page and 'lanes_user: $("#mv-lanesuser", body).value.trim()' in page
    ps = (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")
    assert '"lanes_user": os.environ.get("LANES_USER", "")}, key=key)' in ps
    assert "$env:LANES_USER = $LanesUser" in ps


def _ps():
    return (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8").replace("\r\n", "\n")


def test_the_installer_keeps_the_lanes_keys_where_only_administrators_write():
    ps = _ps()
    # in ProgramData (administrators and SYSTEM), named for that account alone in sshd_config,
    # checked by sshd -t and put back on a refusal; never the account's own ~\.ssh
    assert '$lanesAk = "C:\\ProgramData\\ssh\\foundry_lanes_keys"' in ps
    assert '& icacls $lanesAk /inheritance:r /grant:r "*S-1-5-32-544:F" "*S-1-5-18:F" | Out-Null' in ps
    # v0.181.351: the name checked and lower case first ($sshLanes), the same Match block
    assert '"Match User $sshLanes`r`n"' in ps and "$sshLanes = $LanesUser.ToLowerInvariant()" in ps
    assert '"    AuthorizedKeysFile __PROGRAMDATA__/ssh/foundry_lanes_keys`r`n# foundry-lanes end`r`n"' in ps
    assert ps.index("[IO.File]::WriteAllText($sshdCfg, $cfgNew, $Utf8)") < \
        ps.index("& $sshdExe -t") < \
        ps.index("if ($cfgOld) { [IO.File]::WriteAllText($sshdCfg, $cfgOld, $Utf8) }") < \
        ps.index("Restart-Service sshd")
    assert '".ssh"' not in ps and "lanesSsh" not in ps


def test_the_installer_never_follows_a_link_the_lanes_account_planted():
    ps = _ps()
    lock = ps[ps.index("function Lock-LanesFolder"):ps.index("function Stop-SignInClientOf")]
    # no folder (so no junction) there: files read, added, replaced and removed; two calls (a
    # second /grant:r for the same account in one call replaced the first: review pass 2)
    # v0.181.351 (A-H2): /L on each, the link check again right before them
    assert '"*${Sid}:(CI)(RD,X,RA,REA,RC,S,WD)" /L | Out-Null' in lock
    assert '& icacls $Path /grant "*${Sid}:(OI)(IO)M" /L | Out-Null' in lock
    assert lock.index("(CI)(RD,X,RA,REA,RC,S,WD)") < lock.index("(OI)(IO)M")
    assert '/grant:r "*${Sid}:(OI)(IO)M"' not in lock
    assert "(OI)(CI)M" not in lock
    assert lock.index("Assert-NoReparse $Path") < lock.index("/setowner")
    # every recursive icacls in the installer passes /L (acts on a link, never its target)
    import re
    assert all("/L" in ln for ln in ps.splitlines() if re.search(r"icacls .*/T\b", ln)), \
        [ln for ln in ps.splitlines() if re.search(r"icacls .*/T\b", ln) and "/L" not in ln]
    root = ps.index('& icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q')
    walk = ps.rindex("{ Assert-NoReparse $d }", 0, root)
    assert ps[walk - 300:walk].count("Join-Path") == 5      # lanes, secrets, work, state, rokit (v0.181.353)
    wp = ps[ps.index("function Write-Private"):ps.index("function Lock-Folder")]
    assert wp.index("ReparsePoint") < wp.index("$fs.Write(")      # v0.181.351: a staged write
    # the lanes client replaces its secrets file (os.replace needs delete on it)
    assert 'Write-Private $store_file (@{ "foundry-client" = $vals } | ConvertTo-Json) $lanesAcct.Sid "M"' in ps


def test_the_installer_sets_the_relay_reader_on_an_upgraded_slot():
    ps = _ps()
    assert ('$studioChanged = Write-AccountSettings $studio $sw @("studio.mcp_relay", '
            '"studio.mcp_relay_file", "studio.mcp_relay_reader")') in ps
    # a changed Studio client settings file: that client starts again (when signed in), and
    # the relay file is waited for (written after the stop) before its reader is checked
    i = ps.index("} elseif ($studioChanged -or $studioStopped) {")
    assert ps.index("Stop-SignInClientOf $venv $studio.Sid", i) < \
        ps.index('Start-ScheduledTask -TaskName "Foundry Studio client"', i) < \
        ps.index("(Get-Item $relayFile).LastWriteTime -gt $tStop", i) < \
        ps.index("Test-Reader $relayFile $lanesAcct.Sid", i)


def test_the_installer_moves_foundry_itself_and_restarts_in_order():
    ps = _ps()
    # a running client cannot write C:\Foundry\app: stopped when idle, then the checkout here
    up = ps[ps.index("if ($running -and (Get-ExactTag $app)"):ps.index('Read-Pins (Join-Path $app')]
    assert up.index("' idle\"") < up.index("Stop-SignInClient $venv $lanesAcct.Sid") < \
        up.index('Stop-ScheduledTask -TaskName "Foundry lanes client"') < \
        up.index("$running = $false") < \
        up.index('checkout -q "v$version"')
    assert "workstation\", \"update\"" not in up
    # a restart ends the client's tree before its task
    r = ps[ps.index("$restart = $stoppedMine -or"):]
    r = r[r.index("if ($restart) {"):]
    assert r.index("Stop-SignInClient $venv $lanesAcct.Sid") < r.index("Stop-ScheduledTask")
    # Git 2.46 for safe.directory C:/Foundry/*, written by the lanes account itself (one line
    # however often it runs), and a broken .gitconfig never stops the run
    assert '[version]"2.46.0"' in ps and ps.index('[version]"2.46.0"') < ps.index('"C:/Foundry/*"')
    assert ('Invoke-AsAccount $lanesAcct @("config", "--global", "--replace-all", "safe.directory", '
            '"C:/Foundry/*", "^C:/Foundry/\\*$") $gitExe') in ps
    assert "git config --file" not in ps


def test_workstation_settings_force_sets_the_keys_the_installer_owns(tmp_path, monkeypatch):
    import json
    import tomllib
    from foundry_client.__main__ import main
    cfg = tmp_path / "client.toml"
    cfg.write_text('[components.kilo]\nenabled = false\n[components.coordinator]\nenabled = false\n'
                   '[studio]\nmcp_relay_reader = "S-1-5-21-1-2-3-500"\nmcp_relay_port = 5\n'
                   'title_match = "mine"\n', encoding="utf-8")
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(cfg))
    want = tmp_path / "w.json"
    want.write_text(json.dumps({"studio": {"mcp_relay_reader": "S-1-5-21-1-2-3-1002",
                                           "title_match": "[SLOT-", "mcp_relay": True}}),
                    encoding="utf-8")
    assert main(["workstation", "settings", "--settings", str(want)]) == 0
    got = tomllib.loads(cfg.read_text(encoding="utf-8"))["studio"]
    assert got["mcp_relay_reader"] == "S-1-5-21-1-2-3-500" and got["title_match"] == "mine"
    assert main(["workstation", "settings", "--settings", str(want), "--force",
                 "studio.mcp_relay_reader", "--force", "studio.not_in_the_file"]) == 0
    got = tomllib.loads(cfg.read_text(encoding="utf-8"))["studio"]
    assert got["mcp_relay_reader"] == "S-1-5-21-1-2-3-1002"  # forced
    assert got["title_match"] == "mine" and got["mcp_relay_port"] == 5   # an edit stays
    assert "not_in_the_file" not in got


# ------------------------------------------------------------------ review pass 2

def test_a_slot_move_keeps_lanes_user_only_for_coordinators_that_know_it():
    from foundry_router import slot_pool as RSP

    def svc(version):
        class Svc:
            class automation:
                @staticmethod
                def deployed(p):
                    return {"doc": {"settings": {}}}

            class control:
                @staticmethod
                def sources(projects):
                    return [{"kind": "coordinator", "fresh": True,
                             "detail": {"coordinator_version": version}}]
        return Svc
    m = {"name": "slot-w", "slot": "slot-w", "host": "slotadmin@10.0.0.7", "os": "windows"}
    have = {"host": "slotadmin@10.0.0.7", "os": "windows", "lanes_user": "slotlanes"}
    assert RSP.settings_for(svc("0.181.347"), m, have, "game")["lanes_user"] == "slotlanes"
    # an older coordinator would refuse the slot's settings (a key it does not know)
    assert "lanes_user" not in RSP.settings_for(svc("0.181.346"), m, have, "game")


def test_workstation_settings_reports_a_change(tmp_path, monkeypatch):
    import json
    from foundry_client.__main__ import main
    cfg = tmp_path / "client.toml"
    cfg.write_text('[components.kilo]\nenabled = false\n[components.coordinator]\nenabled = false\n',
                   encoding="utf-8")
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(cfg))
    want = tmp_path / "w.json"
    want.write_text(json.dumps({"studio": {"title_match": "[SLOT-"}}), encoding="utf-8")
    a = ["workstation", "settings", "--settings", str(want), "--report-change"]
    assert main(a) == 10                       # changed
    assert main(a) == 0                        # the same again: unchanged
    assert main(a[:-1]) == 0                   # without the flag: 0 either way


def test_the_installer_never_writes_in_another_accounts_profile():
    ps = _ps()
    # no path into the lanes or Studio account's profile, and no client run with its APPDATA
    assert "AppData\\Roaming" not in ps and "LANES_APPDATA" not in ps
    assert "Invoke-Client" not in ps and "FOUNDRY_CLIENT_CONFIG" not in ps
    # each account writes its own settings, in a one-shot task run as it (S4U, not elevated)
    f = ps[ps.index("function Invoke-AsAccount"):ps.index("function Write-AccountSettings")]
    assert "-LogonType S4U -RunLevel Limited" in f and "Unregister-ScheduledTask" in f
    w = ps[ps.index("function Write-AccountSettings"):ps.index("function New-Password")]
    assert '"--report-change"' in w and "Invoke-AsAccount $Acct $a" in w
    assert ps.count("Write-AccountSettings $lanesAcct $want") == 1
    assert ps.count("Write-AccountSettings $studio $sw") == 1


def test_the_installer_reads_a_one_shot_tasks_result_once_it_is_final():
    ps = _ps()
    f = ps[ps.index("function Invoke-AsAccount"):ps.index("function Write-AccountSettings")]
    # the state before the result in each round, then the result read again until it is not
    # 0x41301 (running) or 0x41303 (not yet run); a launch failure (0x8007...) is never [int]
    assert f.index("(Get-ScheduledTask -TaskName $tn).State") < f.index("$info = Get-ScheduledTaskInfo")
    assert "$r -ne 267009 -and $r -ne 267011" in f and "[int]$info" not in f
    w = ps[ps.index("function Write-AccountSettings"):ps.index("function Test-SlotIdle")]
    assert "$rc -ge 2147483648" in w and "Log on as a batch job" in w


def test_restarts_wait_for_an_idle_slot_and_a_move_stops_the_studio_client():
    ps = _ps()
    r = ps[ps.index("$restart = $stoppedMine -or"):ps.index("if ($restart) {")]
    assert "(Test-SlotIdle) -eq $false" in r and "$restart = $false" in r
    st = ps[ps.index("if ($studioChanged -and -not $studioStopped"):]
    assert st.index("(Test-SlotIdle) -eq $false") < st.index("Stop-SignInClientOf $venv $studio.Sid")
    up = ps[ps.index("if ($running -and (Get-ExactTag $app)"):ps.index('Read-Pins (Join-Path $app')]
    assert "Stop-SignInClient $venv $oldLanesSid" in up
    assert "$studioStopped = Stop-SignInClientOf $venv $studio.Sid" in up
    assert ps.index("$studioStopped = $false") < ps.index("\ntry {")


def test_the_installer_cleans_up_after_a_changed_lanes_account():
    ps = _ps()
    # slot.json keeps the old name until its grants are gone (a run stopped on the way does it
    # later), and they are removed below each folder too
    assert "if ($prevLanes) { $sj.lanes_user_prev = $prevLanes }" in ps
    assert ps.index('/remove:g "*$oldLanesSid" /T /L') < ps.index('$sj.Remove("lanes_user_prev")')
    assert "if ($known.lanes_user_prev) { $prevLanes = [string]$known.lanes_user_prev }" in ps
    assert "net user $prevLanes /active:no" in ps
    i = ps.index("if ($oldLanesSid) {\n        $mirrorsNow")
    assert i < ps.index('/remove:g "*$oldLanesSid" /T /L', i) < ps.index(" 8. ready", i)
    assert "foreach ($x in @($lanes, $workDir, $stateDir, $rokitHome, $sec, $keyFile" in ps[i:i + 400]
    # a slot installed before foundry-slot existed, with a client running: stop, never force
    up = ps[ps.index("if ($running -and (Get-ExactTag $app)"):ps.index('Read-Pins (Join-Path $app')]
    assert "has no foundry-slot to check it is idle" in up
    # a link under the lanes account's folders it shut administrators out of: taken back first
    nr = ps[ps.index("function Assert-NoReparse"):ps.index("function Lock-LanesFolder")]
    assert nr.index("GetFileSystemInfos()") < nr.index('/setowner "*S-1-5-32-544" /L')
    # \\?\ paths (a deep Packages tree), and only an access error is taken back
    assert '$full = "\\\\?\\" + $full' in nr and "catch [System.UnauthorizedAccessException]" in nr
