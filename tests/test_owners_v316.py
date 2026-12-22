"""v0.181.316: owners of projects, keys, machines, slots and secret groups (Roblox game
factory plan 10.1, phase 4 item 4.2). Nothing given to anyone belongs to the first admin."""

from pathlib import Path

import pytest

from foundry_router import owners as O

ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse battery"


@pytest.fixture()
def svc(client, monkeypatch):
    s = client.app.state.services
    from foundry_router import machines
    monkeypatch.setattr(machines, "_project_ids", lambda svc: ["animaluprising", "sonsgame"])
    return s


def _user(client, name, role="admin"):
    r = client.post("/admin/api/users", json={"name": name, "role": role, "password": PW})
    assert r.status_code == 200, r.text


def test_everything_is_the_first_admins_until_given(client, svc):
    v = client.get("/admin/api/owners").json()
    assert v["first_admin"] == "" and all(p["owner"] == "" for p in v["projects"])
    _user(client, "victor")
    _user(client, "son", "user")
    v = client.get("/admin/api/owners").json()
    assert v["first_admin"] == "victor"
    assert {p["id"]: p["owner"] for p in v["projects"]} == {"animaluprising": "victor",
                                                            "sonsgame": "victor"}
    assert {g["group"]: g["owner"] for g in v["secret_groups"]}["shared"] == ""   # admins only
    assert O.projects_of(svc, "son") == []


def test_a_project_given_to_a_user_and_back(client, svc):
    _user(client, "victor")
    _user(client, "son", "user")
    r = client.post("/admin/api/owners", json={"kind": "project", "name": "sonsgame", "owner": "son"})
    assert r.status_code == 200 and r.json() == {"kind": "project", "name": "sonsgame",
                                                 "owner": "son", "explicit": True}
    assert O.projects_of(svc, "son") == ["sonsgame"]
    assert O.group_owner(svc, "sonsgame") == "son"           # its secret group follows it
    assert O.projects_of(svc, "victor") == ["animaluprising"]
    r = client.post("/admin/api/owners", json={"kind": "project", "name": "sonsgame", "owner": ""})
    assert r.json()["owner"] == "victor" and r.json()["explicit"] is False
    for body, code in (({"kind": "project", "name": "nope", "owner": "son"}, 404),
                       ({"kind": "project", "name": "sonsgame", "owner": "ghost"}, 400),
                       ({"kind": "planet", "name": "x", "owner": "son"}, 400),
                       ({"kind": "project", "name": "sonsgame", "owner": "son", "x": 1}, 400)):
        assert client.post("/admin/api/owners", json=body).status_code == code, body


def test_keys_and_machines_have_owners(client, svc):
    _user(client, "victor")
    _user(client, "son", "user")
    assert client.post("/admin/api/setup/clients", json={"name": "sons-kilo",
                                                         "scopes": ["inference"]}).status_code == 200
    r = client.post("/admin/api/owners", json={"kind": "client", "name": "sons-kilo", "owner": "son"})
    assert r.status_code == 200
    c = [c for c in svc.config_store.config.clients if c.name == "sons-kilo"][0]
    assert c.owner == "son" and O.client_owner(svc, c) == "son"
    # the Clients & Keys edit takes it too, and refuses a user that does not exist
    r = client.patch("/admin/api/setup/clients/sons-kilo", json={"owner": "ghost"})
    assert r.status_code == 400
    assert client.patch("/admin/api/setup/clients/sons-kilo", json={"owner": ""}).status_code == 200
    assert [c for c in svc.config_store.config.clients if c.name == "sons-kilo"][0].owner == ""
    # a machine follows its project, unless it is given its own owner
    svc.machines.db.execute("INSERT INTO machines (name, kind, project, created_ts) VALUES "
                            "('slot-9', 'slot', 'sonsgame', 0)")
    client.post("/admin/api/owners", json={"kind": "project", "name": "sonsgame", "owner": "son"})
    m = svc.machines.get("slot-9")
    assert O.machine_owner(svc, m) == "son"
    assert client.post("/admin/api/owners", json={"kind": "machine", "name": "slot-9",
                                                  "owner": "victor"}).status_code == 200
    assert O.machine_owner(svc, svc.machines.get("slot-9")) == "victor"


def test_a_user_who_owns_something_cannot_be_deleted(client, svc):
    _user(client, "victor")
    _user(client, "son", "user")
    client.post("/admin/api/owners", json={"kind": "project", "name": "sonsgame", "owner": "son"})
    r = client.post("/admin/api/users/son/delete")
    assert r.status_code == 409 and r.json()["error"]["code"] == "still_owns"
    assert "project sonsgame" in r.json()["error"]["message"]
    client.post("/admin/api/owners", json={"kind": "project", "name": "sonsgame", "owner": ""})
    assert client.post("/admin/api/users/son/delete").status_code == 200


def test_the_users_page_shows_and_sets_owners():
    html = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "function _ownersCard(ow, users)" in html and 'api("owners")' in html
    assert 'api("owners", {method: "POST", body: {kind: sel.dataset.ownKind' in html
    assert 'owner: $("#ed-owner", body).value.trim()' in html          # Clients & Keys


def test_a_new_user_never_inherits_an_old_owner_entry(client, svc):
    """An owner name left over from a deleted user (a restored config version, say) counts
    as unset, and is cleared when a user of that name is made again."""
    _user(client, "victor")
    assert client.post("/admin/api/setup/clients", json={"name": "k1",
                                                         "scopes": ["inference"]}).status_code == 200

    def plant(raw):
        for c in raw["clients"]:
            if c["name"] == "k1":
                c["owner"] = "son"
    svc.config_store.save(plant)                          # as a restored config version would
    O._ensure(svc.db)
    svc.db.execute("INSERT INTO project_owners (project, owner, set_ts, set_by) VALUES "
                   "('sonsgame', 'son', 0, 'x')")
    v = client.get("/admin/api/owners").json()
    assert {c["name"]: (c["owner"], c["explicit"]) for c in v["clients"]}["k1"] == ("victor", False)
    assert {p["id"]: p["owner"] for p in v["projects"]}["sonsgame"] == "victor"
    _user(client, "son", "user")
    assert O.owned_by(svc, "son") == []
    assert O.projects_of(svc, "son") == []
    assert "owner" not in [c for c in svc.config_store.raw["clients"] if c["name"] == "k1"][0]
    # a user saved again (not new) keeps what was given to them
    client.post("/admin/api/owners", json={"kind": "project", "name": "sonsgame", "owner": "son"})
    assert client.post("/admin/api/users", json={"name": "son", "enabled": True}).status_code == 200
    assert O.projects_of(svc, "son") == ["sonsgame"]


def test_an_emptied_key_owner_leaves_no_field(client, svc):
    _user(client, "victor")
    client.post("/admin/api/setup/clients", json={"name": "k2", "scopes": ["inference"]})
    assert client.patch("/admin/api/setup/clients/k2", json={"owner": ""}).status_code == 200
    assert "owner" not in [c for c in svc.config_store.raw["clients"] if c["name"] == "k2"][0]


def test_a_stale_key_owner_never_blocks_editing_the_key(client, svc):
    """The Clients & Keys list shows an owner that names no user as unset, so the edit
    form (which always sends the owner) can still disable the key."""
    _user(client, "victor")
    client.post("/admin/api/setup/clients", json={"name": "k3", "scopes": ["inference"]})

    def plant(raw):
        for c in raw["clients"]:
            if c["name"] == "k3":
                c["owner"] = "gone"
    svc.config_store.save(plant)
    row = [c for c in client.get("/admin/api/setup/clients").json()["clients"] if c["name"] == "k3"][0]
    assert row["owner"] == ""
    r = client.patch("/admin/api/setup/clients/k3", json={"owner": row["owner"], "enabled": False})
    assert r.status_code == 200, r.text
    assert "owner" not in [c for c in svc.config_store.raw["clients"] if c["name"] == "k3"][0]
    # a real owner still goes through the users' lock and is kept
    _user(client, "son", "user")
    assert client.patch("/admin/api/setup/clients/k3", json={"owner": "son"}).status_code == 200
    assert [c for c in svc.config_store.raw["clients"] if c["name"] == "k3"][0]["owner"] == "son"


@pytest.mark.parametrize("what", ["owner", "user"])
def test_a_read_from_before_a_change_is_never_kept(monkeypatch, what):
    """A read that began before an owner or a user changed came back after the change and was
    kept for five seconds: a user who had just made a game was told it was not theirs."""
    from types import SimpleNamespace
    from foundry_router import users as U
    owner, enabled = {"game": "victor"}, [1]
    monkeypatch.setattr(U, "store_svc", lambda svc: None)
    monkeypatch.setattr(O, "first_admin", lambda svc: "victor")
    late = [True]

    def then_changed(old):
        if late.pop() if late else False:            # the change lands while this read is under way
            owner["game"], enabled[0] = "son", 0
            O.clear_cache()
        return old
    monkeypatch.setattr(O, "_explicit_projects", lambda svc: then_changed(dict(owner)))
    svc = SimpleNamespace(db=SimpleNamespace(query_one=lambda *a: then_changed(
        {"name": "son", "role": "user", "enabled": enabled[0]})))
    O.clear_cache()
    if what == "owner":
        O.owner_of(svc, "game")
        assert O.owner_of(svc, "game") == "son"
    else:
        O._user_row(svc, "son")
        assert O._user_row(svc, "son")["enabled"] == 0
    O.clear_cache()
