"""v0.181.343 (Windows slot parity D49, W1): Access -> Machines for a Windows slot: its desktop
is reached with Remote Desktop (no noVNC link), and a Windows machine holds one slot."""
from pathlib import Path

from tests.test_machines_install import _add_slot, _deployed

ROOT = Path(__file__).resolve().parents[1]


def test_a_windows_slot_shows_remote_desktop_and_a_linux_slot_novnc(app, client):
    _deployed(app)
    r = _add_slot(client, os="windows", ssh_user="slotadmin")
    assert r.status_code == 200, r.text
    v = r.json()["machine"]["vnc"]
    assert v["windows"] is True and v["rdp"] == "192.168.0.52" and v["url"] == ""
    listed = {x["name"]: x for x in client.get("/admin/api/machines").json()["machines"]}
    assert listed["slot-2"]["vnc"]["rdp"] == "192.168.0.52"
    lin = client.post("/admin/api/machines", json={"kind": "slot", "project": "animaluprising",
                                                   "slot": "slot-3", "ip": "192.168.0.53"})
    v = lin.json()["machine"]["vnc"]
    assert "windows" not in v and v["url"] == "http://192.168.0.53:6080/"


def test_a_windows_machine_holds_one_slot(app, client):
    _deployed(app)
    assert _add_slot(client, os="windows", ssh_user="slotadmin").status_code == 200
    r = client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-3", "ip": "192.168.0.52",
        "os": "windows", "ssh_user": "slotadmin"})
    assert r.status_code == 409 and "already holds Windows slot slot-2" in r.text
    # nor a Linux slot on the Windows machine's address
    r = client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-3", "ip": "192.168.0.52"})
    assert r.status_code == 409 and "already holds Windows slot slot-2" in r.text
    # the same slot added again (a new code) and a Linux slot on another address are fine
    assert _add_slot(client, os="windows", ssh_user="slotadmin").status_code == 200
    assert client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-4",
        "ip": "192.168.0.54"}).status_code == 200
    # and no Windows slot on an address that holds Linux slots
    r = client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-5", "ip": "192.168.0.54",
        "os": "windows", "ssh_user": "slotadmin"})
    assert r.status_code == 409 and "already holds slot slot-4" in r.text


def test_the_machines_page_draws_the_remote_desktop_hint():
    s = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "if (v.windows) return `<span title=\"Open Remote Desktop" in s
    assert "<code>${esc(v.rdp)}</code>" in s


def test_the_settings_modal_has_no_vnc_rows_for_a_windows_slot():
    s = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "const win = !!v.windows;" in s
    assert "${win ? `<h4>Desktop</h4>" in s
    # v0.181.345: a Windows slot's save sends its Studio gate switch, no VNC keys
    # v0.181.347: and its lanes account (D60)
    assert ('const hb = {...(win ? {studio_gate: $("#mv-studiogate", body).checked, '
            'lanes_user: $("#mv-lanesuser", body).value.trim()} : {vnc_lan:') in s
