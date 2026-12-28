"""v0.181.371 (plan 8.2 step 7): which Roblox account a Studio slot uses, recorded by an admin
(Access -> Machines -> Record...) for a slot that never changed users; never guessed."""

from tests.test_slot_pool_v307 import _beat, _slot, _slots, _inline  # noqa: F401
from tests.test_slot_signin_v324 import SIGNIN, _move, _to_son, _users, users_on  # noqa: F401

URL = "/admin/api/machines/slot-2/roblox-account"


def _son_slot(app, client):
    """The son's project with a slot added to it while it was his: it never changed users
    (making him the owner of a project that has Victor's slot is refused, v0.181.324)."""
    from tests.test_slot_pool_v307 import _deploy
    _users(client)
    _deploy(app, "animaluprising")               # the router knows the project before its owner
    _to_son(client, "animaluprising")
    return _slot(app, client)


def _pool_beat(svc, project, pool):
    """A coordinator's beat with its slot pool report."""
    svc.control.heartbeat({"source": {"id": "coordinator:ws", "kind": "coordinator",
                                      "version": "0.181.371"},
                           "contract": "foundry.cc.v1", "coordinator_version": "0.181.371",
                           "features": list(SIGNIN), "projects": [project], "slot_pool": pool},
                          {"client_id": "coord", "projects": []})


def _view(client):
    return next(x for x in client.get("/admin/api/slot-pool").json()["slots"]
                if x["name"] == "slot-2")


def test_a_slot_with_no_record_says_so_and_nothing_is_guessed(app, client, users_on):
    svc = _son_slot(app, client)
    a = _view(client)["account"]
    assert a == {"recorded": 0, "owner": "son", "owner_rid": 4242}
    assert "roblox_user" not in _slots(svc, "animaluprising")["slot-2"]


def test_an_admin_records_it_with_the_confirm_text(app, client, users_on):
    svc = _son_slot(app, client)
    r = client.post(URL, json={"roblox_user": 4242})
    assert r.status_code == 409 and "slot-2 4242" in r.json()["error"]["message"]
    r = client.post(URL, json={"roblox_user": "4242", "confirm": "slot-2 4242"})
    assert r.status_code == 200, r.text
    assert r.json()["account"]["recorded"] == 4242
    s = _slots(svc, "animaluprising")["slot-2"]
    assert s["roblox_user"] == 4242 and s["signin_owner"] == "son"
    assert "signin_id" not in s                                  # no sign-out: only checked
    assert svc.machines.get("slot-2")["roblox_owner"] == "son"
    # and taken back
    r = client.post(URL, json={"roblox_user": 0, "confirm": "slot-2 no account"})
    assert r.status_code == 200 and "roblox_user" not in _slots(svc, "animaluprising")["slot-2"]


def test_another_id_than_the_owners_is_refused(app, client, users_on):
    svc = _son_slot(app, client)
    r = client.post(URL, json={"roblox_user": 9, "confirm": "slot-2 9"})
    assert r.status_code == 409 and "4242" in r.json()["error"]["message"]
    for bad in (None, True, "x", -1, 1.5, "9" * 16):
        assert client.post(URL, json={"roblox_user": bad, "confirm": "x"}).status_code == 400, bad
    assert "roblox_user" not in _slots(svc, "animaluprising")["slot-2"]


def test_without_users_the_admin_enters_the_id(app, client):
    svc = _slot(app, client)
    assert _view(client)["account"]["owner_rid"] == 0
    r = client.post(URL, json={"roblox_user": 77, "confirm": "slot-2 77"})
    assert r.status_code == 200, r.text
    assert _slots(svc, "animaluprising")["slot-2"]["roblox_user"] == 77


def test_a_pending_sign_in_is_not_recorded_over(app, client, users_on):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    _move(svc, client)
    r = client.post(URL, json={"roblox_user": 4242, "confirm": "slot-2 4242"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin"


def test_the_record_goes_with_a_move_inside_one_user(app, client):
    svc = _slot(app, client)
    client.post(URL, json={"roblox_user": 77, "confirm": "slot-2 77"})
    _move(svc, client)
    s = _slots(svc, "crashmageddon")["slot-2"]
    assert s["roblox_user"] == 77 and "signin_id" not in s


def test_a_slot_with_no_record_moves_as_before(app, client):
    svc = _slot(app, client)
    _move(svc, client)
    assert "roblox_user" not in _slots(svc, "crashmageddon")["slot-2"]


def test_check_again_takes_the_owners_id_as_it_is_now(app, client, users_on):
    svc = _son_slot(app, client)
    client.post(URL, json={"roblox_user": 4242, "confirm": "slot-2 4242"})
    client.post("/admin/api/users", json={"name": "son", "role": "user", "roblox_user_id": 5555})
    _beat(svc, "animaluprising", features=SIGNIN)
    r = client.post("/admin/api/machines/slot-2/reseed", json={})
    assert r.status_code == 200, r.text
    assert _slots(svc, "animaluprising")["slot-2"]["roblox_user"] == 5555


def test_the_page_has_the_button():
    from pathlib import Path
    html = Path("foundry_router/ui/static/index.html").read_text(encoding="utf-8")
    assert "data-mc-account=" in html and "/roblox-account`" in html
    assert "not recorded, so not checked" in html


def test_a_wrong_account_is_in_the_inbox_with_the_desktop(app, client):
    from foundry_router import slot_pool as SP
    svc = _slot(app, client)
    client.post(URL, json={"roblox_user": 77, "confirm": "slot-2 77"})
    assert SP.signins(svc, []) == []
    pool = {"animaluprising": {"slot-2": {"state": "needs_signin", "detail": "signed in as 5",
                                          "ts": 1.0, "account": True, "owner": "son"}}}
    _pool_beat(svc, "animaluprising", pool)
    got = SP.signins(svc, ["animaluprising"])[0]
    assert got["wrong_account"] and got["owner"] == "son" and got["signed_out"]
    assert got["detail"] == "signed in as 5"
    assert "signed in as 5" not in SP.signins(svc, ["animaluprising"], False)[0]["detail"]
    pool["animaluprising"]["slot-2"]["state"] = "ready"
    _pool_beat(svc, "animaluprising", pool)
    assert SP.signins(svc, []) == []


def test_a_users_session_sees_no_slot_order(app, client):
    svc = _slot(app, client)
    aid = svc.control.slot_action("victor", "slot_ask", "animaluprising",
                                  {"slot": {"id": "slot-9", "host": "studio@h"}}, "ask slot-9")
    v = aid["action_id"]
    r = svc.db.query_one("SELECT created_ts, expires_ts FROM cc_actions WHERE action_id=?", (v,))
    assert r["expires_ts"] - r["created_ts"] <= 300
    assert v in [a["action_id"] for a in svc.control.actions([])]
    assert svc.control.actions(["animaluprising"]) == []
    assert any(x["id"] == v for x in svc.control.feed(0, [])[0])
    assert not any(x["id"] == v for x in svc.control.feed(0, ["animaluprising"], own_only=True)[0])
