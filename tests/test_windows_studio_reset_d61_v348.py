"""v0.181.348 (D61): a Windows slot changes users with its Studio account reset.

Router side: a remote Windows slot with Studio gates and a lanes account may move to another
user's project when its coordinators declare studio_reset. The coordinator stages the Studio
account's new password (POST /v1/foundry/control/studio-password) and confirms it once the slot
set it. The secret store keeps it where no pull reaches it; Access -> Machines (admins) and My
account (the slot's new owner, for this sign-in only) show it, each showing an event without
the value; the Inbox names Remote Desktop, never the password. Slot side (text): the installer
names the Studio account in slot.env, installs studio-reset.ps1 and closes the lane store, the
game copies and the mirrors to it; studio-reset.ps1 reads the password from standard input and
never follows a link."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from foundry_router import slot_pool as SP
from foundry_router.secret_store import SecretStore, SecretStoreError
from tests.test_slot_pool_v307 import _inline, _slot, _slots  # noqa: F401
from tests.test_slot_signin_v324 import SIGNIN, _ready_beat, _to_son, _users, users_on  # noqa: F401
from tests.test_my_slots_v325 import son  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
WIN = ROOT / "contrib" / "studio-slot" / "windows"
PASS = "a long passphrase 348"
# v0.181.354 (D62): a Windows move also needs profile_reset on the new project's coordinators
RESET_ONLY = SIGNIN + ("studio_reset",)
RESET = RESET_ONLY + ("profile_reset",)
PW_PATH = "/v1/foundry/control/studio-password"
COORD_KEY = "fnd_coord348_key_1234567"
COORD = {"Authorization": "Bearer " + COORD_KEY}
OTHER_KEY = "fnd_other348_key_1234567"
OTHER = {"Authorization": "Bearer " + OTHER_KEY}
LIMITED = {"Authorization": "Bearer fnd_limit348_key_1234567"}
SLOTKEY = {"Authorization": "Bearer fnd_slotk348_key_1234567"}
LANEKEY = {"Authorization": "Bearer fnd_lanek348_key_1234567"}
ADMIN = {"Authorization": "Bearer fnd_admin348_key_1234567"}


@pytest.fixture(autouse=True)
def _fresh_limits():
    from foundry_router import rate_limit
    rate_limit.reset()
    yield
    rate_limit.reset()


# v0.181.354 (D62, C-11): the slot's scripts as its coordinator's upkeep read them (status_at
# is set to the heartbeat's time: a reading older than 3 hours is refused)
SCRIPTS_OK = {"os": "windows", "scripts": "0.181.354"}


def _beat(svc, project, features, sid, version="0.181.354", slot_pool=None):
    import time
    svc.control.heartbeat({"source": {"id": sid, "kind": "coordinator", "version": version},
                           "contract": "foundry.cc.v1", "coordinator_version": version,
                           "features": list(features), "projects": [project],
                           "tracks": {project: {"slots": {"slot-2": {
                               **SCRIPTS_OK, "status_at": time.time()}}}},
                           **({"slot_pool": {project: {"slot-2": {"ts": 1.0, **slot_pool}}}}
                              if slot_pool else {})},
                          {"client_id": "coord", "projects": []})


def _windows(svc, **cfg):
    svc.machines.db.execute("UPDATE machines SET os='windows' WHERE name='slot-2'")
    svc.automation.put_slot("animaluprising", "slot-2", {
        "os": "windows", "host": "slotadmin@192.168.0.52", "studio_gate": True,
        "lanes_user": "slotlanes", **cfg}, "test")


def _assign(client):
    return client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})


def _moved(app, client):
    """slot-2 (Windows) moved to son's crashmageddon: its sign-in pending."""
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    _windows(svc)
    svc.secret_store.initialize(PASS)      # v0.181.354: a Windows move needs it unlocked
    _beat(svc, "crashmageddon", RESET, "coordinator:b")
    _beat(svc, "animaluprising", RESET, "coordinator:ws")
    r = _assign(client)
    assert r.status_code == 200, r.text
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    m = svc.machines.get("slot-2")
    assert m["project"] == "crashmageddon" and SP.pending(m) and m["roblox_owner"] == "son"
    from foundry_router.client_keys import hash_key

    def add(raw):     # the coordinator's key (its heartbeat's client), and another one
        raw["clients"] = (raw.get("clients") or []) + [{
            "name": "coord", "key_hash": hash_key(COORD_KEY),
            "scopes": ["inference", "orchestration"], "enabled": True}, {
            "name": "other", "key_hash": hash_key(OTHER_KEY),
            "scopes": ["inference", "orchestration"], "enabled": True}, {
            "name": "limited", "key_hash": hash_key("fnd_limit348_key_1234567"),
            "scopes": ["orchestration"], "projects": ["animaluprising"], "enabled": True}, {
            "name": "slotk", "key_hash": hash_key("fnd_slotk348_key_1234567"),
            "scopes": ["secrets"], "projects": ["crashmageddon"], "enabled": True}, {
            "name": "lanek", "key_hash": hash_key("fnd_lanek348_key_1234567"),
            "scopes": ["inference", "media"], "enabled": True}, {
            "name": "adm", "key_hash": hash_key("fnd_admin348_key_1234567"),
            "scopes": ["admin"], "enabled": True}]
    svc.config_store.save(add)
    return svc, m


# ------------------------------------------------------------------------- the move

def test_a_windows_slot_changes_users_only_when_foundry_can_reset_it(app, client, users_on):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    _windows(svc, studio_gate=False)
    svc.secret_store.initialize(PASS)
    _beat(svc, "crashmageddon", RESET, "coordinator:b")
    _beat(svc, "animaluprising", RESET, "coordinator:ws")
    for cfg, want in (({"studio_gate": False}, "runs no Studio gate"),
                      ({"lanes_user": ""}, "has no lanes account"),
                      ({"host": ""}, "names no host")):
        _windows(svc, **cfg)
        r = _assign(client)
        assert r.status_code == 409 and want in r.json()["error"]["message"], (cfg, r.text)
    # every fresh coordinator of the new project must reset Studio accounts
    _windows(svc)
    _beat(svc, "crashmageddon", SIGNIN, "coordinator:c")
    r = _assign(client)
    assert r.status_code == 409 and "older than v0.181.348" in r.json()["error"]["message"]
    assert "coordinator:c" in r.json()["error"]["message"]
    # v0.181.354 (D62): and give its accounts fresh profiles
    _beat(svc, "crashmageddon", RESET_ONLY, "coordinator:c")
    r = _assign(client)
    assert r.status_code == 409 and "older than v0.181.354" in r.json()["error"]["message"]
    _beat(svc, "crashmageddon", RESET, "coordinator:c")
    # its lanes are refused as on a Linux slot (its lanes account runs the new owner's gates)
    svc.automation.put_slot("animaluprising", "slot-2", {"lanes": True}, "test")
    r = _assign(client)
    assert r.status_code == 409 and "has lanes" in r.json()["error"]["message"]
    svc.automation.put_slot("animaluprising", "slot-2", {"lanes": False}, "test")
    r = _assign(client)
    assert r.status_code == 200 and r.json()["state"] == "releasing", r.text


def test_windows_user_moves_are_on_and_off_refuses_them(app, client, users_on, monkeypatch):
    # v0.181.354 (D62 part 2): on as released; switched off, every Windows move to another
    # user is refused before anything else
    src = (ROOT / "foundry_router" / "slot_pool.py").read_text(encoding="utf-8")
    assert re.search(r"^WINDOWS_USER_MOVES = True$", src, re.M)           # as released
    monkeypatch.setattr(SP, "WINDOWS_USER_MOVES", False)
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    _windows(svc)
    _beat(svc, "crashmageddon", RESET, "coordinator:b")
    r = _assign(client)
    assert r.status_code == 409, r.text
    msg = r.json()["error"]["message"]
    assert "switched off in this router" in msg and "WINDOWS_USER_MOVES" in msg
    assert svc.machines.get("slot-2")["project"] == "animaluprising"


def test_a_linux_slot_with_lanes_still_does_not_change_users(app, client, users_on):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    _beat(svc, "crashmageddon", RESET, "coordinator:b")
    svc.automation.put_slot("animaluprising", "slot-2", {"lanes": True}, "test")
    r = _assign(client)
    assert r.status_code == 409 and "has lanes" in r.json()["error"]["message"]


# ------------------------------------------------------------------------- the password

def test_the_coordinator_stages_and_confirms_the_password(app, client, users_on):
    svc, m = _moved(app, client)
    sid, pw = m["signin_id"], "Abcd-Efgh-2345-Jkmn-Pqrs"
    body = {"project": "crashmageddon", "slot": "slot-2", "signin_id": sid, "attempt": "a1b2c3d4"}
    r = client.post(PW_PATH, headers=COORD, json={**body, "password": pw})
    assert r.status_code == 200 and r.json()["state"] == "pending", r.text
    v = client.get("/admin/api/machines/slot-2/studio-password", headers=ADMIN).json()
    assert v["set"] is False and v["pending"] is True and "password" not in v
    # a reset whose end was never heard: an admin sees the pending one (it may be the real one)
    v = client.post("/admin/api/machines/slot-2/studio-password", headers=ADMIN, json={}).json()
    assert v["pending_password"] == pw and "password" not in v
    # only the staged attempt is confirmed, for an account name
    r = client.post(PW_PATH, headers=COORD, json={**body, "attempt": "ffffffff", "account": "slotstudio",
                                   "confirm": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "stale"
    r = client.post(PW_PATH, headers=COORD, json={**body, "account": "bad name", "confirm": True})
    assert r.status_code == 400
    r = client.post(PW_PATH, headers=COORD, json={**body, "account": "slotstudio", "confirm": True})
    assert r.status_code == 200 and r.json()["state"] == "current", r.text
    # a confirm whose answer was lost, sent again: the same answer, nothing changes (and no
    # second event)
    n_set = len([e for e in svc.machines.events(200) if "studio_password_set" in str(e)])
    r = client.post(PW_PATH, headers=COORD, json={**body, "account": "slotstudio", "confirm": True})
    assert r.status_code == 200 and r.json()["state"] == "current", r.text
    assert len([e for e in svc.machines.events(200) if "studio_password_set" in str(e)]) == n_set
    r = client.post(PW_PATH, headers=COORD, json={**body, "account": "other", "confirm": True})
    assert r.status_code == 409
    v = client.get("/admin/api/machines/slot-2/studio-password", headers=ADMIN).json()
    assert v["set"] and v["account"] == "slotstudio" and v["owner"] == "son" and "password" not in v
    assert v["current_signin"] is True and v["pending"] is False
    assert "password" not in client.get("/admin/api/machines/slot-2/studio-password?reveal=true",
                                        headers=ADMIN).json()
    v = client.post("/admin/api/machines/slot-2/studio-password", headers=ADMIN, json={}).json()
    assert v["password"] == pw and "pending_password" not in v
    ev = [e for e in svc.machines.events(50) if e.get("machine") == "slot-2"
          or e.get("name") == "slot-2"]
    kinds = [e.get("kind") or e.get("event") for e in ev]
    assert "studio_password_shown" in kinds and "studio_password_set" in kinds
    assert pw not in json.dumps(svc.machines.events(200))
    # no pull ever serves it (the slot key, a lane key, any group), but logs can scrub it
    groups = svc.secret_store.groups()
    assert all(pw != s["value"] for s in svc.secret_store.bundle(groups + ["shared"]))
    assert pw in svc.secret_store.known_values()
    assert "studio_passwords" not in json.dumps(svc.secret_store.list())


def test_the_route_refuses_what_is_not_a_pending_windows_sign_in(app, client, users_on,
                                                                  monkeypatch):
    svc, m = _moved(app, client)
    body = {"project": "crashmageddon", "slot": "slot-2", "signin_id": m["signin_id"],
            "attempt": "a1b2c3d4", "password": "Abcd-Efgh-2345-Jkmn-Pqrs"}
    for bad, code in (({"signin_id": "other"}, "no_signin"), ({"slot": "nope"}, "not_found"),
                      ({"password": "short"}, "invalid_value"),
                      ({"password": "has space in it 12345"}, "invalid_value"),
                      ({"attempt": "x"}, "invalid")):
        r = client.post(PW_PATH, headers=COORD, json={**body, **bad})
        assert r.status_code in (400, 404, 409) and r.json()["error"]["code"] == code, (bad, r.text)
    svc.automation.put_slot("crashmageddon", "slot-2", {"os": "linux"}, "test")
    svc.machines.db.execute("UPDATE machines SET os='linux' WHERE name='slot-2'")
    r = client.post(PW_PATH, headers=COORD, json=body)
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_windows"
    _windows_again(svc)
    # a user's key never sets it
    from foundry_router import project_limits
    monkeypatch.setattr(project_limits, "owner_limited", lambda svc, cur=None: True)
    r = client.post(PW_PATH, headers=COORD, json=body)
    assert r.status_code == 403
    monkeypatch.undo()
    # locked: not taken (the coordinator runs no reset), and not shown
    svc.secret_store.lock()
    r = client.post(PW_PATH, headers=COORD, json=body)
    assert r.status_code == 503 and "locked" in r.json()["error"]["message"]


def test_only_an_admins_coordinator_key_of_the_project_sets_it(app, client, users_on,
                                                                monkeypatch):
    svc, m = _moved(app, client)
    body = {"project": "crashmageddon", "slot": "slot-2", "signin_id": m["signin_id"],
            "attempt": "a1b2c3d4", "password": "Abcd-Efgh-2345-Jkmn-Pqrs"}
    # no coordinator of the project online resets Studio accounts: no key sets it
    _beat(svc, "crashmageddon", SIGNIN, "coordinator:b")
    for h in (COORD, OTHER):
        r = client.post(PW_PATH, headers=h, json=body)
        assert r.status_code == 403 and "resets Studio accounts" in r.text, r.text
    _beat(svc, "crashmageddon", RESET, "coordinator:b")
    # a key limited to another project, a slot key (secrets) and a lane key (inference,
    # media): refused; so is a user's key and a key whose owner cannot be read
    for h in (LIMITED, SLOTKEY, LANEKEY):
        r = client.post(PW_PATH, headers=h, json=body)
        assert r.status_code in (401, 403), (h, r.status_code, r.text)
    from foundry_router import project_limits
    monkeypatch.setattr(project_limits, "owner_limited", lambda svc, cur=None: True)
    assert client.post(PW_PATH, headers=COORD, json=body).status_code == 403

    def unreadable(svc, cur=None):
        raise RuntimeError("the key owners could not be read")
    monkeypatch.setattr(project_limits, "owner_limited", unreadable)
    assert client.post(PW_PATH, headers=COORD, json=body).status_code == 403
    monkeypatch.undo()
    # v0.181.354 (C-9): an admin's key for every project that is not the one a coordinator of
    # the project heart-beats with is refused; a key limited to the project (its own [foundry]
    # key may differ from the heart-beat one) and the heart-beat key are taken
    r = client.post(PW_PATH, headers=OTHER, json=body)
    assert r.status_code == 403 and "only the key of crashmageddon's coordinator" in r.text
    from foundry_router.client_keys import hash_key

    def own(raw):
        raw["clients"] = (raw.get("clients") or []) + [{
            "name": "crashkey", "key_hash": hash_key("fnd_crash354_key_1234567"),
            "scopes": ["orchestration"], "projects": ["crashmageddon"], "enabled": True}]
    svc.config_store.save(own)
    assert client.post(PW_PATH, headers={"Authorization": "Bearer fnd_crash354_key_1234567"},
                       json=body).status_code == 200
    assert client.post(PW_PATH, headers=COORD, json=body).status_code == 200
    # the password: never without an admin's key or session (here /admin is open: users are
    # off in this app, and the route itself refuses)
    r = client.post("/admin/api/machines/slot-2/studio-password", json={})
    assert r.status_code == 403 and "admin" in r.json()["error"]["message"]
    # the admin routes: never for a slot key or a lane key
    for h in (SLOTKEY, LANEKEY):
        r = client.post("/admin/api/machines/slot-2/studio-password", headers=h, json={})
        assert r.status_code in (401, 403), (h, r.status_code)
        r = client.get("/admin/api/machines/slot-2/studio-password", headers=h)
        assert "Abcd-Efgh" not in r.text                     # the facts never hold it
        assert r.status_code in (401, 403), (h, r.status_code)    # v0.181.351 (C-8)
    # v0.181.351 (C-8): the facts too need an admin's key or session, whatever /admin's
    # protection (here /admin is open)
    r = client.get("/admin/api/machines/slot-2/studio-password")
    assert r.status_code == 403 and "admin" in r.json()["error"]["message"]
    assert client.get("/admin/api/machines/slot-2/studio-password",
                      headers=ADMIN).status_code == 200


def test_a_confirmed_sign_in_found_on_another_account_is_reset_again(app, client, users_on):
    svc, m = _moved(app, client)
    svc.machines.db.execute("UPDATE machines SET signin_ok=signin_id WHERE name='slot-2'")
    assert not SP.pending(svc.machines.get("slot-2"))
    body = {"project": "crashmageddon", "slot": "slot-2", "signin_id": m["signin_id"],
            "attempt": "a1b2c3d4", "password": "Abcd-Efgh-2345-Jkmn-Pqrs"}
    # v0.181.354 (C-9): no reset is due while its coordinator reports the slot ready
    _beat(svc, "crashmageddon", RESET, "coordinator:b",
          slot_pool={"state": "ready", "signin_id": m["signin_id"]})
    r = client.post(PW_PATH, headers=COORD, json=body)
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_due", r.text
    # its doctor found Studio on another Roblox account: the reseed resets it again
    _beat(svc, "crashmageddon", RESET, "coordinator:b",
          slot_pool={"state": "reseeding", "signin_id": m["signin_id"]})
    r = client.post(PW_PATH, headers=COORD, json=body)
    assert r.status_code == 200 and r.json()["state"] == "pending", r.text
    # only staged (the reset may still be refused, busy): the owner's sign-in stands
    assert not SP.pending(svc.machines.get("slot-2"))
    r = client.post(PW_PATH, headers=COORD, json={**body, "account": "slotstudio",
                                                  "confirm": True})
    assert r.status_code == 200 and r.json()["state"] == "current", r.text
    # set on the slot: pending again, the owner is told (the Inbox item is back) and signs in
    assert SP.pending(svc.machines.get("slot-2"))
    assert SP.signins(svc, ["crashmageddon"], full=False)
    assert any("slot_signin_again" in str(e) for e in svc.machines.events(200))
    r = client.post(PW_PATH, headers=COORD, json={**body, "signin_id": "earlier"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_signin"


def _windows_again(svc):
    svc.machines.db.execute("UPDATE machines SET os='windows' WHERE name='slot-2'")
    svc.automation.put_slot("crashmageddon", "slot-2", {"os": "windows"}, "test")


def test_removing_the_slot_drops_its_password(app, client, users_on):
    svc, m = _moved(app, client)
    svc.secret_store.stage_studio_password("slot-2", "a1b2c3d4", "Abcd-Efgh-2345-Jkmn-Pqrs",
                                           "son", m["signin_id"])
    assert svc.secret_store.confirm_studio_password("slot-2", "a1b2c3d4", "slotstudio")
    r = client.delete("/admin/api/machines/slot-2")
    assert r.status_code == 200, r.text
    assert svc.secret_store.studio_password_meta("slot-2") is None


def test_the_inbox_names_remote_desktop_and_never_the_password(app, client, users_on):
    svc, m = _moved(app, client)
    pw = "Abcd-Efgh-2345-Jkmn-Pqrs"
    svc.secret_store.stage_studio_password("slot-2", "a1b2c3d4", pw, "son", m["signin_id"])
    svc.secret_store.confirm_studio_password("slot-2", "a1b2c3d4", "slotstudio")
    # before the coordinator reports the reset: no address yet
    item = SP.signins(svc, ["crashmageddon"], full=False)[0]
    assert item["rdp"] == "" and item["windows"] is True
    _ready_beat(svc, "crashmageddon", {"state": "needs_signin", "signin_id": m["signin_id"],
                                       "signed_out": m["signin_id"], "detail": "x"})
    for full in (False, True):
        item = SP.signins(svc, ["crashmageddon"], full=full)[0]
        assert item["rdp"] == "192.168.0.52" and pw not in json.dumps(item)
    item = SP.signins(svc, ["crashmageddon"], full=False)[0]
    assert "Remote Desktop" in item["detail"] and "My account" in item["detail"]


# ------------------------------------------------------------------------- My account

def _son_windows(svc, sid="sid1"):
    svc.machines.db.execute("UPDATE machines SET os='windows', roblox_owner='son', "
                            "signin_id=? WHERE name='slot-2'", (sid,))
    svc.secret_store.initialize(PASS)
    svc.secret_store.stage_studio_password("slot-2", "a1b2c3d4", "Abcd-Efgh-2345-Jkmn-Pqrs",
                                           "son", sid)
    svc.secret_store.confirm_studio_password("slot-2", "a1b2c3d4", "slotstudio")


def test_my_account_shows_it_to_the_new_owner_only(son, client):              # noqa: F811
    svc = son
    _son_windows(svc)
    r = client.get("/auth/me/slots")
    assert r.json()["slots"][0]["windows"] is True and "password" not in r.text
    r = client.post("/auth/me/slots/slot-2/studio-password", json={})
    assert r.status_code == 200, r.text
    assert r.json() == {"account": "slotstudio", "password": "Abcd-Efgh-2345-Jkmn-Pqrs",
                        "set_at": r.json()["set_at"], "pending": False}
    assert any("user:son" in str(e) for e in svc.machines.events(20))
    # a later sign-in (another owner's reset) makes it someone else's
    svc.machines.db.execute("UPDATE machines SET signin_id='sid2' WHERE name='slot-2'")
    r = client.post("/auth/me/slots/slot-2/studio-password", json={})
    assert r.status_code == 404 and "password" not in r.json()
    svc.machines.db.execute("UPDATE machines SET signin_id='sid1', roblox_owner='mum' "
                            "WHERE name='slot-2'")
    assert client.post("/auth/me/slots/slot-2/studio-password", json={}).status_code == 404
    svc.machines.db.execute("UPDATE machines SET roblox_owner='son', os='linux' "
                            "WHERE name='slot-2'")
    assert client.post("/auth/me/slots/slot-2/studio-password", json={}).status_code == 404
    assert client.post("/auth/me/slots/nope/studio-password", json={}).status_code == 404


def test_my_account_shows_it_at_most_6_times_a_minute(son, client):           # noqa: F811
    _son_windows(son)
    codes = [client.post("/auth/me/slots/slot-2/studio-password", json={}).status_code
             for _ in range(7)]
    assert codes == [200] * 6 + [429]


def test_my_account_says_when_the_store_is_locked(son, client):                # noqa: F811
    _son_windows(son)
    son.secret_store.lock()
    r = client.post("/auth/me/slots/slot-2/studio-password", json={})
    assert r.status_code == 503 and "locked" in r.json()["error"]["message"]


def test_the_route_needs_a_session_and_csrf():
    from foundry_router import route_classes
    assert "/auth/me/slots/{name}/studio-password" in route_classes.OWN
    src = (ROOT / "foundry_router" / "my_slots.py").read_text(encoding="utf-8")
    body = src[src.index("async def my_studio_password"):src.index('@router.post("/auth/me/agents")')]
    assert "_me(request, write=True)" in body and "PASSWORDS_PER_MINUTE" in body


# ------------------------------------------------------------------------- the store

def test_a_new_passphrase_keeps_the_studio_passwords(tmp_path):
    st = SecretStore(tmp_path / "s.sqlite")
    st.initialize(PASS)
    st.set_value("shared", "OTHER", "value-123456")
    st.stage_studio_password("slot-2", "a1b2c3d4", "Abcd-Efgh-2345-Jkmn-Pqrs", "son", "sid1")
    assert st.confirm_studio_password("slot-2", "a1b2c3d4", "slotstudio")
    st.stage_studio_password("slot-2", "b1b2c3d4", "Zyxw-Vuts-9876-Rqpn-Mkjh", "son", "sid1")
    st.change_passphrase(PASS, PASS + " new")
    st.lock()
    assert st.studio_password_meta("slot-2")["pending"] is True     # its facts while locked
    with pytest.raises(SecretStoreError):
        st.studio_password("slot-2")
    st.unlock(PASS + " new")
    assert st.studio_password("slot-2") == "Abcd-Efgh-2345-Jkmn-Pqrs"
    assert st.confirm_studio_password("slot-2", "b1b2c3d4", "slotstudio")
    assert st.studio_password("slot-2") == "Zyxw-Vuts-9876-Rqpn-Mkjh"
    assert st.studio_password_meta("slot-2")["pending"] is False
    # a ciphertext moved to another machine's row does not open (a typed error, not a 500)
    st.conn.execute("INSERT INTO studio_passwords SELECT 'slot-9', which, attempt, account, owner, "
                    "signin_id, ciphertext, nonce, key_id, set_at FROM studio_passwords "
                    "WHERE machine='slot-2'")
    with pytest.raises(SecretStoreError) as e:
        st.studio_password("slot-9")
    assert e.value.code == "corrupt"
    assert st.confirm_studio_password("slot-2", "b1b2c3d4", "slotstudio")   # again: the same
    assert not st.confirm_studio_password("slot-2", "a1b2c3d4", "slotstudio")   # an older one
    assert st.studio_password("slot-2") == "Zyxw-Vuts-9876-Rqpn-Mkjh"
    # the row that cannot be opened never blocks a new passphrase: it is dropped, the rest kept
    st.change_passphrase(PASS + " new", PASS)
    assert st.studio_password_meta("slot-9") is None
    assert st.studio_password("slot-2") == "Zyxw-Vuts-9876-Rqpn-Mkjh"


def test_the_operator_chat_never_reveals_a_studio_password():
    from foundry_router.chat_router_tools import _admin_path_problem
    why = _admin_path_problem("/admin/api/machines/slot-2/studio-password", "POST")
    assert "not available from the chat" in why and "Access -> Machines" in why


# ------------------------------------------------------------------------- the slot (text)

def test_the_installer_sets_the_studio_account_up_for_its_reset():
    ps = (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")
    assert "\"STUDIO_USER=$(if ($studio) { $studio.Name } else { '' })`n\"" in ps
    assert '"foundry-slot", "slot-secrets", "studio-reset.ps1", "account-setup.ps1") {' in ps
    deny = ps[ps.index("if ($studio) {\n        # v0.181.348 (D61): the Studio account (signed"):]
    deny = deny[:deny.index('Ok "the lane store')]
    assert '/deny "*$($studio.Sid):(OI)(CI)RX"' in deny and "foundry.git" in deny
    assert "@($lanes, $workDir)" in deny
    # after the link check over lanes and work (Assert-NoReparse), before the clients start
    assert ps.index("Assert-NoReparse $d }") < ps.index('/deny "*$($studio.Sid)')
    assert ps.index('/deny "*$($studio.Sid)') < ps.index('Start-ScheduledTask -TaskName "Foundry lanes client"')
    assert 'Get-LocalGroupMember -SID "S-1-5-32-555"' in ps and "Remote Desktop Users" in ps


def test_the_reset_script_reads_the_password_from_stdin_and_runs_in_order():
    s = (WIN / "studio-reset.ps1").read_text(encoding="utf-8")
    params = s[s.index("param("):s.index(")\n$ErrorActionPreference")]
    assert "Password" not in params and "$pw = [Console]::In.ReadLine()" in s
    order = ["$studioOn = Stop-Account $u", "$lanesOn = Stop-Account $lu",
             "$sec.AppendChar($ch)",
             "Set-LocalUser -SID $sid -Password $sec -PasswordNeverExpires $true",
             '"studio password: set for $Account (attempt $attempt)"', "Remove-InProfile $rel",
             "Clear-Folder $lanes { $_.Name -ine \".foundry-keep\" }",
             "Clear-Folder $work { $_.Name -ine \".foundry-keep\" }",
             '$_.Name -ine "foundry.git"', '"/deny", "*${sid}:(OI)(CI)RX", "/L"',
             "if ($lanesOn) {", "Enable-LocalUser -SID $lsid",
             # v0.181.353 (D62): account-setup.ps1 starts the lanes client, not the reset
             "the lanes account's client starts after its settings are written again (account-setup)",
             "if ($studioOn) {",
             "Enable-LocalUser -SID $sid", '"studio-reset: signed out"']
    at = [s.index(x) for x in order]
    assert at == sorted(at)
    assert 'Start-ScheduledTask -TaskName "Foundry lanes client"' not in s
    # each account: marked (administrators only) before it is disabled, so a retry enables
    # it again; its sessions logged off, its processes ended; one reset at a time
    stop = s[s.index("function Stop-Account"):s.index("# 1. no sign-in, no ssh")]
    steps = ["if ($User.Enabled) { Set-Mark $s }", "Disable-LocalUser -SID $s",
             'Invoke-Native "logoff.exe"', "Stop-Process -Id $p.Id", "still run after its logoff"]
    assert [stop.index(x) for x in steps] == sorted(stop.index(x) for x in steps)
    assert "$on = [bool]$User.Enabled -or (Test-Mark $s)" in stop
    assert '$markKey = "HKLM:\\SOFTWARE\\Foundry\\StudioReset"' in s
    # the reset lock: a file in a folder only administrators and SYSTEM may open anything in
    # (its permissions set on every run, nothing inherited), never a Global\ mutex
    lock = s[s.index('$lockDir = Join-Path'):s.index("$studioOn = Stop-Account $u")]
    assert '/inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /L' in lock
    assert lock.index("/inheritance:r") < lock.index('[IO.File]::Open($lockPath, "OpenOrCreate", "ReadWrite", "None")')
    assert "ReparsePoint" in lock and "DirectoryNotFoundException" in lock
    assert "System.Threading.Mutex" not in s
    # the take-back clears the item's own entries (a deny wins over any grant), never via a link
    take = s[s.index("function Open-ForAdmin"):s.index("function Get-Children")]
    assert '"/reset", "/L"' in take and take.index('"/setowner"') < take.index('"/reset"') \
        < take.index('"/grant"')
    # -StudioOnly: the lanes account, its lane stores and the game copies are left alone
    one = s[s.index("# 1. no sign-in, no ssh"):s.index("# 2. the new password")]
    assert "if ($StudioOnly) {" in one and one.index("if ($StudioOnly)") < one.index("Stop-Account $lu")
    four = s[s.index("# 4. the old owner's lane stores"):s.index("# 5. the lane store")]
    assert four.index("if (-not $StudioOnly) {") < four.index("Clear-Folder $lanes")
    five = s[s.index("# 5. the lane store"):s.index("# 6. both may sign in again")]
    assert "foreach ($t in @(if ($StudioOnly) { } else { $lanes, $work }))" in five
    # never an administrator, the lanes account or the account running it
    for x in ("is an administrator", "is the lanes account", "is the account running this"):
        assert x in s
    # the password is never printed, never a cmdlet's parameter (module logging)
    assert not re.search(r"(Say|WriteLine)\([^)]*\$pw", s)
    assert "ConvertTo-SecureString" not in s
    for rel in ("AppData\\Local\\Roblox\\LocalStorage", "AppData\\Local\\Roblox\\RobloxStudio\\AutoSaves",
                "Documents\\ROBLOX\\AutoSaves"):
        assert rel in s
    # a session whose desktop is another account's is not logged off; ACL fixes never
    # follow a link; Administrators read through ADSI when Get-LocalGroupMember fails
    assert "is another account's: only $($User.Name)'s processes there end" in s
    assert '[ADSI]"WinNT://./$gname,group"' in s
    assert '"/setowner", "*S-1-5-32-544", "/L"' in s and '"*S-1-5-32-544:(F)", "/L"' in s


def test_the_pages_offer_the_password():
    ui = ROOT / "foundry_router" / "ui" / "static"
    idx = (ui / "index.html").read_text(encoding="utf-8")
    assert 'id="mv-studiopw"' in idx and "studio-password`, {method: \"POST\", body: {}})" in idx
    acc = (ui / "account.html").read_text(encoding="utf-8")
    assert "data-spw" in acc and "/studio-password`, {})" in acc
    cc = (ui / "control.html").read_text(encoding="utf-8")
    assert "(it.signin || {}).rdp" in cc and "My account → My slots → Studio password" in cc
    assert "(it.signin || {}).windows && !(it.signin || {}).rdp" in cc


# ------------------------------------------------------------------------- link safety (pwsh)

PS51 = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
SHELLS = [x for x in (shutil.which("pwsh"), PS51 if Path(PS51).exists() else None) if x]
HEAD = ("$ErrorActionPreference = 'Stop'\n"
        "function Say([string]$t) { [Console]::Out.WriteLine(\"studio-reset: $t\") }\n"
        "function Fail([string]$t) { [Console]::Out.WriteLine(\"studio-reset: FAIL $t\"); exit 1 }\n")
# never an ACL change on this PC: the script's own helper is replaced after its definitions
NO_ACL = "\nfunction Open-ForAdmin([string]$p) { throw \"no ACL change in a test: $p\" }\n"


def _funcs():
    s = (WIN / "studio-reset.ps1").read_text(encoding="utf-8")
    # v0.181.351 (B-08): the link count the removal functions read is defined above the lock
    links = s[s.index("# v0.181.351 (B-08): how many names"):s.index("# the new password: one line")]
    return s, links + s[s.index("function Test-Link"):s.index("# 1. no sign-in, no ssh")] + NO_ACL


def _junction(link, target):
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True,
                       text=True)
    if r.returncode != 0:
        pytest.skip("cannot make a junction here: " + r.stdout + r.stderr)


@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
def test_the_reset_never_follows_a_link_out_of_the_profile(tmp_path, shell):
    """The reset's own removal functions, taken from the script, on a folder of this test:
    a link inside is removed as a link (its target stays), a link on the way stops it, a link
    as the last part is removed as a link."""
    PWSH = shell
    s, funcs = _funcs()
    prof = tmp_path / "profile"
    keep = tmp_path / "elsewhere"
    keep.mkdir()
    (keep / "precious.txt").write_text("keep", encoding="utf-8")
    ls = prof / "AppData" / "Local" / "Roblox" / "LocalStorage"
    ls.mkdir(parents=True)
    (ls / "RobloxCookies.dat").write_text("x", encoding="utf-8")
    sub = ls / "sub"
    sub.mkdir()
    (sub / "f.txt").write_text("x", encoding="utf-8")
    link = ls / "link"
    _junction(link, keep)
    (sub / "ro").mkdir()
    import stat
    os.chmod(sub / "f.txt", stat.S_IREAD)                         # read-only: removed too
    subprocess.run(["attrib", "+R", str(sub / "ro")], capture_output=True)
    assert os.stat(sub / "ro").st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
    script = tmp_path / "t.ps1"
    script.write_text(
        HEAD + f"$profDir = '{prof}'\n$Account = 'x'\n" + funcs +
        "\nRemove-InProfile 'AppData\\Local\\Roblox\\LocalStorage'\n"
        "Remove-InProfile 'Documents\\ROBLOX\\AutoSaves'\n", encoding="utf-8")
    r = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not ls.exists() and (keep / "precious.txt").read_text(encoding="utf-8") == "keep"
    # a link on the way into the profile: the reset stops there
    (prof / "AppData" / "Local" / "Roblox").rmdir()
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(prof / "AppData" / "Local" / "Roblox"),
                        str(keep)], capture_output=True, text=True)
    assert r.returncode == 0
    (keep / "LocalStorage").mkdir()
    (keep / "LocalStorage" / "precious2.txt").write_text("keep", encoding="utf-8")
    r = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 1 and "is a link" in r.stdout
    assert (keep / "LocalStorage" / "precious2.txt").exists()
    # the last part a link: removed as a link, its target kept
    (prof / "AppData" / "Local" / "Roblox").rmdir()
    (prof / "AppData" / "Local" / "Roblox").mkdir()
    _junction(prof / "AppData" / "Local" / "Roblox" / "LocalStorage", keep / "LocalStorage")
    r = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "removed the link" in r.stdout, r.stdout + r.stderr
    assert not (prof / "AppData" / "Local" / "Roblox" / "LocalStorage").exists()
    assert (keep / "LocalStorage" / "precious2.txt").exists()


@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
def test_the_old_owners_games_leave_the_slot(tmp_path, shell):
    """The reset's step 4, taken from the script, on a slot folder of this test: every lane
    store, game copy and game mirror goes (foundry.git stays), a link among them goes as a
    link."""
    s, funcs = _funcs()
    step = s[s.index("# 4. the old owner's lane stores"):s.index("# 5. the lane store")]
    root = tmp_path / "Foundry"
    sd = root / "studio-slot"
    keep = tmp_path / "elsewhere"
    keep.mkdir()
    (keep / "precious.txt").write_text("keep", encoding="utf-8")
    (sd / "work" / "OldGame" / "src").mkdir(parents=True)
    (sd / "work" / "OldGame" / "src" / "a.luau").write_text("x", encoding="utf-8")
    (sd / "work" / "stray.txt").write_text("x", encoding="utf-8")
    _junction(sd / "work" / "OldGame" / "Packages", keep)
    _junction(sd / "work" / "Linked", keep)
    for g in ("OldGame.git", "foundry.git"):
        (sd / g / "refs").mkdir(parents=True)
    (sd / "slot.env").write_text("x", encoding="utf-8")
    (root / "lanes" / "crash" / "store.git" / "objects").mkdir(parents=True)
    _junction(root / "lanes" / "linked", keep)
    script = tmp_path / "t.ps1"
    script.write_text(HEAD + f"$Root = '{root}'\n" + funcs + step, encoding="utf-8")
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sorted(p.name for p in sd.iterdir()) == ["foundry.git", "slot.env", "work"]
    assert list((sd / "work").iterdir()) == [] and list((root / "lanes").iterdir()) == []
    assert (keep / "precious.txt").read_text(encoding="utf-8") == "keep"


@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
def test_a_file_it_cannot_remove_is_taken_back_then_removed(tmp_path, shell):
    """Remove-One's retry: the first delete fails (here: a handle open without delete
    sharing), the take-back runs (a stand-in that only closes that handle: no ACL change
    here), the second delete removes it."""
    s, funcs = _funcs()
    f = tmp_path / "held.txt"
    f.write_text("x", encoding="utf-8")
    script = tmp_path / "t.ps1"
    script.write_text(
        HEAD + funcs + f"$h = [IO.File]::Open('{f}', 'Open', 'Read', 'None')\n"
        "$global:took = @()\n"
        "function Open-ForAdmin([string]$p) { $global:took += $p; $h.Close() }\n"
        f"Remove-One (New-Object IO.FileInfo (Long '{f}'))\n"
        "Say ('took back ' + $global:took.Count)\n", encoding="utf-8")
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                        str(script)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "took back 1" in r.stdout, r.stdout + r.stderr
    assert not f.exists()


@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
def test_the_real_script_reads_stdin_and_changes_nothing_before_its_checks(tmp_path, shell):
    """The script itself with -File: no password on stdin is refused first; with one it gets
    only as far as a refusal here (not elevated: the administrator check; elevated: accounts
    that do not exist). Nothing on this PC changes either way."""
    # v0.181.353 (D62, B-14): the root must hold a lanes and a studio-slot folder
    (tmp_path / "lanes").mkdir()
    (tmp_path / "studio-slot").mkdir()
    args = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
            str(WIN / "studio-reset.ps1"), "-Account", "nosuchacct348", "-LanesUser",
            "nosuchlanes348", "-Root", str(tmp_path)]
    r = subprocess.run(args, input="", capture_output=True, text=True, timeout=120)
    assert r.returncode == 1 and "FAIL no new password on standard input" in r.stdout, r.stdout
    # v0.181.354 (D62, C-5): the attempt id is the second line; none, or not 16 lowercase hex
    # digits, is refused before anything else (the password is never printed)
    for bad in ("", "ABCDEF0123456789", "0123456789abcde"):
        r = subprocess.run(args, input=f"Abcd-Efgh-2345-Jkmn-Pqrs\n{bad}\n", capture_output=True,
                           text=True, timeout=120)
        assert r.returncode == 1 and "FAIL no attempt id on standard input's second line" in r.stdout, r.stdout
        assert "Abcd-Efgh-2345-Jkmn-Pqrs" not in r.stdout + r.stderr
    r = subprocess.run(args, input="Abcd-Efgh-2345-Jkmn-Pqrs\n0123456789abcdef\n", capture_output=True,
                       text=True, timeout=120)
    assert r.returncode == 1, r.stdout + r.stderr
    assert ("FAIL run it as the slot's administrator, elevated" in r.stdout
            or "FAIL there is no local account nosuchacct348" in r.stdout), r.stdout
    assert "Abcd-Efgh-2345-Jkmn-Pqrs" not in r.stdout + r.stderr
