"""v0.181.354 (D62 part 2), router side: a Windows slot changes users (WINDOWS_USER_MOVES on).

- Contract 1: at the move the slot key gets a new value (only its hash on the key at once),
  held encrypted in the secret store for the move's sign-in and never pulled; the lanes key is
  turned off with its value retired. The coordinator's stage of that sign-in's Studio password
  is answered with it (`slot_key`, no-store); `slot_key_confirm` drops it (`slot_key_delivered`).
  A delivery goes when the machine is deleted, moves again, or its key changed since.
- Contract 3 (C-11): the move gate: `profile_reset` on every fresh coordinator of the new
  project, and a fresh heartbeat of an admin's coordinator of the current project showing the
  slot's scripts at v0.181.354 or newer, not behind, status read.
- C-6 (a confirm checks the sign-in it was staged for), C-7 (the owner's reveal opens the
  current password only), C-9 (only a coordinator key of the project; a stage only while the
  reset is due), C-12 (Windows from the machine row), and a Windows slot never moves into a
  project whose studio_sync is manual.
Through the routes with an app client (the move, the stage, the confirms, the delete, My
account), and the store itself."""
import json
import time

import pytest

from foundry_router import slot_pool as SP
from foundry_router.client_keys import hash_key
from foundry_router.secret_store import SecretStore, SecretStoreError
from tests.test_slot_pool_v307 import _deploy, _inline, _slot  # noqa: F401
from tests.test_slot_signin_v324 import SIGNIN, _to_son, _users, users_on  # noqa: F401
from tests.test_my_slots_v325 import son  # noqa: F401

PASS = "a long passphrase 354"
RESET = SIGNIN + ("studio_reset", "profile_reset")
PW_PATH = "/v1/foundry/control/studio-password"
COORD_KEY = "fnd_coord354_key_1234567"
COORD = {"Authorization": "Bearer " + COORD_KEY}
OTHER_KEY = "fnd_other354_key_1234567"
ADMIN = {"Authorization": "Bearer fnd_admin354_key_1234567"}
OLD_SLOT_KEY = "fnd_oldslot354_key_abcdefghij"
OLD_LANES_KEY = "fnd_oldlanes354_key_abcdefghij"
# "now": the time of the heartbeat (v0.181.354 fix: a reading older than 3 hours is refused)
SCRIPTS_OK = {"os": "windows", "scripts": "0.181.354", "status_at": "now"}
PW = "Abcd-Efgh-2345-Jkmn-Pqrs"


@pytest.fixture(autouse=True)
def _fresh_limits():
    from foundry_router import rate_limit
    rate_limit.reset()
    yield
    rate_limit.reset()


def _beat(svc, project, features=RESET, sid="coordinator:b", slot=None, slot_pool=None,
          client_id="coord"):
    if isinstance(slot, dict) and slot.get("status_at") == "now":
        slot = {**slot, "status_at": time.time()}
    svc.control.heartbeat({"source": {"id": sid, "kind": "coordinator", "version": "0.181.354"},
                           "contract": "foundry.cc.v1", "coordinator_version": "0.181.354",
                           "features": list(features), "projects": [project],
                           **({"tracks": {project: {"slots": {"slot-2": slot}}}}
                              if slot is not None else {}),
                           **({"slot_pool": {project: {"slot-2": {"ts": 1.0, **slot_pool}}}}
                              if slot_pool else {})},
                          {"client_id": client_id, "projects": []})


def _key(svc, name="slot-2"):
    return next((c for c in svc.config_store.config.clients if c.name == name), None)


def _windows(app, client, unlock=True, **cfg):
    """slot-2 enrolled as a Windows slot of animaluprising (admin's), with a known slot key and
    a lanes key; son owns crashmageddon; both coordinators online and ready for the move."""
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    svc.machines.db.execute("UPDATE machines SET os='windows' WHERE name='slot-2'")
    svc.automation.put_slot("animaluprising", "slot-2", {
        "os": "windows", "host": "slotadmin@192.168.0.52", "studio_gate": True,
        "lanes_user": "slotlanes", **cfg}, "test")
    from foundry_router.machines import LANES_KEY_NOTE

    def keys(raw):
        for c in raw["clients"]:
            if c["name"] == "slot-2":
                c["key_hash"] = hash_key(OLD_SLOT_KEY)
        raw["clients"] += [{
            "name": "slot-2-lanes", "key_hash": hash_key(OLD_LANES_KEY), "scopes": ["secrets"],
            "projects": ["animaluprising"], "slots": ["slot-2"], "enabled": True,
            "note": f"{LANES_KEY_NOTE} of slot-2: its lanes account slotlanes"}, {
            "name": "coord", "key_hash": hash_key(COORD_KEY),
            "scopes": ["inference", "orchestration"], "enabled": True}, {
            "name": "other", "key_hash": hash_key(OTHER_KEY),
            "scopes": ["inference", "orchestration"], "enabled": True}, {
            "name": "adm", "key_hash": hash_key("fnd_admin354_key_1234567"),
            "scopes": ["admin"], "enabled": True}]
    svc.config_store.save(keys)
    if unlock:
        svc.secret_store.initialize(PASS)
    _beat(svc, "crashmageddon")
    _beat(svc, "animaluprising", sid="coordinator:ws", slot=dict(SCRIPTS_OK))
    return svc


def _assign(client, to="crashmageddon"):
    return client.post("/admin/api/machines/slot-2/assign", json={"project": to})


def _release(svc, project="animaluprising", sid="coordinator:ws"):
    a = svc.control.claim(sid, [project], [])
    a = [x for x in a if x["kind"] == "slot_release"][0]
    svc.control.report(a["action_id"], sid, "applied", "released", {})


def _moved(app, client):
    svc = _windows(app, client)
    r = _assign(client)
    assert r.status_code == 200 and r.json()["state"] == "releasing", r.text
    _release(svc)
    m = svc.machines.get("slot-2")
    assert m["project"] == "crashmageddon" and SP.pending(m) and m["roblox_owner"] == "son"
    return svc, m


def _stage(client, m, attempt="a1b2c3d4", headers=COORD, **extra):
    return client.post(PW_PATH, headers=headers, json={
        "project": "crashmageddon", "slot": "slot-2", "signin_id": m["signin_id"],
        "attempt": attempt, "password": PW, **extra})


def _key_confirm(client, m, sid=None, headers=COORD):
    return client.post(PW_PATH, headers=headers, json={
        "project": "crashmageddon", "slot": "slot-2", "signin_id": sid or m["signin_id"],
        "attempt": "a1b2c3d4", "slot_key_confirm": True})


def _kinds(svc):
    return [e.get("kind") or e.get("event") for e in svc.machines.events(300)]


# ------------------------------------------------------------------------- contract 1

def test_a_windows_move_gives_the_slot_a_new_key_the_reset_carries(app, client, users_on):
    svc, m = _moved(app, client)
    k = _key(svc)
    # the old value stops at once; the key holds only the new value's hash
    assert k.key_hash != hash_key(OLD_SLOT_KEY) and not getattr(k, "key", None)
    assert k.owner == "son" and k.projects == ["crashmageddon"] and k.enabled
    held = svc.secret_store.slot_key_held("slot-2")
    assert held["signin_id"] == m["signin_id"] and held["key_hash"] == k.key_hash
    # the lanes key: off, its value retired (account-setup makes it again)
    lk = _key(svc, "slot-2-lanes")
    assert lk.enabled is False and lk.key_hash != hash_key(OLD_LANES_KEY)
    # no "make a new code" note any more; an event without the value
    mv = SP.moves(svc.machines.db, "slot-2", 1)[0]
    assert mv["state"] == "moved" and "make a new code" not in mv["detail"], mv["detail"]
    assert "slot_key_renewed" in _kinds(svc)
    # the stage of this sign-in's password carries it (no-store), again until confirmed
    r = _stage(client, m)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    value = r.json()["slot_key"]
    assert hash_key(value) == k.key_hash and SecretStore.SLOT_KEY_RE.match(value)
    assert _stage(client, m, attempt="b1b2c3d4").json()["slot_key"] == value
    # the new key works and the old one does not
    assert client.get("/v1/foundry/secrets/bundle?project=crashmageddon&slot=slot-2",
                      headers={"Authorization": "Bearer " + value}).status_code != 401
    assert client.get("/v1/foundry/secrets/bundle?project=crashmageddon&slot=slot-2",
                      headers={"Authorization": "Bearer " + OLD_SLOT_KEY}).status_code == 401
    # never in a pull, an event or the store's listing; logs can scrub it
    groups = svc.secret_store.groups()
    assert all(value != s["value"] for s in svc.secret_store.bundle(groups + ["shared"]))
    assert value not in json.dumps(svc.machines.events(300))
    assert value in svc.secret_store.known_values()
    assert "slot_key" not in json.dumps(svc.secret_store.list())
    # the key confirm: a stale sign-in, then the right one, then none held any more
    r = _key_confirm(client, m, sid="0123456789abcdef")
    assert r.status_code == 409 and r.json()["error"]["code"] == "stale"
    r = _key_confirm(client, m)
    assert r.status_code == 200 and r.json()["state"] == "delivered", r.text
    assert "slot_key_delivered" in _kinds(svc) and value not in json.dumps(svc.machines.events(300))
    r = _key_confirm(client, m)
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_delivery"
    assert "slot_key" not in _stage(client, m, attempt="c1b2c3d4").json()
    assert svc.secret_store.slot_key_held("slot-2") is None


def test_only_a_coordinator_key_of_the_project_confirms_the_key(app, client, users_on):
    svc, m = _moved(app, client)
    r = _key_confirm(client, m, headers={"Authorization": "Bearer " + OTHER_KEY})
    assert r.status_code == 403
    r = _key_confirm(client, m, headers=ADMIN)
    assert r.status_code in (401, 403)
    assert svc.secret_store.slot_key_held("slot-2") is not None


def test_a_held_key_the_slot_key_no_longer_has_is_dropped(app, client, users_on):
    svc, m = _moved(app, client)

    def rotate(raw):              # a new code since the move
        for c in raw["clients"]:
            if c["name"] == "slot-2":
                c["key_hash"] = hash_key("fnd_newcode354_key_abcdefghij")
    svc.config_store.save(rotate)
    r = _stage(client, m)
    assert r.status_code == 200 and "slot_key" not in r.json()
    assert svc.secret_store.slot_key_held("slot-2") is None and "slot_key_dropped" in _kinds(svc)


def test_a_revoked_slot_key_is_not_handed_out(app, client, users_on):
    svc, m = _moved(app, client)
    assert client.post("/admin/api/machines/slot-2/revoke").status_code == 200
    r = _stage(client, m)
    assert r.status_code == 200 and "slot_key" not in r.json()
    # v0.181.354 (fix): the coordinator is told, so it does not reset the slot keyless
    assert "turned off" in r.json()["slot_key_missing"]


def test_deleting_the_machine_drops_the_held_key(app, client, users_on):
    svc, m = _moved(app, client)
    assert client.delete("/admin/api/machines/slot-2").status_code == 200
    assert svc.secret_store.slot_key_held("slot-2") is None


def test_moving_again_replaces_the_held_key(app, client, users_on):
    svc, m = _moved(app, client)
    first = svc.secret_store.slot_key_held("slot-2")
    # back to the admin's project (a sign-in pending: it changes users again)
    _beat(svc, "animaluprising", sid="coordinator:ws")
    _beat(svc, "crashmageddon", sid="coordinator:b", slot=dict(SCRIPTS_OK))
    r = _assign(client, "animaluprising")
    assert r.status_code == 200, r.text
    _release(svc, "crashmageddon", "coordinator:b")
    m2 = svc.machines.get("slot-2")
    assert m2["project"] == "animaluprising" and m2["signin_id"] != m["signin_id"]
    held = svc.secret_store.slot_key_held("slot-2")
    assert held["signin_id"] == m2["signin_id"] and held["key_hash"] != first["key_hash"]
    assert held["key_hash"] == _key(svc).key_hash and not getattr(_key(svc), "owner", "")
    assert "slot_key_dropped" in _kinds(svc)


def test_a_linux_slot_keeps_its_key_value(app, client, users_on):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)

    def known(raw):
        for c in raw["clients"]:
            if c["name"] == "slot-2":
                c["key_hash"] = hash_key(OLD_SLOT_KEY)
    svc.config_store.save(known)
    svc.secret_store.initialize(PASS)
    _beat(svc, "crashmageddon", features=SIGNIN)
    assert _assign(client).status_code == 200
    _beat(svc, "animaluprising", features=("slot_pool",), sid="coordinator:ws")
    _release(svc)
    m = svc.machines.get("slot-2")
    assert m["project"] == "crashmageddon" and SP.pending(m)
    assert _key(svc).key_hash == hash_key(OLD_SLOT_KEY)      # an admin's key: kept, as before
    assert svc.secret_store.slot_key_held("slot-2") is None


# ------------------------------------------------------------------------- contract 3

@pytest.mark.parametrize("slot, want, repair", [
    (None, "no coordinator of animaluprising online reports its scripts", False),
    ({"os": "windows", "scripts": "0.181.353", "status_at": 1.0}, "older than v0.181.354", True),
    ({"os": "windows", "status_at": 1.0}, "no release mark", True),
    ({**SCRIPTS_OK, "scripts_behind": "slot scripts v0.181.354, these need v0.181.355"},
     "are behind", True),
    ({**SCRIPTS_OK, "status_stale": "status not read since 12:00"}, "not read lately", False),
    ({"os": "windows", "scripts": "0.181.354"}, "has not read its status yet", False),
])
def test_the_move_waits_for_the_slots_scripts(app, client, users_on, slot, want, repair):
    svc = _windows(app, client)
    _beat(svc, "animaluprising", sid="coordinator:ws", slot=slot)
    r = _assign(client)
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin", r.text
    assert want in r.json()["error"]["message"]
    assert ("install\\slot.ps1 -Repair" in r.json()["error"]["message"]) is repair
    assert svc.machines.get("slot-2")["project"] == "animaluprising"
    # a newer release passes
    _beat(svc, "animaluprising", sid="coordinator:ws",
          slot={"os": "windows", "scripts": "0.181.360", "status_at": "now"})
    assert _assign(client).status_code == 200


def test_the_move_needs_profile_reset_on_the_new_projects_coordinators(app, client, users_on):
    svc = _windows(app, client)
    _beat(svc, "crashmageddon", features=SIGNIN + ("studio_reset",), sid="coordinator:c")
    r = _assign(client)
    assert r.status_code == 409 and "older than v0.181.354" in r.json()["error"]["message"]
    assert "coordinator:c" in r.json()["error"]["message"]


@pytest.mark.parametrize("unlock", [False, True])
def test_the_move_needs_the_secret_store_unlocked(app, client, users_on, unlock):
    svc = _windows(app, client, unlock=unlock)
    if unlock:
        svc.secret_store.lock()
    r = _assign(client)
    assert r.status_code == 409 and "Access → Secrets" in r.json()["error"]["message"]
    assert ("locked" if unlock else "uninitialized") in r.json()["error"]["message"]


def test_a_release_that_lands_after_the_gate_closed_gives_the_slot_back(app, client, users_on):
    svc = _windows(app, client)
    assert _assign(client).status_code == 200
    # the slot's scripts read as behind before the old coordinator released it
    _beat(svc, "animaluprising", sid="coordinator:ws",
          slot={**SCRIPTS_OK, "scripts_behind": "slot scripts behind"})
    _release(svc)
    m = svc.machines.get("slot-2")
    assert m["project"] == "animaluprising" and not SP.pending(m)
    assert SP.moves(svc.machines.db, "slot-2", 1)[0]["state"] == "failed"
    assert _key(svc).key_hash == hash_key(OLD_SLOT_KEY)
    assert svc.secret_store.slot_key_held("slot-2") is None


# ------------------------------------------------------------------------- studio_sync

def test_a_windows_slot_never_moves_into_a_manual_sync_project(app, client, users_on):
    svc = _windows(app, client)
    _deploy(app, "crashmageddon", {"test_place_id": 333, "studio_sync": "manual"})
    r = _assign(client)
    assert r.status_code == 409 and r.json()["error"]["code"] == "studio_sync", r.text
    msg = r.json()["error"]["message"]
    assert "studio_sync is manual" in msg and "rojo or mcp_push" in msg and "D64" in msg
    _deploy(app, "crashmageddon", {"test_place_id": 333, "studio_sync": "mcp_push"})
    _beat(svc, "crashmageddon")
    assert _assign(client).status_code == 200


def test_a_linux_slot_may_move_into_a_manual_sync_project(app, client):
    svc = _slot(app, client)
    _deploy(app, "crashmageddon", {"studio_sync": "manual"})
    r = _assign(client)
    assert r.status_code == 200 and r.json()["state"] == "releasing", r.text


def test_a_users_own_move_names_the_manual_sync_plainly(son, app, client):      # noqa: F811
    svc = son
    svc.machines.db.execute("UPDATE machines SET os='windows' WHERE name='slot-2'")
    _deploy(app, "crashmageddon", {"studio_sync": "manual"})
    r = client.post("/auth/me/slots/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "studio_sync", r.text
    assert "rojo or mcp_push" in r.json()["error"]["message"]
    assert svc.machines.get("slot-2")["project"] == "animaluprising"


# ------------------------------------------------------------------------- C-6, C-7, C-9, C-12

def test_a_confirm_staged_for_an_earlier_sign_in_is_stale(app, client, users_on):
    svc, m = _moved(app, client)
    svc.secret_store.stage_studio_password("slot-2", "e1e2e3e4", PW, "son", "fedcba9876543210")
    r = client.post(PW_PATH, headers=COORD, json={
        "project": "crashmageddon", "slot": "slot-2", "signin_id": m["signin_id"],
        "attempt": "e1e2e3e4", "account": "slotstudio", "confirm": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "stale", r.text
    assert svc.secret_store.studio_password_meta("slot-2")["set"] is False
    # staged for this sign-in: confirmed
    assert _stage(client, m, attempt="f1f2f3f4").status_code == 200
    r = client.post(PW_PATH, headers=COORD, json={
        "project": "crashmageddon", "slot": "slot-2", "signin_id": m["signin_id"],
        "attempt": "f1f2f3f4", "account": "slotstudio", "confirm": True})
    assert r.status_code == 200 and r.json()["state"] == "current"


def test_the_store_confirm_checks_the_sign_in(tmp_path):
    st = SecretStore(tmp_path / "s.sqlite")
    st.initialize(PASS)
    st.stage_studio_password("slot-2", "a1b2c3d4", PW, "son", "sid1")
    assert st.confirm_studio_password("slot-2", "a1b2c3d4", "slotstudio", signin_id="sid2") == ""
    assert st.confirm_studio_password("slot-2", "a1b2c3d4", "slotstudio", signin_id="sid1") == "set"
    assert st.confirm_studio_password("slot-2", "a1b2c3d4", "slotstudio", signin_id="sid2") == ""
    assert st.confirm_studio_password("slot-2", "a1b2c3d4", "slotstudio",
                                      signin_id="sid1") == "again"


def test_my_account_opens_only_the_current_password(son, client):              # noqa: F811
    svc = son
    svc.machines.db.execute("UPDATE machines SET os='windows', roblox_owner='son', "
                            "signin_id='sid1' WHERE name='slot-2'")
    svc.secret_store.initialize(PASS)
    svc.secret_store.stage_studio_password("slot-2", "a1b2c3d4", PW, "son", "sid1")
    svc.secret_store.confirm_studio_password("slot-2", "a1b2c3d4", "slotstudio")
    svc.secret_store.stage_studio_password("slot-2", "b1b2c3d4", "Zyxw-Vuts-9876-Rqpn-Mkjh",
                                           "son", "sid1")
    # a pending row that cannot be opened: the owner still reads the current one
    svc.secret_store.conn.execute("UPDATE studio_passwords SET ciphertext=X'00' WHERE "
                                  "which='pending'")
    r = client.post("/auth/me/slots/slot-2/studio-password", json={})
    assert r.status_code == 200, r.text
    assert r.json()["password"] == PW and "Zyxw" not in r.text and r.json()["pending"] is True


def test_the_admin_still_sees_the_pending_password(app, client, users_on):
    svc, m = _moved(app, client)
    assert _stage(client, m).status_code == 200
    v = client.post("/admin/api/machines/slot-2/studio-password", headers=ADMIN, json={}).json()
    assert v["pending_password"] == PW


def test_a_stage_needs_a_due_reset(app, client, users_on):
    svc, m = _moved(app, client)
    svc.machines.db.execute("UPDATE machines SET signin_ok=signin_id WHERE name='slot-2'")
    r = _stage(client, m)
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_due"
    # its (admin's) coordinator reports the slot not ready for this sign-in: a reset is due
    _beat(svc, "crashmageddon", slot_pool={"state": "error", "signin_id": m["signin_id"]})
    assert _stage(client, m).status_code == 200


def test_windows_is_read_from_the_machine_row(app, client, users_on):
    svc, m = _moved(app, client)
    # the project's settings say windows, the row says linux: not a Windows slot
    svc.machines.db.execute("UPDATE machines SET os='linux' WHERE name='slot-2'")
    r = _stage(client, m)
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_windows"
    # the row says windows, the settings name no os: a Windows slot
    svc.machines.db.execute("UPDATE machines SET os='windows' WHERE name='slot-2'")
    svc.automation.put_slot("crashmageddon", "slot-2", {}, "test", remove=("os",))
    from foundry_router.secrets_api import slot_settings
    assert "os" not in slot_settings(svc, "crashmageddon", "slot-2")
    assert _stage(client, m).status_code == 200


# ------------------------------------------------------------------------- the store

def test_the_store_holds_one_slot_key_per_machine(tmp_path):
    st = SecretStore(tmp_path / "s.sqlite")
    with pytest.raises(SecretStoreError) as e:
        st.hold_slot_key("slot-2", "0123456789abcdef", "fnd_" + "a" * 40, "h1")
    assert e.value.status == 503                                    # no passphrase yet
    st.initialize(PASS)
    for bad, sid in (("short", "0123456789abcdef"), ("has space " + "a" * 30, "0123456789abcdef"),
                     ("fnd_" + "a" * 40, "not hex!")):
        with pytest.raises(SecretStoreError):
            st.hold_slot_key("slot-2", sid, bad, "h1")
    v1, v2 = "fnd_" + "a" * 40, "fnd_" + "b" * 40
    st.hold_slot_key("slot-2", "0123456789abcdef", v1, "h1")
    assert st.slot_key_delivery("slot-2", "0123456789abcdef") == {"value": v1, "key_hash": "h1"}
    assert st.slot_key_delivery("slot-2", "fedcba9876543210") is None   # another sign-in
    st.hold_slot_key("slot-2", "fedcba9876543210", v2, "h2")           # a later move replaces
    assert st.slot_key_delivery("slot-2", "0123456789abcdef") is None
    assert st.slot_key_held("slot-2")["key_hash"] == "h2"
    assert v2 in st.known_values() and v1 not in st.known_values()
    # a new passphrase keeps it; locked, its facts only
    st.change_passphrase(PASS, PASS + " new")
    st.lock()
    assert st.slot_key_held("slot-2")["signin_id"] == "fedcba9876543210"
    with pytest.raises(SecretStoreError):
        st.slot_key_delivery("slot-2", "fedcba9876543210")
    st.unlock(PASS + " new")
    assert st.slot_key_delivery("slot-2", "fedcba9876543210")["value"] == v2
    # a ciphertext moved to another machine's row does not open
    st.conn.execute("INSERT INTO slot_key_deliveries SELECT 'slot-9', signin_id, key_hash, "
                    "ciphertext, nonce, key_id, made_at FROM slot_key_deliveries")
    with pytest.raises(SecretStoreError) as e:
        st.slot_key_delivery("slot-9", "fedcba9876543210")
    assert e.value.code == "corrupt"
    st.change_passphrase(PASS + " new", PASS)                       # dropped, the rest kept
    assert st.slot_key_held("slot-9") is None
    assert not st.drop_slot_key("slot-2", "0123456789abcdef")
    assert st.drop_slot_key("slot-2", "fedcba9876543210") and st.slot_key_held("slot-2") is None


# ------------------------------------------------------------------------- fix round 1

def test_a_scripts_reading_older_than_three_hours_is_refused(app, client, users_on):
    svc = _windows(app, client)
    old = time.time() - 4 * 3600
    _beat(svc, "animaluprising", sid="coordinator:ws", slot={**SCRIPTS_OK, "status_at": old})
    r = _assign(client)
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin", r.text
    msg = r.json()["error"]["message"]
    assert "last read at " + time.strftime("%Y-%m-%d %H:%M", time.localtime(old)) in msg, msg
    assert "more than 3 hours" in msg and "wait until the slot is idle" in msg
    assert "reads it again" in msg and "-Repair" not in msg and "upgrade" not in msg
    assert svc.machines.get("slot-2")["project"] == "animaluprising"
    # read again (the slot idle): the move goes ahead
    _beat(svc, "animaluprising", sid="coordinator:ws", slot=dict(SCRIPTS_OK))
    assert _assign(client).status_code == 200


@pytest.mark.parametrize("how", ["offline", "none"])
def test_an_offline_current_project_is_told_to_start_its_coordinator(app, client, users_on,
                                                                      how):
    svc = _windows(app, client)
    if how == "offline":
        svc.control.db.execute("UPDATE cc_sources SET last_seen=0 WHERE "
                               "source_id='coordinator:ws'")
    else:
        svc.control.db.execute("DELETE FROM cc_sources WHERE source_id='coordinator:ws'")
    r = _assign(client)
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin", r.text
    msg = r.json()["error"]["message"]
    assert "animaluprising's coordinator must be online to read the slot's scripts first" in msg
    assert "start animaluprising's coordinator" in msg
    assert "remove the slot" in msg and "install\\slot.ps1" in msg
    assert "add it again for the new owner" in msg and "upgrade" not in msg
    assert svc.machines.get("slot-2")["project"] == "animaluprising"


def test_a_move_whose_new_key_was_not_kept_says_so_at_the_stage(app, client, users_on,
                                                                 monkeypatch):
    svc = _windows(app, client)

    def boom(*a, **k):
        raise SecretStoreError("the secret store is locked", "locked", 503)
    monkeypatch.setattr(svc.secret_store, "hold_slot_key", boom)
    assert _assign(client).status_code == 200
    _release(svc)
    m = svc.machines.get("slot-2")
    assert m["project"] == "crashmageddon" and SP.pending(m)
    assert _key(svc).key_hash != hash_key(OLD_SLOT_KEY)          # the old value stops anyway
    assert svc.secret_store.slot_key_held("slot-2") is None
    assert "slot_key_missing" in _kinds(svc)
    r = _stage(client, m)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    lost = r.json()["slot_key_missing"]
    assert "could not keep" in lost and "locked" in lost and "slot_key" not in r.json()
    assert _stage(client, m, attempt="b1b2c3d4").json()["slot_key_missing"] == lost
    # a new code (the installer gives the slot a working key): the record goes

    def newcode(raw):
        for c in raw["clients"]:
            if c["name"] == "slot-2":
                c["key_hash"] = hash_key("fnd_newcode354_key_abcdefghij")
    svc.config_store.save(newcode)
    r = _stage(client, m, attempt="c1b2c3d4")
    assert r.status_code == 200 and "slot_key_missing" not in r.json(), r.text
    assert "slot_key" not in r.json() and "slot_key_missing_cleared" in _kinds(svc)


def test_a_move_whose_key_was_turned_off_instead_says_so_at_the_stage(app, client, users_on,
                                                                       monkeypatch):
    svc = _windows(app, client)
    from foundry_router import owners as O
    real = O.set_owner

    def failing(*a, **k):
        if a[1] == "client":
            raise RuntimeError("the config could not be written")
        return real(*a, **k)
    monkeypatch.setattr(O, "set_owner", failing)
    assert _assign(client).status_code == 200
    _release(svc)
    m = svc.machines.get("slot-2")
    assert m["project"] == "crashmageddon" and SP.pending(m)
    assert _key(svc).enabled is False and svc.secret_store.slot_key_held("slot-2") is None
    r = _stage(client, m)
    assert r.status_code == 200, r.text
    assert "turned off instead" in r.json()["slot_key_missing"] and "slot_key" not in r.json()
    # moving again (a new sign-in) clears it with the sign-in it was bound to
    monkeypatch.setattr(O, "set_owner", real)
    _beat(svc, "animaluprising", sid="coordinator:ws")
    _beat(svc, "crashmageddon", sid="coordinator:b", slot=dict(SCRIPTS_OK))
    assert _assign(client, "animaluprising").status_code == 200
    _release(svc, "crashmageddon", "coordinator:b")
    assert svc.machines.db.query_one("SELECT * FROM slot_key_missing WHERE machine='slot-2'") \
        is None


def test_the_slot_key_goes_only_over_https_allow_http_or_loopback(app, client, users_on):
    from fastapi.testclient import TestClient
    from tests.test_account_v319 import Peer
    svc, m = _moved(app, client)

    def no_http(raw):
        raw.setdefault("secrets", {}).update({"allow_http": False, "https_enabled": True})
    svc.config_store.save(no_http)
    r = _stage(client, m)
    assert r.status_code == 200 and r.json()["slot_key_withheld"] == "http", r.text
    assert "slot_key" not in r.json() and "slot_key_withheld" in _kinds(svc)
    assert svc.secret_store.slot_key_held("slot-2") is not None       # kept for a later stage
    # a forwarding header naming loopback changes nothing (the socket's own peer decides)
    r = _stage(client, m, attempt="b1b2c3d4",
               headers={**COORD, "X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"})
    assert r.json().get("slot_key_withheld") == "http" and "slot_key" not in r.json()
    # over https
    r = _stage(TestClient(app, base_url="https://testserver"), m, attempt="c1b2c3d4")
    assert r.status_code == 200 and hash_key(r.json()["slot_key"]) == _key(svc).key_hash, r.text
    value = r.json()["slot_key"]
    # over http from loopback (the coordinator on the router's own PC)
    r = _stage(TestClient(Peer(app, "127.0.0.1")), m, attempt="d1b2c3d4")
    assert r.status_code == 200 and hash_key(r.json()["slot_key"]) == _key(svc).key_hash, r.text
    # over http from the LAN
    r = _stage(TestClient(Peer(app, "192.168.0.20")), m, attempt="e1b2c3d4")
    assert r.json().get("slot_key_withheld") == "http" and "slot_key" not in r.json()
    assert value not in json.dumps(svc.machines.events(300))         # never the value
    # http allowed again (the default)
    svc.config_store.save(lambda raw: raw["secrets"].update({"allow_http": True}))
    assert "slot_key" in _stage(client, m, attempt="f1b2c3d4").json()


def test_a_confirmed_sign_in_drops_a_key_whose_confirm_was_lost(app, client, users_on):
    svc, m = _moved(app, client)
    assert "slot_key" in _stage(client, m).json()
    sid = m["signin_id"]
    # the reseed passed with the new key; its key confirm never reached the router
    _beat(svc, "crashmageddon", slot_pool={"state": "ready", "signin_id": sid,
                                           "signed_out": sid})
    assert client.get("/admin/api/slot-pool").status_code == 200
    assert not SP.pending(svc.machines.get("slot-2"))
    assert svc.secret_store.slot_key_held("slot-2") is None
    dropped = [e for e in svc.machines.events(300)
               if (e.get("kind") or e.get("event")) == "slot_key_dropped"]
    assert dropped and "confirmed" in json.dumps(dropped)
    r = _key_confirm(client, m)
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_delivery"


def test_a_key_held_for_an_earlier_sign_in_is_dropped_at_the_stage(app, client, users_on):
    svc, m = _moved(app, client)
    svc.secret_store.hold_slot_key("slot-2", "0123456789abcdef", "fnd_" + "z" * 40, "hx")
    r = _stage(client, m)
    assert r.status_code == 200 and "slot_key" not in r.json(), r.text
    assert svc.secret_store.slot_key_held("slot-2") is None
    assert "moved on" in json.dumps(svc.machines.events(300))


# ------------------------------------------------------------------------- fix round 2

def _damage_held_key(svc, name="slot-2"):
    r = svc.secret_store.conn.execute("SELECT ciphertext FROM slot_key_deliveries WHERE "
                                      "machine=?", (name,)).fetchone()
    ct = bytearray(r["ciphertext"])
    ct[0] ^= 0xFF
    svc.secret_store.conn.execute("UPDATE slot_key_deliveries SET ciphertext=? WHERE machine=?",
                                  (bytes(ct), name))


def _new_code(svc):
    def mutate(raw):
        for c in raw["clients"]:
            if c["name"] == "slot-2":
                c["key_hash"] = hash_key("fnd_newcode354_key_abcdefghij")
    svc.config_store.save(mutate)


def test_a_held_key_lost_at_a_passphrase_change_says_so_at_the_stage(app, client, users_on):
    svc, m = _moved(app, client)
    value = _stage(client, m).json()["slot_key"]
    _damage_held_key(svc)
    r = client.post("/admin/api/secrets/passphrase", json={"old": PASS, "new": PASS + " new"})
    assert r.status_code == 200, r.text
    assert svc.secret_store.slot_key_held("slot-2") is None          # dropped, the rest kept
    rec = svc.machines.db.query_one("SELECT * FROM slot_key_missing WHERE machine='slot-2'")
    assert rec["signin_id"] == m["signin_id"] and rec["key_hash"] == _key(svc).key_hash
    kinds = _kinds(svc)
    assert "slot_key_missing" in kinds and "slot_key_dropped" in kinds
    assert value not in json.dumps(svc.machines.events(300))         # never the value
    # the stage says so (the coordinator stops before its reset), again on a retry
    r = _stage(client, m, attempt="b1b2c3d4")
    assert r.status_code == 200 and "slot_key" not in r.json(), r.text
    lost = r.json()["slot_key_missing"]
    assert "could not be read when the store's key changed" in lost
    assert _stage(client, m, attempt="c1b2c3d4").json()["slot_key_missing"] == lost
    # a new code (the installer gives the slot a working key): the record goes
    _new_code(svc)
    r = _stage(client, m, attempt="d1b2c3d4")
    assert r.status_code == 200 and "slot_key_missing" not in r.json(), r.text


def test_a_lost_held_key_the_slot_key_no_longer_had_is_only_dropped(app, client, users_on):
    svc, m = _moved(app, client)
    _damage_held_key(svc)
    # a new code since the move: the held value was dead anyway
    _new_code(svc)
    r = client.post("/admin/api/secrets/passphrase", json={"old": PASS, "new": PASS + " new"})
    assert r.status_code == 200, r.text
    assert svc.secret_store.slot_key_held("slot-2") is None
    assert svc.machines.db.query_one("SELECT * FROM slot_key_missing WHERE machine='slot-2'") \
        is None
    assert "slot_key_dropped" in _kinds(svc) and "slot_key_missing" not in _kinds(svc)
    r = _stage(client, m)
    assert r.status_code == 200 and "slot_key_missing" not in r.json(), r.text
    assert "slot_key" not in r.json()


# ------------------------------------------------------------------------- fix round (R354)

BUNDLE = "/v1/foundry/secrets/bundle?project={}&slot=slot-2"


def _bind_lanes_key(svc):
    """The lanes key as the router makes it: bound to the slot key's current value (so it
    pulls with the slot key's projects until the move)."""
    from foundry_router.machines import slot_key_tag
    tag = slot_key_tag(_key(svc))

    def mutate(raw):
        for c in raw["clients"]:
            if c["name"] == "slot-2-lanes":
                c["note"] = c["note"] + f"; bound to slot key {tag}"
    svc.config_store.save(mutate)


def test_no_old_key_value_reads_the_new_project_during_the_move(app, client, users_on,
                                                                monkeypatch):
    """R354-1: the narrowing to the new project and the lanes key's end (and the slot key's
    old value's) are one save: after every config save of the move, neither old value pulls
    the new project's bundle, and no saved state has the lanes key on with the new project."""
    svc = _windows(app, client)
    _bind_lanes_key(svc)
    # before the move both old values pull their own project, not the new one
    for v in (OLD_SLOT_KEY, OLD_LANES_KEY):
        h = {"Authorization": "Bearer " + v}
        assert client.get(BUNDLE.format("animaluprising"), headers=h).status_code \
            not in (401, 403)
        assert client.get(BUNDLE.format("crashmageddon"), headers=h).status_code in (401, 403)
    assert _assign(client).status_code == 200
    real = svc.config_store.save
    seen, bad = [], []
    busy = []

    def watched(*a, **k):
        out = real(*a, **k)
        if busy:                       # a save made by a pull below (a revoked lanes key)
            return out
        busy.append(1)
        try:
            ks = {c.name: c for c in svc.config_store.config.clients}
            sk, lk = ks["slot-2"], ks["slot-2-lanes"]
            state = (list(sk.projects or []), sk.key_hash == hash_key(OLD_SLOT_KEY),
                     list(lk.projects or []), bool(lk.enabled),
                     lk.key_hash == hash_key(OLD_LANES_KEY))
            seen.append(state)
            if state[0] == ["crashmageddon"] and state[1]:
                bad.append(("slot key: old value with the new project", state))
            if state[2] == ["crashmageddon"] and state[3]:
                bad.append(("lanes key: on with the new project", state))
            for v in (OLD_SLOT_KEY, OLD_LANES_KEY):
                r = client.get(BUNDLE.format("crashmageddon"),
                               headers={"Authorization": "Bearer " + v})
                if r.status_code not in (401, 403):
                    bad.append((v[:12], r.status_code, state))
        finally:
            busy.clear()
        return out
    monkeypatch.setattr(svc.config_store, "save", watched)
    _release(svc)
    monkeypatch.setattr(svc.config_store, "save", real)
    m = svc.machines.get("slot-2")
    assert m["project"] == "crashmageddon" and SP.pending(m)
    assert not bad, bad
    # the narrowing save itself was seen: the lanes key already off, both values retired
    assert any(s[2] == ["crashmageddon"] and not s[3] and not s[4] and not s[1]
               for s in seen), seen
    lk = _key(svc, "slot-2-lanes")
    assert lk.enabled is False and lk.projects == ["crashmageddon"]
    # the new slot key (held for the reset) still works for the new project
    value = _stage(client, m).json()["slot_key"]
    assert client.get(BUNDLE.format("crashmageddon"),
                      headers={"Authorization": "Bearer " + value}).status_code != 401


def test_narrow_keys_closes_the_old_values_only_when_asked(app, client, users_on):
    svc = _windows(app, client)
    m = svc.machines.get("slot-2")
    changed = SP.narrow_keys(svc, m, "crashmageddon", "t")
    assert set(changed) == {"slot-2", "slot-2-lanes"}
    assert _key(svc).key_hash == hash_key(OLD_SLOT_KEY)
    assert _key(svc, "slot-2-lanes").enabled is True
    changed = SP.narrow_keys(svc, m, "animaluprising", "t", close_old=True)
    assert set(changed) == {"slot-2", "slot-2-lanes"}
    sk, lk = _key(svc), _key(svc, "slot-2-lanes")
    assert sk.key_hash != hash_key(OLD_SLOT_KEY) and sk.enabled is True
    assert lk.enabled is False and lk.key_hash != hash_key(OLD_LANES_KEY)
    assert sk.projects == lk.projects == ["animaluprising"]


def _http_only(svc, https=True):
    def mutate(raw):
        raw.setdefault("secrets", {}).update({"allow_http": False, "https_enabled": https})
    svc.config_store.save(mutate)


def _route_beat(cl, project="crashmageddon", sid="coordinator:b"):
    r = cl.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json={
        "source": {"id": sid, "kind": "coordinator", "version": "0.181.354"},
        "contract": "foundry.cc.v1", "coordinator_version": "0.181.354",
        "features": list(RESET), "projects": [project]})
    assert r.status_code == 200, r.text
    return r


def test_the_heartbeat_route_records_how_the_source_came(app, client, users_on):
    from fastapi.testclient import TestClient
    from tests.test_account_v319 import Peer
    svc = _windows(app, client)

    def transport():
        s = next(x for x in svc.control.sources() if x["source_id"] == "coordinator:b")
        return s["detail"].get("transport")
    _route_beat(TestClient(Peer(app, "192.168.0.20")))
    assert transport() == {"scheme": "http", "loopback": False}
    # a forwarding header naming loopback changes nothing; nor does a payload's own claim
    r = TestClient(Peer(app, "192.168.0.20")).post(
        "/v1/foundry/telemetry/heartbeat",
        headers={**COORD, "X-Forwarded-For": "127.0.0.1", "X-Forwarded-Proto": "https"},
        json={"source": {"id": "coordinator:b", "kind": "coordinator", "version": "0.181.354"},
              "contract": "foundry.cc.v1", "coordinator_version": "0.181.354",
              "features": list(RESET),
              "projects": ["crashmageddon"], "transport": {"scheme": "https", "loopback": True}})
    assert r.status_code == 200 and transport() == {"scheme": "http", "loopback": False}
    _route_beat(TestClient(Peer(app, "127.0.0.1")))
    assert transport() == {"scheme": "http", "loopback": True}
    _route_beat(TestClient(app, base_url="https://testserver"))
    assert transport()["scheme"] == "https"
    # an in-process heartbeat records none
    _beat(svc, "crashmageddon")
    assert transport() is None


def test_the_move_waits_for_a_coordinator_that_can_take_the_new_key(app, client, users_on):
    """R354-3: with http not allowed for secrets, a Windows move to another user is refused
    while a fresh coordinator of the new project heart-beats over plain http from the LAN (or
    has not said how it calls), before the old key stops."""
    from fastapi.testclient import TestClient
    from tests.test_account_v319 import Peer
    svc = _windows(app, client)
    _http_only(svc)
    lan = TestClient(Peer(app, "192.168.0.20"))
    _route_beat(lan)
    r = _assign(client)
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin", r.text
    msg = r.json()["error"]["message"]
    assert "coordinator:b reaches the router over plain http" in msg, msg
    assert "the router's HTTPS address (its HTTPS port" in msg
    assert "allow http on Access → Secrets" in msg and "Assign to again" in msg
    # nothing changed: the slot, its old key and its lanes key
    assert svc.machines.get("slot-2")["project"] == "animaluprising"
    assert _key(svc).key_hash == hash_key(OLD_SLOT_KEY)
    assert _key(svc, "slot-2-lanes").enabled is True
    assert svc.secret_store.slot_key_held("slot-2") is None
    # one coordinator over https, a second still over http: still refused, naming the second
    _route_beat(TestClient(app, base_url="https://testserver"))
    _route_beat(lan, sid="coordinator:c")
    msg = _assign(client).json()["error"]["message"]
    assert "coordinator:c reaches" in msg and "coordinator:b" not in msg, msg
    # the second from the router's own PC (loopback): the move goes ahead
    _route_beat(TestClient(Peer(app, "127.0.0.1")), sid="coordinator:c")
    assert _assign(client).status_code == 200


def test_a_coordinator_that_never_said_how_it_calls_holds_the_move(app, client, users_on):
    svc = _windows(app, client)          # its coordinators beat in-process: nothing recorded
    _http_only(svc, https=False)
    r = _assign(client)
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin", r.text
    msg = r.json()["error"]["message"]
    assert "coordinator:b has not said yet how it reaches the router" in msg, msg
    assert "turn the HTTPS listener on first" in msg and "allow http on Access → Secrets" in msg
    # http allowed for secrets again (the default): the move goes ahead
    svc.config_store.save(lambda raw: raw["secrets"].update({"allow_http": True}))
    assert _assign(client).status_code == 200


def test_the_transport_gate_is_for_windows_moves_only(app, client, users_on):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    svc.secret_store.initialize(PASS)
    _http_only(svc, https=False)
    # a Linux slot's move to another user: no slot key is handed out at a stage, so a
    # coordinator that never said how it calls does not hold it
    _beat(svc, "crashmageddon", features=SIGNIN)
    r = _assign(client)
    assert r.status_code == 200 and r.json()["state"] == "releasing", r.text
