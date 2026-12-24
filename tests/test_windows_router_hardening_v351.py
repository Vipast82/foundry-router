"""v0.181.351 (Windows slot hardening, router side).

- A Windows slot's lanes account never reads the slot key: the installer (as the admin, with
  the slot key) asks POST /v1/foundry/secrets/lanes-key for a LANES KEY. It has the secrets
  scope and the slot key's projects, slots and owner, and it only pulls: every route but
  GET /v1/foundry/secrets/bundle refuses it (client_auth, centrally). It follows the slot key
  (Revoke, Delete, a new code, a move, an owner change, a changed lanes account).
- /ready (C-1, C-3): the slot key stores the lanes account only when none is stored, and
  never switches the slot on again when an admin switched it off.
- /host-keys (C-2): a Windows slot's first host keys are stored; a change waits for an admin
  (never used; Fleet warns) and is accepted or discarded on Access -> Machines.
- C-8: the Studio password's facts need an admin, as its value does (and the operator chat
  never reads them).
- Review fixes: the enrol and repair answers name the admin account (ssh_user); Fleet warns
  about a Windows slot's missing or disabled lanes key; a lanes key is known by its mark only;
  an admin's switch-off is a marker on the machine (no settings history is read); a Windows
  /ready that changes nothing writes no settings revision.
A Linux slot's /ready and /host-keys are unchanged."""
import json
from pathlib import Path

from foundry_router import chat_router_tools as CRT
from foundry_router import client_auth
from foundry_router import machines as M
from foundry_router.client_keys import hash_key
from tests.test_isolation_v317 import PW
from tests.test_machines_install import _add_slot, _deployed
from tests.test_slot_ssh import _pub
from tests.test_windows_studio_gate_v345 import _enrol, _slot

ROOT = Path(__file__).resolve().parents[1]
READY = "/v1/foundry/secrets/ready"
LK = "/v1/foundry/secrets/lanes-key"
BUNDLE = "/v1/foundry/secrets/bundle?project=animaluprising&slot=slot-2"
ADMIN_KEY = "fnd_admin351_key_1234567890"
ADMIN = {"Authorization": "Bearer " + ADMIN_KEY}


def _svc(app):
    return app.state.services


def _clients(app):
    return {c.name: c for c in _svc(app).config_store.config.clients}


def _add_client(app, name, key, scopes, **kw):
    def add(raw):
        raw["clients"] = (raw.get("clients") or []) + [{
            "name": name, "key_hash": hash_key(key), "scopes": scopes, "enabled": True, **kw}]
    _svc(app).config_store.save(add)


def _edit_client(app, name, **kw):
    def edit(raw):
        for c in raw.get("clients") or []:
            if c.get("name") == name:
                c.update(kw)
    _svc(app).config_store.save(edit)


def _bearer(k):
    return {"Authorization": "Bearer " + k}


def _windows(app, client, ready=True):
    """An enrolled Windows slot-2 (admin slotadmin) that reported ready with lanes account
    slotlanes -> its slot key's headers."""
    _deployed(app)
    h = _enrol(client, _add_slot(client, os="windows", ssh_user="slotadmin"))
    if ready:
        r = client.post(READY, headers=h, json={"studio_gate": False, "lanes_user": "slotlanes"})
        assert r.status_code == 200, r.text
    return h


def _lanes_key(client, h):
    r = client.post(LK, headers=h)
    assert r.status_code == 200, r.text
    assert r.headers.get("cache-control") == "no-store"
    return r.json()


def _refused(r):
    assert r.status_code == 403, (r.status_code, r.text)
    err = r.json()["error"]
    assert err["code"] == "lanes_key" and M.LANES_KEY_ONLY in err["message"], err
    return err


# ------------------------------------------------------------------------- the lanes key

def test_the_installer_gets_a_lanes_key_that_only_pulls(app, client):
    h = _windows(app, client, ready=False)
    # no lanes account stored yet: no lanes key
    r = client.post(LK, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_lanes_user", r.text
    assert client.post(READY, headers=h, json={"lanes_user": "slotlanes"}).status_code == 200
    out = _lanes_key(client, h)
    key = out["key"]
    assert key.startswith("fnd_") and out["name"] == "slot-2-lanes" and out["rotated"] is False
    assert out["lanes_user"] == "slotlanes"
    c = _clients(app)["slot-2-lanes"]
    sk = _clients(app)["slot-2"]
    # only its hash is kept; the slot key's projects and slots; secrets only; marked
    assert c.key is None and c.key_hash == hash_key(key) and c.enabled
    assert c.scopes == ["secrets"] and c.projects == sk.projects == ["animaluprising"]
    assert c.slots == sk.slots == ["slot-2"] and M.LANES_KEY_NOTE in c.note
    ev = _svc(app).machines.events(50)
    assert any(e["event"] == "lanes_key_made" for e in ev)
    assert key not in json.dumps(ev)
    # it pulls the slot's bundle (its settings too)
    lk = _bearer(key)
    r = client.get(BUNDLE, headers=lk)
    assert r.status_code == 200, r.text
    assert r.json()["config"]["lanes_user"] == "slotlanes"
    # and nothing else: the slot routes, the bundle written to, any other scope's route
    _refused(client.post(READY, headers=lk, json={"lanes_user": "slotadmin2"}))
    _refused(client.post("/v1/foundry/secrets/host-keys", headers=lk, json={"keys": [_pub(9)]}))
    _refused(client.get("/v1/foundry/secrets/enrollment", headers=lk))
    _refused(client.get("/v1/foundry/secrets/authorized-keys", headers=lk))
    _refused(client.post(LK, headers=lk))
    _refused(client.post("/v1/foundry/secrets/bundle?project=animaluprising&slot=slot-2",
                         headers=lk))
    _refused(client.get("/admin/api/machines", headers=lk))
    _refused(client.post("/v1/foundry/control/studio-password", headers=lk, json={}))
    _refused(client.post("/v1/chat/completions", headers=lk, json={}))
    _refused(client.get("/health", headers=lk))
    # nothing the lanes key sent changed the slot
    assert _slot(app)["lanes_user"] == "slotlanes"
    assert M.Machines.host_keys(_svc(app).machines, "slot-2") == []


def test_scopes_an_edit_gives_the_lanes_key_never_count(app, client):
    h = _windows(app, client)
    key = _lanes_key(client, h)["key"]
    _edit_client(app, "slot-2-lanes", scopes=["secrets", "admin", "orchestration", "inference"])
    who, _ = client_auth.identify(_svc(app).config_store.config,
                                  {"authorization": "Bearer " + key})
    assert who["scopes"] == ["secrets"] and who["lanes_key"] is True
    _refused(client.get("/admin/api/machines", headers=_bearer(key)))
    _refused(client.post("/v1/foundry/control/workstation-active", headers=_bearer(key),
                         json={"project": "animaluprising", "name": "x"}))
    assert client.get(BUNDLE, headers=_bearer(key)).status_code == 200


def test_a_new_lanes_key_revokes_the_old_one(app, client):
    h = _windows(app, client)
    old = _lanes_key(client, h)["key"]
    new = _lanes_key(client, h)
    assert new["rotated"] is True and new["key"] != old
    assert client.get(BUNDLE, headers=_bearer(old)).status_code == 401
    assert client.get(BUNDLE, headers=_bearer(new["key"])).status_code == 200
    assert [c for c in _clients(app) if c == "slot-2-lanes"] == ["slot-2-lanes"]
    assert any(e["event"] == "lanes_key_rotated" for e in _svc(app).machines.events(50))


def test_only_a_windows_slots_own_key_gets_one(app, client):
    _deployed(app)
    lin = _enrol(client, client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-3", "ip": "192.168.0.53"}))
    r = client.post(LK, headers=lin)
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_windows"
    _add_client(app, "other-secrets", "fnd_other351_secrets_key_12", ["secrets"],
                projects=["animaluprising"])
    assert client.post(LK, headers=_bearer("fnd_other351_secrets_key_12")).status_code == 403
    assert client.post(LK).status_code == 401
    # a key of that name that is not a lanes key is never replaced
    h = _windows(app, client)
    _add_client(app, "slot-2-lanes", "fnd_squat351_key_123456789", ["inference"])
    r = client.post(LK, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "name_taken"


def test_a_lanes_key_is_known_by_its_mark_only(app, client):
    h = _windows(app, client)
    svc = _svc(app)
    # named like slot-2's lanes key, but not marked: an ordinary key (its own scopes)
    _add_client(app, "slot-2-lanes", "fnd_squat351_key_123456789", ["secrets"],
                projects=["animaluprising"], slots=["slot-2"])
    who, _ = client_auth.identify(svc.config_store.config,
                                  {"authorization": "Bearer fnd_squat351_key_123456789"})
    assert "lanes_key" not in who and who["scopes"] == ["secrets"]
    assert M.lanes_key_slot_key(svc, "slot-2-lanes")[0] is False
    r = client.post(READY, headers=_bearer("fnd_squat351_key_123456789"), json={})
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"   # not lanes_key
    # it never gets the slot key's projects (an ordinary key keeps its own)
    _edit_client(app, "slot-2-lanes", projects=[])
    assert client.get(BUNDLE, headers=_bearer("fnd_squat351_key_123456789")).status_code == 403
    _edit_client(app, "slot-2-lanes", note=M.LANES_KEY_NOTE + " (by hand)")
    # marked by hand: a lanes key, but bound to no slot key value, so refused
    r = client.get(BUNDLE, headers=_bearer("fnd_squat351_key_123456789"))
    assert r.status_code == 403 and r.json()["error"]["code"] == "lanes_key"
    # the router's own lanes key replaces nothing that is not marked
    _edit_client(app, "slot-2-lanes", note="mine")
    assert client.post(LK, headers=h).json()["error"]["code"] == "name_taken"


def test_add_refuses_names_that_take_a_lanes_keys_name(app, client):
    _lanes_key(client, _windows(app, client))
    # a new slot named <existing slot>-lanes
    r = client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-2-lanes",
        "ip": "192.168.0.60"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "name_taken", r.text
    assert "slot-2's lanes key" in r.json()["error"]["message"]
    # a new slot whose <name>-lanes is taken by a key that is not its lanes key (an ordinary
    # one, or one marked by hand: a new slot has no lanes key yet)
    for note in ("", M.LANES_KEY_NOTE):
        _add_client(app, "slot-5-lanes", "fnd_taken351_key_12345678" + str(len(note)),
                    ["inference"], note=note)
        r = client.post("/admin/api/machines", json={
            "kind": "slot", "project": "animaluprising", "slot": "slot-5",
            "ip": "192.168.0.61", "os": "windows", "ssh_user": "slotadmin"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "name_taken", r.text
        assert _svc(app).machines.get("slot-5") is None
        def drop(raw):
            raw["clients"] = [c for c in raw["clients"] if c.get("name") != "slot-5-lanes"]
        _svc(app).config_store.save(drop)
    # re-adding slot-2 (to reinstall it) beside its own lanes key is fine
    r = _add_slot(client, os="windows", ssh_user="slotadmin")
    assert r.status_code == 200, r.text


def test_the_lanes_key_follows_the_slot_key(app, client):
    h = _windows(app, client)
    key = _lanes_key(client, h)["key"]
    lk = _bearer(key)
    # the slot key's projects at every pull (a move narrows them)
    _deployed(app, "othergame")
    _edit_client(app, "slot-2", projects=["othergame"])
    assert client.get(BUNDLE, headers=lk).status_code == 403
    assert client.get("/v1/foundry/secrets/bundle?project=othergame&slot=slot-2",
                      headers=lk).status_code == 200
    _edit_client(app, "slot-2", projects=["animaluprising"])
    # the slot pool's move narrows it too (Access -> Clients & Keys shows it)
    from foundry_router import slot_pool as SP
    changed = SP.narrow_keys(_svc(app), _svc(app).machines.get("slot-2"), "othergame", "t")
    assert "slot-2-lanes" in changed and _clients(app)["slot-2-lanes"].projects == ["othergame"]
    _edit_client(app, "slot-2", projects=["animaluprising"])
    _edit_client(app, "slot-2-lanes", projects=["animaluprising"])
    # a slot key turned off: the lanes key with it
    _edit_client(app, "slot-2", enabled=False)
    r = client.get(BUNDLE, headers=lk)
    assert r.status_code == 403 and "revoked" in r.json()["error"]["message"]
    _edit_client(app, "slot-2", enabled=True)
    # another owner on the slot key: refused until the installer makes a new one
    _edit_client(app, "slot-2", owner="son")
    r = client.get(BUNDLE, headers=lk)
    assert r.status_code == 403 and "changed owner" in r.json()["error"]["message"]
    _edit_client(app, "slot-2", owner="")
    assert client.get(BUNDLE, headers=lk).status_code == 200
    # Revoke disables it
    assert client.post("/admin/api/machines/slot-2/revoke").status_code == 200
    assert _clients(app)["slot-2-lanes"].enabled is False
    assert client.get(BUNDLE, headers=lk).status_code == 401


def test_rotating_the_slot_key_revokes_the_lanes_key(app, client):
    h = _windows(app, client)
    key = _lanes_key(client, h)["key"]
    lk = _bearer(key)
    assert M.LANES_KEY_NOTE in _clients(app)["slot-2-lanes"].note
    assert "bound to slot key " in _clients(app)["slot-2-lanes"].note
    assert client.get(BUNDLE, headers=lk).status_code == 200
    # Access -> Clients & Keys -> rotate the slot key
    r = client.post("/admin/api/setup/clients/slot-2/rotate")
    assert r.status_code == 200, r.text
    new_slot = _bearer(r.json()["key"])
    m = {x["name"]: x for x in client.get("/admin/api/machines").json()["machines"]}["slot-2"]
    assert m["lanes_key"] == "disabled"
    r = client.get(BUNDLE, headers=lk)
    assert r.status_code == 403 and "rotated" in r.json()["error"]["message"], r.text
    # disabled as Revoke does; it stays so
    assert _clients(app)["slot-2-lanes"].enabled is False
    assert any(e["event"] == "lanes_key_revoked" for e in _svc(app).machines.events(50))
    assert client.get(BUNDLE, headers=lk).status_code == 401
    # the installer, run again with the new slot key, makes a new one that works
    out = _lanes_key(client, new_slot)
    assert out["rotated"] is True
    assert client.get(BUNDLE, headers=_bearer(out["key"])).status_code == 200
    page = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "the slot's lanes key (${n}-lanes) stops working too" in page


def test_an_owner_change_of_the_slot_key_revokes_the_lanes_key(app, client):
    from foundry_router import owners as O
    h = _windows(app, client)
    _lanes_key(client, h)
    for name, role in (("victor", "admin"), ("son", "user")):
        r = client.post("/admin/api/users", json={"name": name, "role": role, "password": PW})
        assert r.status_code == 200, r.text
    before = _clients(app)["slot-2-lanes"].key_hash
    O._SLOT_MOVE.on = True                  # as the slot pool's move does
    try:
        O.set_owner(_svc(app), "client", "slot-2", "son", "test")
    finally:
        O._SLOT_MOVE.on = False
    c = _clients(app)["slot-2-lanes"]
    assert c.owner == "son" and c.enabled is False and c.key_hash != before


def test_a_new_code_a_removal_and_a_changed_lanes_account_drop_it(app, client):
    h = _windows(app, client)
    _lanes_key(client, h)
    # an admin changes the lanes account: the old account may hold the key
    r = client.post("/admin/api/machines/slot-2/host", json={"lanes_user": "newlanes"})
    assert r.status_code == 200, r.text
    assert "slot-2-lanes" not in _clients(app)
    assert any(e["event"] == "lanes_key_revoked" for e in _svc(app).machines.events(50))
    # the installer, run again with the new account, gets a new one
    assert client.post(READY, headers=h, json={"lanes_user": "newlanes"}).status_code == 200
    _lanes_key(client, h)
    # a new code: the new slot key revokes it
    code = client.post("/admin/api/machines/slot-2/code").json()["code"]
    h2 = _bearer(client.post("/v1/foundry/enroll", json={"code": code}).json()["key"])
    assert "slot-2-lanes" not in _clients(app)
    _lanes_key(client, h2)
    # Delete removes it
    assert client.delete("/admin/api/machines/slot-2").status_code == 200
    assert "slot-2-lanes" not in _clients(app)


def test_the_machines_page_shows_the_lanes_key_and_it_is_on_the_keys_card(app, client):
    h = _windows(app, client)
    m = {x["name"]: x for x in client.get("/admin/api/machines").json()["machines"]}["slot-2"]
    assert m["lanes_key"] == "none"
    _lanes_key(client, h)
    m = {x["name"]: x for x in client.get("/admin/api/machines").json()["machines"]}["slot-2"]
    assert m["lanes_key"] == "enabled"
    keys = client.get("/admin/api/setup/clients").text
    assert "slot-2-lanes" in keys and M.LANES_KEY_NOTE in keys


# ------------------------------------------------------------------------- /ready

def test_ready_stores_the_lanes_account_only_once(app, client):
    h = _windows(app, client)
    r = client.post(READY, headers=h, json={"lanes_user": "otherlanes"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "lanes_user_locked"
    assert ("the lanes account is changed on Access → Machines by an admin"
            in r.json()["error"]["message"])
    assert _slot(app)["lanes_user"] == "slotlanes"
    # the whole ready is refused: nothing else it sent was stored
    r = client.post(READY, headers=h, json={"lanes_user": "otherlanes", "studio_gate": True})
    assert r.status_code == 409 and "studio_gate" not in _slot(app)
    for same in ("slotlanes", "SLOTLANES"):
        r = client.post(READY, headers=h, json={"lanes_user": same})
        assert r.status_code == 200 and r.json()["lanes_user"] == "slotlanes", r.text
    assert any(e["event"] == "ready_refused" for e in _svc(app).machines.events(50))
    # an admin changes it on Access -> Machines; the installer then reports the new one
    assert client.post("/admin/api/machines/slot-2/host",
                       json={"lanes_user": "otherlanes"}).status_code == 200
    assert client.post(READY, headers=h, json={"lanes_user": "otherlanes"}).status_code == 200
    assert _slot(app)["lanes_user"] == "otherlanes"


def test_ready_keeps_an_admins_switch_off(app, client):
    h = _windows(app, client)
    svc = _svc(app)
    assert _slot(app)["enabled"] is True
    assert svc.machines.switched_off("slot-2") is None
    svc.automation.put_slot("animaluprising", "slot-2", {"enabled": False}, "user:victor",
                            note="switched off by hand")
    # the switch-off is a marker on the machine
    mark = svc.machines.switched_off("slot-2")
    assert mark["actor"] == "user:victor" and mark["rev"] and mark["ts"]
    r = client.post(READY, headers=h, json={"studio_gate": True})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["enabled"] is False and out["switched_off_by"] == "user:victor"
    assert "stays switched off" in out["note"] and "user:victor" in out["note"]
    assert f"(rev {mark['rev']})" in out["note"]
    # studio_gate stays reportable while it is off
    assert _slot(app)["enabled"] is False and _slot(app)["studio_gate"] is True
    ev = [e for e in svc.machines.events(20) if e["event"] == "ready"][0]
    assert "user:victor" in ev["detail"]
    # the admin switches it on again: the marker goes, ready keeps it on
    svc.automation.put_slot("animaluprising", "slot-2", {"enabled": True}, "user:victor")
    assert svc.machines.switched_off("slot-2") is None
    r = client.post(READY, headers=h, json={})
    assert r.status_code == 200 and r.json()["enabled"] is True and _slot(app)["enabled"] is True
    # Add again (to reinstall it) switches it off for its installer: ready switches it on
    svc.automation.put_slot("animaluprising", "slot-2", {"enabled": False}, "user:victor")
    assert svc.machines.switched_off("slot-2")["actor"] == "user:victor"
    assert _add_slot(client, os="windows", ssh_user="slotadmin").status_code == 200
    assert svc.machines.switched_off("slot-2") is None
    r = client.post(READY, headers=h, json={})
    assert r.status_code == 200 and _slot(app)["enabled"] is True


def test_the_settings_pages_save_marks_the_switch_off(app, client):
    h = _windows(app, client)
    svc = _svc(app)
    A = "/admin/api/automation/projects/animaluprising"
    H = {"X-Foundry-Automation": "1", "X-Foundry-Actor": "victor"}

    def save(enabled):
        d = client.get(A + "/draft").json()
        doc = d["doc"]
        doc["settings"]["slots"]["slot-2"]["enabled"] = enabled
        put = client.put(A + "/draft", headers=H, json={"doc": doc, "etag": d["etag"]})
        assert put.status_code == 200, put.text
        r = client.post(A + "/deploy", headers=H, json={"etag": put.json()["etag"]})
        assert r.status_code == 200, r.text
        return r.json()["rev"]

    rev = save(False)
    assert svc.machines.switched_off("slot-2") == {
        "actor": "victor", "ts": svc.machines.switched_off("slot-2")["ts"], "rev": rev}
    r = client.post(READY, headers=h, json={})
    assert r.json()["enabled"] is False and r.json()["switched_off_by"] == "victor"
    save(True)
    assert svc.machines.switched_off("slot-2") is None
    # a rollback to the switched-off revision marks it again
    r = client.post(A + "/rollback", headers=H, json={"rev": rev})
    assert r.status_code == 200, r.text
    assert svc.machines.switched_off("slot-2")["actor"] == "victor"
    assert client.post(READY, headers=h, json={}).json()["enabled"] is False


def test_ready_reads_no_settings_history_and_a_failed_read_keeps_it_off(app, client,
                                                                        monkeypatch):
    h = _windows(app, client)
    svc = _svc(app)
    svc.automation.put_slot("animaluprising", "slot-2", {"enabled": False}, "user:victor")

    def no_history(*a, **k):
        raise AssertionError("ready read the settings history")
    monkeypatch.setattr(svc.automation, "revisions", no_history)
    monkeypatch.setattr(svc.automation, "revision", no_history)
    assert client.post(READY, headers=h, json={}).json()["enabled"] is False
    # switched on and off again, the marker cleared: only the failed read keeps it off
    svc.automation.put_slot("animaluprising", "slot-2", {"enabled": True}, "user:victor")
    svc.automation.put_slot("animaluprising", "slot-2", {"enabled": False}, "user:victor")
    svc.machines.clear_switched_off("slot-2")

    def broken(name):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(svc.machines, "switched_off", broken)
    r = client.post(READY, headers=h, json={})
    assert r.status_code == 200 and r.json()["enabled"] is False, r.text
    assert "could not be read" in r.json()["note"] and _slot(app)["enabled"] is False


def test_a_windows_slot_added_or_moved_in_switched_off_is_switched_on(app, client):
    h = _windows(app, client, ready=False)
    svc = _svc(app)
    # a slot that arrived switched off (a move from a project without its settings): it was
    # never on in this project, so nobody switched it off
    orig = dict(_slot(app))
    assert orig["enabled"] is False
    svc.automation.put_slot("animaluprising", "slot-2", None, "slot-pool")
    svc.automation.put_slot("animaluprising", "slot-2", orig, "slot-pool")
    assert svc.machines.switched_off("slot-2") is None
    r = client.post(READY, headers=h, json={"lanes_user": "slotlanes"})
    assert r.status_code == 200 and r.json()["enabled"] is True and _slot(app)["enabled"] is True


def test_a_windows_ready_that_changes_nothing_writes_no_revision(app, client):
    h = _windows(app, client)
    svc = _svc(app)
    body = {"studio_gate": False, "lanes_user": "slotlanes"}
    before = svc.automation.deployed("animaluprising")["rev"]
    r = client.post(READY, headers=h, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["unchanged"] is True and r.json()["settings_rev"] == before
    assert svc.automation.deployed("animaluprising")["rev"] == before
    ev = [e for e in svc.machines.events(20) if e["event"] == "ready"][0]
    assert "nothing changed" in ev["detail"]
    # kept off by an admin, with nothing new: no revision either
    svc.automation.put_slot("animaluprising", "slot-2", {"enabled": False}, "user:victor")
    before = svc.automation.deployed("animaluprising")["rev"]
    r = client.post(READY, headers=h, json=body)
    assert r.json()["enabled"] is False and r.json()["unchanged"] is True
    assert svc.automation.deployed("animaluprising")["rev"] == before
    # a change still writes one
    r = client.post(READY, headers=h, json={"studio_gate": True})
    assert "unchanged" not in r.json()
    assert svc.automation.deployed("animaluprising")["rev"] == before + 1


def test_a_linux_slots_ready_is_unchanged(app, client):
    _deployed(app)
    svc = _svc(app)
    h = _enrol(client, client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-3", "ip": "192.168.0.53"}))
    assert client.post(READY, headers=h).status_code == 200
    svc.automation.put_slot("animaluprising", "slot-3", {"enabled": False}, "user:victor")
    r = client.post(READY, headers=h, json={"lanes_user": "x", "studio_gate": True})
    assert r.status_code == 200 and "enabled" not in r.json()
    s = svc.automation.deployed("animaluprising")["doc"]["settings"]["slots"]["slot-3"]
    assert s["enabled"] is True and "lanes_user" not in s and "studio_gate" not in s


# ------------------------------------------------------------------------- host keys

def test_a_windows_slots_changed_host_keys_wait_for_an_admin(app, client):
    h = _windows(app, client)
    svc = _svc(app)
    _add_client(app, "adm", ADMIN_KEY, ["admin"])
    first = [_pub(5, comment="root@win"), _pub(6, "ssh-rsa", "root@win")]
    r = client.post("/v1/foundry/secrets/host-keys", headers=h, json={"keys": first})
    assert r.status_code == 200 and "pending" not in r.json(), r.text
    accepted = sorted(" ".join(k.split()[:2]) for k in first)
    assert svc.machines.host_keys("slot-2") == accepted
    # the same keys again: nothing waits
    r = client.post("/v1/foundry/secrets/host-keys", headers=h, json={"keys": first})
    assert "pending" not in r.json() and svc.machines.pending_host_keys("slot-2") == []
    # a change: kept aside, never used
    new = [_pub(7, comment="evil")]
    r = client.post("/v1/foundry/secrets/host-keys", headers=h, json={"keys": new})
    assert r.status_code == 200 and r.json()["pending"] is True
    assert svc.machines.host_keys("slot-2") == accepted
    blob = new[0].split()[1]
    assert svc.machines.pending_host_keys("slot-2") == [" ".join(new[0].split()[:2])]
    ev = [e for e in svc.machines.events(50) if e["event"] == "slot_host_keys_changed"]
    assert ev and M.fingerprint(new[0]) in ev[0]["detail"]
    assert blob not in json.dumps(svc.machines.events(200))       # never the keys' text
    # the coordinator keeps the accepted ones
    assert [x["host_keys"] for x in M.slot_hosts(svc) if x["machine"] == "slot-2"] == [accepted]
    # the page shows the fingerprints; Fleet warns
    m = {x["name"]: x for x in client.get("/admin/api/machines").json()["machines"]}["slot-2"]
    assert [k["fingerprint"] for k in m["host_keys_pending"]] == [M.fingerprint(new[0])]
    assert blob not in json.dumps(m)
    fleet = client.get("/admin/api/fleet").json()
    w = [x for x in fleet["warnings"] if x["kind"] == "slot_host_keys_pending"]
    assert w and w[0]["machine"] == "slot-2" and blob not in json.dumps(fleet)
    # accepting: an admin's key or session only (here /admin is open), never the operator
    # chat's in-process admin calls, and only the fingerprints the page showed
    fps = {"fingerprints": [M.fingerprint(new[0])]}
    assert client.post("/admin/api/machines/slot-2/host-keys/accept", json=fps).status_code == 403
    chat = {client_auth.INTERNAL_ADMIN_HEADER: client_auth.INTERNAL_ADMIN_TOKEN}
    assert client.post("/admin/api/machines/slot-2/host-keys/accept", headers=chat,
                       json=fps).status_code == 403
    r = client.post("/admin/api/machines/slot-2/host-keys/accept", headers=ADMIN,
                    json={"fingerprints": [M.fingerprint(first[0])]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "changed"
    r = client.post("/admin/api/machines/slot-2/host-keys/accept", headers=ADMIN, json=fps)
    assert r.status_code == 200, r.text
    assert svc.machines.host_keys("slot-2") == [" ".join(new[0].split()[:2])]
    assert svc.machines.pending_host_keys("slot-2") == []
    assert not [x for x in client.get("/admin/api/fleet").json()["warnings"]
                if x["kind"] == "slot_host_keys_pending"]
    assert any(e["event"] == "host_keys_accepted" for e in svc.machines.events(50))
    # another change, discarded: the accepted keys stay
    client.post("/v1/foundry/secrets/host-keys", headers=h, json={"keys": first})
    r = client.post("/admin/api/machines/slot-2/host-keys/discard", headers=ADMIN,
                    json={"fingerprints": sorted(M.fingerprint(k) for k in first)})
    assert r.status_code == 200, r.text
    assert svc.machines.host_keys("slot-2") == [" ".join(new[0].split()[:2])]
    assert svc.machines.pending_host_keys("slot-2") == []
    r = client.post("/admin/api/machines/slot-2/host-keys/discard", headers=ADMIN, json=fps)
    assert r.status_code == 409 and r.json()["error"]["code"] == "none_pending"


def test_a_linux_slots_host_keys_are_replaced_as_before(app, client):
    _deployed(app)
    svc = _svc(app)
    h = _enrol(client, client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-3", "ip": "192.168.0.53"}))
    # the enrolment gave the host a credential of its own (v0.181.375): only with it
    r = client.post("/v1/foundry/secrets/host-keys", headers=h, json={"keys": [_pub(5)]})
    assert r.status_code == 403
    from foundry_router import slot_access
    h = {**h, slot_access.HOST_HEADER: slot_access.new_host_key(svc, "slot-3")}
    client.post("/v1/foundry/secrets/host-keys", headers=h, json={"keys": [_pub(5)]})
    r = client.post("/v1/foundry/secrets/host-keys", headers=h, json={"keys": [_pub(6)]})
    assert r.status_code == 200 and "pending" not in r.json()
    assert svc.machines.host_keys("slot-3") == [" ".join(_pub(6).split()[:2])]
    assert svc.machines.pending_host_keys("slot-3") == []


# ------------------------------------------------------------------------- C-8 and the page

def test_the_studio_passwords_facts_need_an_admin(app, client):
    _windows(app, client)
    _add_client(app, "adm", ADMIN_KEY, ["admin"])
    r = client.get("/admin/api/machines/slot-2/studio-password")
    assert r.status_code == 403 and "admin" in r.json()["error"]["message"]
    r = client.get("/admin/api/machines/slot-2/studio-password", headers=ADMIN)
    assert r.status_code == 200 and r.json()["set"] is False and "password" not in r.json()


def test_the_page_accepts_host_keys_and_names_the_lanes_key():
    page = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="mv-hk-accept"' in page and 'id="mv-hk-discard"' in page
    assert "host-keys/${what}`, {method: \"POST\", body: {fingerprints: hkFps}}" in page
    assert "m.host_keys_pending" in page and "Lanes key: <b>${esc(m.lanes_key" in page


def test_the_operator_chat_never_reads_the_studio_passwords_facts(app, client):
    _windows(app, client)
    path = "/admin/api/machines/slot-2/studio-password"
    assert "not available from the chat" in CRT._admin_path_problem(path, "GET")
    assert "not available from the chat" in CRT._admin_path_problem(path, "POST")
    # and the route itself refuses an open /admin (C-8)
    assert client.get(path).status_code == 403


# ------------------------------------------------------------------------- review fixes

def test_the_enrol_and_repair_answers_name_the_admin_account(app, client):
    _deployed(app)
    r = client.post("/v1/foundry/enroll",
                    json={"code": _add_slot(client, os="windows", ssh_user="slotadmin")
                          .json()["code"]})
    assert r.status_code == 200 and r.json()["ssh_user"] == "slotadmin", r.text
    h = _bearer(r.json()["key"])
    r = client.get("/v1/foundry/secrets/enrollment", headers=h)
    assert r.status_code == 200 and r.json()["repair"] is True
    assert r.json()["ssh_user"] == "slotadmin"
    # a Linux slot: the account in its address (studio)
    lin = client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-3", "ip": "192.168.0.53"})
    r = client.post("/v1/foundry/enroll", json={"code": lin.json()["code"]})
    assert r.status_code == 200 and r.json()["ssh_user"] == "studio", r.text
    r = client.get("/v1/foundry/secrets/enrollment", headers=_bearer(r.json()["key"]))
    assert r.json()["ssh_user"] == "studio"


def test_fleet_warns_about_a_missing_or_disabled_lanes_key(app, client):
    from foundry_router import fleet as F

    def warns():
        return [w for w in client.get("/admin/api/fleet").json()["warnings"]
                if w["kind"] == "windows_lanes_key_missing"]
    h = _windows(app, client)
    w = warns()
    assert len(w) == 1 and w[0]["machine"] == "slot-2", w
    assert w[0]["fix"] == F.LANES_KEY_FIX
    assert F.LANES_KEY_FIX == "run install\\slot.ps1 on it again (as its administrator)"
    assert "slotlanes" in w[0]["text"] and "is missing" in w[0]["text"]
    row = {r["name"]: r for r in client.get("/admin/api/fleet").json()["machines"]}["slot-2"]
    assert row["lanes_key"] == {"user": "slotlanes", "state": "none"}
    _lanes_key(client, h)
    assert warns() == []
    # the slot key rotated: the lanes key is disabled
    assert client.post("/admin/api/setup/clients/slot-2/rotate").status_code == 200
    w = warns()
    assert len(w) == 1 and "is disabled" in w[0]["text"], w
    # a revoked slot says so on its row, not here
    assert client.post("/admin/api/machines/slot-2/revoke").status_code == 200
    assert warns() == []


def test_fleet_names_no_lanes_key_for_a_slot_without_a_lanes_account(app, client):
    _windows(app, client, ready=False)
    client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-3", "ip": "192.168.0.53"})
    fleet = client.get("/admin/api/fleet").json()
    assert not [w for w in fleet["warnings"] if w["kind"] == "windows_lanes_key_missing"]
    assert all("lanes_key" not in r for r in fleet["machines"])


# ------------------------------------------------------------------ code review fixes

def test_a_lanes_key_whose_secrets_scope_an_admin_took_off_is_refused(app, client):
    h = _windows(app, client)
    key = _lanes_key(client, h)["key"]
    assert client.get(BUNDLE, headers=_bearer(key)).status_code == 200
    _edit_client(app, "slot-2-lanes", scopes=["inference"])
    err = _refused(client.get(BUNDLE, headers=_bearer(key)))
    assert "no secrets scope" in err["message"]


def test_a_windows_ready_whose_settings_cannot_be_read_stores_nothing(app, client, monkeypatch):
    h = _windows(app, client)
    svc = _svc(app)

    def broken(project):
        raise RuntimeError("database is locked")
    with monkeypatch.context() as m:
        m.setattr(svc.automation, "deployed", broken)
        r = client.post(READY, headers=h, json={"lanes_user": "otherlanes"})
        assert r.status_code == 503 and r.json()["error"]["code"] == "unavailable", r.text
    assert _slot(app)["lanes_user"] == "slotlanes"


def test_a_move_to_another_project_drops_the_old_switch_off_mark(app, client, monkeypatch):
    from foundry_router import slot_pool as SP
    from tests.test_slot_pool_v307 import _slot as pool_slot
    monkeypatch.setattr(SP, "RUN_INLINE", True)
    svc = pool_slot(app, client)
    svc.automation.put_slot("animaluprising", "slot-2", None, "test")
    svc.machines.db.execute("UPDATE machines SET switched_off_by='user:victor', "
                            "switched_off_ts=1, switched_off_rev=3 WHERE name='slot-2'")
    assert svc.machines.switched_off("slot-2")["actor"] == "user:victor"
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 200 and r.json()["state"] == "moved", r.text
    assert svc.machines.switched_off("slot-2") is None


def test_a_windows_ready_reads_the_settings_once(app, client, monkeypatch):
    """Check of the fixes: the lock reads the settings it checked, never a second read that
    could fail as {} (no lanes account yet)."""
    h = _windows(app, client)
    from foundry_router import secrets_api
    with monkeypatch.context() as m:
        m.setattr(secrets_api, "slot_settings", lambda *a, **k: {})
        r = client.post(READY, headers=h, json={"lanes_user": "otherlanes"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "lanes_user_locked", r.text
    assert _slot(app)["lanes_user"] == "slotlanes"
