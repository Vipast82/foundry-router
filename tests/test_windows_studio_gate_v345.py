"""v0.181.345 (D49 W2): a Windows slot runs Studio gates only once its installer ran with
-StudioUser. The installer says so when it reports ready ({"studio_gate": true}), and the owner
can set it on Access -> Machines (the slot's Settings). It is kept only while on, and only for
coordinators that know it (an older one refuses a slot with a key it does not know)."""
from pathlib import Path

from tests.test_machines_install import _add_slot, _deployed

ROOT = Path(__file__).resolve().parents[1]


def _svc(app):
    return app.state.services


def _slot(app, name="slot-2"):
    return _svc(app).automation.deployed("animaluprising")["doc"]["settings"]["slots"][name]


def _enrol(client, r):
    code = r.json()["code"]
    e = client.post("/v1/foundry/enroll", json={"code": code}).json()
    return {"Authorization": f"Bearer {e['key']}"}


def _coordinator(app, version):
    _svc(app).control.heartbeat({"source": {"id": "coordinator:ws", "kind": "coordinator",
                                            "version": version}, "contract": "foundry.cc.v1",
                                 "coordinator_version": version, "features": ["slot_pool"],
                                 "projects": ["animaluprising"]},
                                {"client_id": "coord", "projects": []})


def test_a_windows_slots_installer_reports_its_studio_gate_at_ready(app, client):
    _deployed(app)
    h = _enrol(client, _add_slot(client, os="windows", ssh_user="slotadmin"))
    r = client.post("/v1/foundry/secrets/ready", headers=h, json={"studio_gate": True})
    assert r.status_code == 200 and r.json()["studio_gate"] is True, r.text
    assert _slot(app)["enabled"] is True and _slot(app)["studio_gate"] is True
    # run again without -StudioUser: the key goes (a missing key is off)
    r = client.post("/v1/foundry/secrets/ready", headers=h, json={"studio_gate": False})
    assert r.status_code == 200 and "studio_gate" not in _slot(app)
    # an installer older than this release sends no body: nothing else changes
    r = client.post("/v1/foundry/secrets/ready", headers=h)
    assert r.status_code == 200 and "studio_gate" not in r.json()
    # a coordinator older than this release would refuse the key: left off, said why
    _coordinator(app, "0.181.344")
    r = client.post("/v1/foundry/secrets/ready", headers=h, json={"studio_gate": True})
    assert r.status_code == 200 and "studio_gate" not in _slot(app)
    assert "older than v0.181.345" in r.json()["note"] and r.json()["studio_gate"] is False
    _coordinator(app, "0.181.345")
    r = client.post("/v1/foundry/secrets/ready", headers=h, json={"studio_gate": True})
    assert _slot(app)["studio_gate"] is True and "note" not in r.json()


def test_a_linux_slots_ready_ignores_the_flag(app, client):
    _deployed(app)
    h = _enrol(client, client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-3", "ip": "192.168.0.53"}))
    r = client.post("/v1/foundry/secrets/ready", headers=h, json={"studio_gate": True})
    assert r.status_code == 200 and "studio_gate" not in _slot(app, "slot-3")
    assert _slot(app, "slot-3")["enabled"] is True


def test_the_owner_sets_the_studio_gate_in_the_slots_settings(app, client):
    _deployed(app)
    _add_slot(client, os="windows", ssh_user="slotadmin")
    r = client.post("/admin/api/machines/slot-2/host", json={"studio_gate": True})
    assert r.status_code == 200 and r.json()["vnc"]["studio_gate"] is True, r.text
    assert _slot(app)["studio_gate"] is True
    listed = {x["name"]: x for x in client.get("/admin/api/machines").json()["machines"]}
    assert listed["slot-2"]["vnc"]["studio_gate"] is True
    r = client.post("/admin/api/machines/slot-2/host", json={"studio_gate": False})
    assert r.status_code == 200 and "studio_gate" not in _slot(app)
    _coordinator(app, "0.181.344")
    r = client.post("/admin/api/machines/slot-2/host", json={"studio_gate": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "old_coordinator"
    # a Linux slot has no such switch
    client.post("/admin/api/machines", json={"kind": "slot", "project": "animaluprising",
                                             "slot": "slot-3", "ip": "192.168.0.53"})
    r = client.post("/admin/api/machines/slot-3/host", json={"studio_gate": True})
    assert r.status_code == 400 and "only a Windows slot" in r.text


def test_the_setting_is_in_the_schema_the_page_and_the_installer():
    from foundry_automation import schema as SCH
    f = {x[0]: x for x in SCH.SLOT_FIELDS}["studio_gate"]
    assert f[1] == "bool" and f[2] is False
    page = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="mv-studiogate"' in page and 'studio_gate: $("#mv-studiogate", body).checked' in page
    ps = (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")
    assert 'body={"studio_gate": os.environ.get("STUDIO_GATE") == "1",' in ps   # v0.181.347: +lanes_user
    assert '$env:STUDIO_GATE = if ($studioReady) { "1" } else { "0" }' in ps
    # only with the Studio account set up, its place named and its relay file written
    assert ps.index("$studioReady = $false") < ps.index("$studioReady = $true") < \
        ps.index('$env:STUDIO_GATE = if')
    # v0.181.347 (D60): and readable by the lanes account
    assert '} elseif ($sw.studio.auto_reopen -and (Test-Path $relayFile)) {\n' \
        "            $studioReady = $true" in ps
    assert ps.index("-not (Test-Reader $relayFile $lanesAcct.Sid)") < ps.index("$studioReady = $true")


def test_the_add_routes_never_take_the_studio_gate(app, client):
    _deployed(app)
    assert _add_slot(client, os="windows", ssh_user="slotadmin", studio_gate=True).status_code == 200
    assert "studio_gate" not in _slot(app)
    r = client.post("/admin/api/machines", json={"kind": "slot", "project": "animaluprising",
                                                 "slot": "slot-3", "ip": "192.168.0.53",
                                                 "studio_gate": False})
    assert r.status_code == 200 and "studio_gate" not in _slot(app, "slot-3")
