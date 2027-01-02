"""What the watching Owner may do after a yes (owner_acts.py), the router's side: the question after a look, yes, no,
Undo and "Stop acting" through the page's own routes, and what the coordinator is handed when it asks for work.
What may be touched is the coordinator's to say: tests/coordinator/test_owner_acts_v430k.py."""
import json
import shutil
import subprocess
from pathlib import Path
from typing import get_args

import pytest
from fastapi.testclient import TestClient

from foundry_coordinator import owner_acts as GATE
from foundry_router import client_auth, key_makers, new_game, usage_stop, owner_acts as OA, owner_compare as OC, owner_watch as OW
from foundry_router.client_auth import INTERNAL_ACTOR_HEADER, INTERNAL_ADMIN_HEADER, INTERNAL_ADMIN_TOKEN
from foundry_router.client_keys import hash_key
from foundry_router.config import AppConfig, ClientConfig, OwnerWatchProject
from tests.test_control_center import COORD, COORD_KEY
from tests.test_owner_compare_v429k import Both
from tests.test_owner_door_v382 import ASK, BOSS2, KILO, LIMITED, OPERATOR, door  # noqa: F401 (fixture)
from tests.test_owner_watch_v418 import LOCAL, URL

STATIC = Path(__file__).resolve().parents[1] / "foundry_router/ui/static"
ALL = {a: "ask" for a in OA.ACTS}


class Acts(Both):
    """A watched project with three sprints that wait and one that stopped; its coordinator has the gate."""
    features = [OA.FEATURE]

    def beat(self, **more):
        super().beat(features=self.features, **more)

    def begin(self, acts=None, **more):
        self.protect()
        super().begin(compare=False, acts=ALL if acts is None else acts, **more)
        self.now += 7200                                 # nobody did anything in the last hour
        self.blocked()
        return self

    def protect(self, on=True):
        self.svc.config_store.save(lambda raw: raw.setdefault("client_auth", {}).update(protect_admin=on))

    def send(self, path, body=None, key=BOSS2, project="proj"):
        s, h = self.door.login(key)
        return s.post(URL + "/act" + path, headers=h, json={"project": project, **(body or {})})

    def ok(self, path, body=None, key=BOSS2):
        r = self.send(path, body, key)
        assert r.status_code == 200, r.text
        return r.json()["acts"]

    def no(self, path, body=None, key=BOSS2):
        r = self.send(path, body, key)
        assert r.status_code >= 400, r.text
        return r.json()["error"]

    def claim(self, source="coordinator:ws"):
        r = self.c.post("/v1/foundry/control/claim", headers=COORD, json={"source_id": source, "projects": ["proj"]})
        assert r.status_code == 200, r.text
        return [a for a in r.json()["actions"] if a["kind"] == "owner_act"]

    def told(self, a, status="applied", detail="it is done"):
        self.svc.control.report(a["action_id"], "coordinator:ws", status, detail)

    def asks(self):
        return self.page()["acts"]["asks"]

    def row(self, i=None):
        q = "SELECT * FROM owner_acts " + ("WHERE id=? " if i else "") + "ORDER BY id DESC LIMIT 1"
        return self.db.query_one(q, (i,) if i else ())

    def ask(self, *would):
        """A look that says this, and the newest question."""
        self.say(*(would or [("unblock", "T-1", "")]))
        return self.asks()[0]

    def done(self, *would):
        """A question, the yes, and the coordinator that did it."""
        i = self.ask(*would)["id"]
        self.ok("", {"id": i, "yes": True})
        [a] = self.claim()
        self.told(a)
        return i


@pytest.fixture()
def b(door):  # noqa: F811
    OW.RUNNING.clear()
    yield Acts(door)
    OW.RUNNING.clear()


# ------------------------------------------------------------------ as delivered

def test_it_ships_off_and_then_nothing_is_asked_written_or_sent(b):
    assert OwnerWatchProject().acts == {} and AppConfig().owner_watch.projects == {}
    b.begin(acts={})
    b.say(("unblock", "T-1", ""), ("reorder", "S-3", "before S-1"), ("note", "S-1", "x"))
    assert "acts" not in b.page() and b.claim() == []
    assert b.db.query("SELECT name FROM sqlite_master WHERE name LIKE 'owner_acts%'") == []
    assert "shown to the owner as a question" not in json.dumps(b.asked)


def test_what_the_model_is_asked_changes_only_when_something_is_switched_on(b):
    b.begin(acts={})
    first = []
    for acts in ({}, {a: "off" for a in OA.ACTS}, {"unblock": "ask"}):
        OW.save(b.svc, "proj", {"acts": acts}, "boss2")
        b.move("T-1", "BLOCKED", "READY")
        b.blocked()
        b.asked.clear()
        b.say()
        first.append(json.dumps(b.asked[0]["messages"][0]))
    assert first[0] == first[1]
    text = json.dumps(b.asked)
    assert "shown to the owner as a question" in text and "reorder (only" not in text and "unblock (only" in text


def test_the_names_of_the_switches_are_the_gates_closed_list():
    names, ways = get_args(OwnerWatchProject.model_fields["acts"].annotation)
    assert set(get_args(names)) == set(OA.ACTS) == set(GATE.ACTS) and get_args(ways) == ("off", "ask", "alone")
    assert OA.ACTOR == GATE.ACTOR and OA.FEATURE == GATE.FEATURE and OA.MORE == GATE.MORE and GATE.KIND == "owner_act"
    assert set(GATE.ALONE) == set(OA.ACTS) - {"unblock"} and set(OA.NEWER) == set(OA.ACTS) - {"resume", "unblock", "reorder", "note"}
    assert set(OA.ACTS) <= {OA.SAID.get(x, x) for x in OW.DO}


@pytest.mark.parametrize("acts", [
    {"publish": "ask"}, {"merge": "ask"}, {"approve": "ask"}, {"delete": "ask"}, {"usage_stop": "ask"}, {"settings": "ask"},
    {"cancel": "ask"}, {"unblock": "alone"}, {"unblock": True}, ["unblock"]])
def test_no_other_switch_can_be_saved(b, acts):
    s, h = b.door.login()
    r = s.put(URL + "/settings", headers=h, json={"project": "proj", "acts": acts})
    assert r.status_code == 400, r.text
    assert OW.setting(b.svc, "proj").acts == {}


def test_no_page_and_no_key_can_send_an_act(b):
    b.begin()
    s, h = b.door.login()
    r = s.post("/control/api/actions", headers=h, json={"kind": "owner_act", "project_id": "proj", "task_id": "T-1",
                                                        "idempotency_key": "k" * 12, "payload": {"act": "unblock", "yes": "x"}})
    assert r.status_code >= 400 and b.claim() == []


# ------------------------------------------------------------------ a yes is a person's

def with_key(b, name, *scopes, **more):
    """One more key, and its value, as if it had been there always."""
    key = f"fnd_acts430_{name}_key_abcdef"
    c = ClientConfig(name=name, key_hash=hash_key(key), scopes=list(scopes), **more)
    b.svc.config_store.save(lambda raw: raw["clients"].append(c.model_dump(exclude_none=True)))
    key_makers._put(b.svc, name, key_makers.key_looks(c), True, "before", True, "before")
    return key


def refused_everywhere(b, send):
    """Each thing that only a person says, by `send(path, body)`: refused, and nothing has changed."""
    i = b.ask()["id"]
    done = b.db.query("SELECT * FROM owner_acts")
    for path, body in (("", {"id": i, "yes": True}), ("", {"id": i, "yes": False}), ("/undo", {"id": i}), ("/stop", {"stop": False})):
        r = send(path, {"project": "proj", **body})
        assert r.status_code in (401, 403, 404), (path, r.status_code, r.text)
    assert b.db.query("SELECT * FROM owner_acts") == done and b.claim() == []


@pytest.mark.parametrize("key", [ASK, KILO, COORD_KEY], ids=["the Owner's own", "an agent's", "the coordinator's"])
def test_a_key_of_a_program_cannot_sign_in_and_is_no_sign_in(b, key):
    b.begin()
    assert b.c.post("/control/api/login", json={"key": key}).status_code == 401
    refused_everywhere(b, lambda path, body: b.c.post(URL + "/act" + path, headers={"Authorization": f"Bearer {key}"}, json=body))


@pytest.mark.parametrize("name, scopes", [
    ("helper-box", ["admin", "inference"]), ("tools", ["operator", "media"]), ("runner", ["admin", "orchestration"]),
    ("claude-code", ["admin"]), ("kilo-admin", ["admin", "operator"]), ("openwebui", ["operator"]), ("foundry-owner", ["admin"]),
    ("session-7", ["admin"])])
def test_a_key_that_may_be_a_programs_signs_in_but_says_no_yes(b, name, scopes):
    b.begin()
    key = with_key(b, name, *scopes)
    refused_everywhere(b, lambda path, body: b.send(path, body, key))
    assert b.send("/stop", {"stop": True}, key).status_code == 200 and OA.stopped(b.db, "proj")      # to stop is always right
    if "admin" in scopes:
        s, h = b.door.login(key)
        OW.save(b.svc, "proj", {"acts": {**ALL, "note": "off"}}, "boss2")
        r = s.put(URL + "/settings", headers=h, json={"project": "proj", "acts": ALL})
        assert r.status_code == 403 and "only a person" in r.json()["error"]
        for acts in ({**ALL, "note": "off"}, {**OFF, "unblock": "ask"}, OFF):            # what switches nothing on is saved, and off is always right
            r = s.put(URL + "/settings", headers=h, json={"project": "proj", "acts": acts, "keep_days": 40})
            assert r.status_code == 200 and OW.setting(b.svc, "proj").acts == acts, r.text


OFF = {a: "off" for a in OA.ACTS}


def test_the_form_with_every_switch_off_is_saved_by_any_admin(b):
    """What the real form sends on a project as delivered: each switch by its name, as off."""
    b.protect()
    b.on(LOCAL)
    s, h = b.door.login(with_key(b, "house", "admin", "inference"))
    for body in ({"acts": OFF, "keep_days": 40}, {"acts": OFF, "enabled": False}, {"acts": OFF, "enabled": True}):
        r = s.put(URL + "/settings", headers=h, json={"project": "proj", **body})
        assert r.status_code == 200, r.text
    assert OW.setting(b.svc, "proj").keep_days == 40
    r = s.put(URL + "/settings", headers=h, json={"project": "proj", "acts": {**OFF, "note": "ask"}})
    assert r.status_code == 403 and "scope inference" in r.json()["error"]
    OW.save(b.svc, "proj", {"acts": ALL, "enabled": False}, "boss2")       # to watch again would switch them on
    assert s.put(URL + "/settings", headers=h, json={"project": "proj", "enabled": True}).status_code == 403


@pytest.mark.parametrize("name", ["operator", "admin", "admin-2"])
def test_the_names_the_page_proposes_are_a_persons(b, name):
    b.begin()
    b.ok("", {"id": b.ask()["id"], "yes": True}, with_key(b, name, "operator"))
    assert b.claim()[0]["payload"]["yes"] == {"name": name, "way": "key"}


def test_on_a_page_that_is_not_protected_nobody_says_yes(b):
    b.begin()
    i = b.ask()["id"]
    b.protect(False)
    refused_everywhere(b, b.send)
    assert "protect the page first" in b.no("", {"id": i, "yes": True}) and "protect the page first" in b.page()["cannot"]
    assert b.send("/stop", {"stop": True}).status_code == 200
    s, h = b.door.login()
    assert s.put(URL + "/settings", headers=h, json={"project": "proj", "acts": OFF}).status_code == 200
    assert s.put(URL + "/settings", headers=h, json={"project": "proj", "acts": ALL}).status_code == 403
    b.protect()
    assert "cannot" not in b.page()


def made(b, name, by, *scopes):
    """A key made on the page's own route with the key `by`, and its value."""
    r = b.c.post("/admin/api/setup/clients", headers={"Authorization": f"Bearer {by}"} if by else {}, json={
        "name": name, "scopes": list(scopes) or ["admin"]})
    assert r.status_code == 200, r.text
    return r.json()["key"]


def test_a_key_counts_by_who_made_it(b):
    b.begin()
    jane = made(b, "jane", BOSS2)                                    # by a person's key
    mary = made(b, "mary", jane)                                     # and by one that a person's key made
    tool = with_key(b, "house", "admin", "inference")
    bob = made(b, "bob", tool)
    b.protect(False)
    joe = made(b, "joe", None)                                       # a call without a key
    b.protect()
    for key in (bob, joe, made(b, "ann", bob)):
        assert b.c.get("/admin/api/setup/clients", headers={"Authorization": f"Bearer {key}"}).status_code == 200     # it may what it may
        assert "no person is known who made the key" in b.page(key)["cannot"]
        refused_everywhere(b, lambda path, body: b.send(path, body, key))
    assert "cannot" not in b.page(jane)
    b.ok("", {"id": b.asks()[0]["id"], "yes": True}, mary)
    assert b.claim()[0]["payload"]["yes"] == {"name": "mary", "way": "key"}


def test_a_key_counts_by_who_changed_it_last(b):
    b.begin()
    tool = with_key(b, "house", "admin", "inference")

    def change(name, by, **body):
        r = b.c.patch(f"/admin/api/setup/clients/{name}", headers={"Authorization": f"Bearer {by}"}, json=body)
        assert r.status_code == 200, r.text
    change("house", tool, scopes=["admin"])
    assert "no person is known" in b.page(tool)["cannot"]
    change("house", BOSS2, scopes=["admin", "operator"])
    assert "cannot" not in b.page(tool)
    change("boss2", with_key(b, "other-box", "admin", "inference"), note="only a word about it")
    assert "cannot" not in b.page()
    b.svc.config_store.config.clients[1].scopes = ["operator", "admin"]       # changed past every note
    assert "no person is known" in b.page()["cannot"]


def test_in_the_ten_minutes_of_the_routers_own_command_a_person_makes_a_key(b):
    b.begin()
    tool = with_key(b, "house", "admin", "inference")
    b.svc.usage_guard.open_keys("the command")
    assert "cannot" not in b.page(made(b, "jane", tool))


@pytest.mark.parametrize("how", ["a tool", "the router itself", "the full admin chat", "the page"])
def test_a_tools_call_is_no_person_in_those_ten_minutes_either(b, how):
    b.begin()
    b.svc.usage_guard.open_keys("the command")
    more = {"the router itself": {"internal": True}, "the full admin chat": {"full_admin_chat": True}}.get(how, {})
    as_who = client_auth._client.set({"client_id": "boss2", "scopes": ["admin"], **more})
    tool = usage_stop.BY_TOOL.set(how == "a tool")
    try:
        # (an operator's key: an admin's is not made by any of the three at all)
        b.svc.config_store.save(lambda raw: raw["clients"].append(
            {"name": "jane", "key_hash": hash_key("fnd_acts430_jane"), "scopes": ["operator"]}))
    finally:
        usage_stop.BY_TOOL.reset(tool)
        client_auth._client.reset(as_who)
    key = next(c for c in b.svc.config_store.config.clients if c.name == "jane")
    assert key_makers.by_person(b.svc, key) is (how == "the page")


def test_a_name_and_password_say_yes(b):
    b.begin()
    i = b.ask()["id"]
    for path, body in (("/admin/api/users", {"name": "ada", "role": "admin", "password": "a long pass word 1"}),
                       ("/admin/api/config/users_auth", {"enabled": True, "allow_http_login": True})):
        r = b.c.post(path, headers={"Authorization": f"Bearer {BOSS2}"}, json=body)
        assert r.status_code == 200, r.text
    c = TestClient(b.door.peer, base_url="https://testserver")
    assert c.post("/auth/login", json={"username": "ada", "password": "a long pass word 1"}).status_code == 200
    h = {"x-foundry-csrf": c.get("/control/api/session").json()["csrf"]}
    assert "cannot" not in c.get(URL + "?project=proj").json()
    r = c.post(URL + "/act", headers=h, json={"project": "proj", "id": i, "yes": True})
    assert r.status_code == 200, r.text
    assert b.claim()[0]["payload"]["yes"] == {"name": "user:ada", "way": "page"}


def test_an_account_counts_by_who_made_or_changed_it_last(b):
    b.begin()
    tool = with_key(b, "house", "admin", "inference")

    def put(by, **body):
        r = b.c.post(by[0], headers=by[1], json=body)
        assert r.status_code == 200, r.text
    boss, house = (("/admin/api/users", {"Authorization": f"Bearer {k}"}) for k in (BOSS2, tool))
    put(boss, name="ada", role="admin", password="a long pass word 1")
    put(house, name="bob", role="admin", password="a long pass word 2")
    put(("/admin/api/config/users_auth", boss[1]), enabled=True, allow_http_login=True)
    ada, bob = (TestClient(b.door.peer, base_url="https://testserver") for _ in range(2))
    for c, name, n in ((ada, "ada", 1), (bob, "bob", 2)):
        assert c.post("/auth/login", json={"username": name, "password": f"a long pass word {n}"}).status_code == 200

    def cannot(c):
        r = c.get(URL + "?project=proj")
        assert r.status_code == 200, r.text                            # it sees and does what it could before
        return r.json().get("cannot", "")
    assert cannot(ada) == "" and "no person is known who made the account bob" in cannot(bob)
    svc = b.svc

    def saves(who, **body):
        as_who = client_auth._client.set({"client_id": "user:" + who, "user": who, "role": "admin", "via_cookie": True})
        try:
            svc.users.save(body, True)
        finally:
            client_auth._client.reset(as_who)
        return key_makers.user_by_person(svc, body["name"])
    assert not saves("bob", name="cleo", role="user", password="a long pass word 3")       # made by an account that does not count
    assert not saves("bob", name="bob", password="a long pass word 4")                     # nor does it make itself one
    assert not saves("ada", name="cleo", role="admin")                                     # (its password is still bob's)
    assert saves("ada", name="cleo", password="a long pass word 7") and saves("ada", name="ada", password="a long pass word 5")
    assert saves("bob", name="ada", training_include=True)                                 # (no new password, no other role)
    assert saves("ada", name="bob", password="a long pass word 6")
    svc.users.delete("cleo", True)
    assert svc.db.query("SELECT * FROM key_makers WHERE name='user:cleo'") == []
    svc.db.execute("UPDATE users SET pw_hash='x' WHERE name='ada'")      # changed past every note
    assert not key_makers.user_by_person(svc, "ada")


def put(b, name, by=BOSS2, **body):
    r = b.c.patch(f"/admin/api/setup/clients/{name}", headers={"Authorization": f"Bearer {by}"}, json=body)
    assert r.status_code == 200, r.text


def noted(b, name):
    return key_makers.by_person(b.svc, next(c for c in b.svc.config_store.config.clients if c.name == name))


def test_a_persons_other_change_leaves_who_made_the_secret(b):
    b.begin()
    tool = with_key(b, "house", "admin", "inference")
    wall = made(b, "wallpad", tool, "admin", "inference")
    put(b, "wallpad", scopes=["admin"])                               # a person takes a scope away
    assert "no person is known" in b.page(wall)["cannot"]
    assert b.send("", {"id": b.ask()["id"], "yes": True}, wall).status_code == 403 and b.claim() == []
    jane = made(b, "jane", BOSS2)
    put(b, "jane", tool, scopes=["admin", "operator"])                # and a program's change is not healed by half
    assert not noted(b, "jane")
    put(b, "jane", scopes=["admin"])
    assert noted(b, "jane") and "cannot" not in b.page(jane)


def test_an_account_whose_password_a_program_set_stays_nobodys(b):
    b.begin()
    with_key(b, "house", "admin", "inference")
    svc = b.svc

    def saves(who, **body):
        as_who = client_auth._client.set({"client_id": who})
        try:
            svc.users.save(body, False)
        finally:
            client_auth._client.reset(as_who)
        return key_makers.user_by_person(svc, body["name"])
    assert not saves("house", name="bob", role="user", password="a long pass word 2")
    assert not saves("boss2", name="bob", role="admin")
    assert saves("boss2", name="bob", password="a long pass word 3")    # a new password makes it anew
    assert not saves("house", name="bob", role="user") and saves("boss2", name="bob", role="admin")


def test_a_key_that_came_by_no_save_stays_nobodys(b):
    b.begin()
    store = b.svc.config_store
    store.raw["clients"].append({"name": "found", "key_hash": hash_key("fnd_acts430_found"), "scopes": ["admin"]})
    store._write_raw()
    store.load()                                                        # the file was changed, and the router started
    as_who = client_auth._client.set({"client_id": "boss2"})
    try:
        for level in ("debug", "info"):
            store.save(lambda raw: raw.setdefault("server", {}).update(log_level=level))
            assert not noted(b, "found") and noted(b, "boss2")
        store.save(lambda raw: raw["clients"].append({**raw["clients"][-1], "name": "twin"}))
        assert not noted(b, "twin")                                     # the same secret under another name
    finally:
        client_auth._client.reset(as_who)


def test_who_takes_the_limit_off_a_key_has_changed_it(b):
    b.begin()
    tool = with_key(b, "house", "admin", "inference")
    assert noted(b, "limited")
    put(b, "limited", tool, projects=[])
    assert not noted(b, "limited")


def test_the_refusal_names_only_the_way_that_helps(b):
    b.begin()
    tool = with_key(b, "house", "admin", "inference")
    bob = made(b, "bob", tool)
    said = b.page(bob)["cannot"]
    assert "An admin whose own sign-in counts" in said and "--new-key" not in said
    b.db.execute("UPDATE key_makers SET secret_person=0")
    said = b.page(bob)["cannot"]
    assert "--new-key" in said and "Access" not in said
    b.svc.usage_guard.open_keys("the command")
    assert "cannot" not in b.page(made(b, "jane", bob))
    setup = (STATIC / "setup.html").read_text(encoding="utf-8")
    assert setup.index("usage_go_on --new-key</code>") < setup.index('id="ad-make"')


def test_after_a_restore_the_notes_of_the_running_router_stay(b, tmp_path):
    from foundry_router import access_kept
    b.begin()
    tool = with_key(b, "house", "admin", "inference")
    made(b, "bob", tool)
    was = json.loads(json.dumps(access_kept.read(b.db.path, b.svc.config_store.path)))
    b.db.execute("DROP TABLE key_makers")                               # an older backup knows no such notes
    key_makers.install(b.svc)
    assert noted(b, "bob")
    access_kept.note(tmp_path, was)
    access_kept.apply(b.svc, tmp_path)
    assert not noted(b, "bob") and noted(b, "boss2")


def test_a_key_that_a_tool_made_is_no_proof_of_the_owner(b):
    b.begin()
    made(b, "jane", BOSS2)
    cfg = b.svc.config_store.config
    c = next(c for c in cfg.clients if c.name == "jane")
    for by, ok in (("boss2", True), ("house", True), ("anonymous", True), (f"{key_makers.PROGRAM} (boss2)", False), ("kilo-box", False)):
        person = by == "boss2"
        key_makers._put(b.svc, "jane", key_makers.key_looks(c), person, by, person, by)
        assert key_makers.by_program(b.svc, "jane") is not ok, by
    key = made(b, "mary", BOSS2)
    headers = {usage_stop.PROOF_HEADER: key}
    assert "owner_proof" in usage_stop.owner_proof(b.svc.config_store.config, headers, b.svc)
    b.db.execute("UPDATE key_makers SET secret_person=0, secret_by='kilo-box' WHERE name='mary'")
    assert usage_stop.owner_proof(b.svc.config_store.config, headers, b.svc) == {"owner_proof_wrong": True}


def test_a_key_is_a_programs_when_one_stands_at_the_beginning_of_its_makers(b):
    b.begin()
    june = made(b, "june", made(b, "wallpad", with_key(b, "kilo-admin", "admin")))
    first = key_makers.by_program(b.svc, "wallpad")
    assert first and key_makers.by_program(b.svc, "june") and not noted(b, "june")
    made(b, "mary", BOSS2)
    key = made(b, "first", BOSS2)                                       # as a new router's first key, from the open page
    b.db.execute("UPDATE key_makers SET secret_person=0, secret_by='anonymous', rest_person=0, rest_by='anonymous' WHERE name='first'")
    made(b, "second", key)
    assert not any(key_makers.by_program(b.svc, n) for n in ("mary", "first", "second"))

    def proof(k):
        return usage_stop.owner_proof(b.svc.config_store.config, {usage_stop.PROOF_HEADER: k}, b.svc)
    assert proof(june) == {"owner_proof_wrong": True} and "owner_proof" in proof(key)


def test_an_act_of_a_newer_version_stays_in_the_table_and_out_of_the_page(b):
    b.begin()
    mine = b.ask()
    for act, status in (("fly", "asks"), ("jump", "done"), ("fly", "sent")):
        b.db.execute("INSERT INTO owner_acts (ref, project, act, target, status, by_who, ts, done_ts) VALUES (?,'proj',?,'T-1',?,'boss2',?,?)",
                     (act + status, act, status, b.now, b.now))
    rows = "SELECT act, status FROM owner_acts WHERE act IN ('fly','jump') ORDER BY id"
    before = b.db.query(rows)
    OA.tick(b.svc, b.now + 600)
    v = b.page()["acts"]
    assert [x["id"] for x in v["asks"]] == [mine["id"]] and v["done"] == [] and not {"fly", "jump"} & set(v["counts"])
    assert [x["task"] for x in OA.asks(b.svc, "proj")] == [mine["target"]]
    gone = b.db.query_one("SELECT id FROM owner_acts WHERE act='fly'")["id"]
    assert b.send("", {"id": gone, "yes": True}).status_code == 404
    assert b.db.query(rows) == before


def test_it_starts_with_the_settings_of_a_newer_version(tmp_path):
    """A name or a mode that is not known here is off when the file is read; a page that sends one is refused."""
    import yaml
    from foundry_router import access_kept
    from foundry_router.config import ConfigStore
    f = tmp_path / "config.yaml"
    f.write_text(yaml.safe_dump({"config_version": 6, "owner_watch": {"projects": {"proj": {
        "enabled": True, "orders": True, "later": {"x": 1}, "acts": {
            "note": "ask", "resume": "off", "fly": "off", "jump": "ask", "reorder": "some day"}}}}}), encoding="utf-8")
    store = ConfigStore(f)
    store.load()
    p = store.config.owner_watch.projects["proj"]
    assert p.enabled and p.acts == {"note": "ask", "resume": "off"}
    assert access_kept._config(f)[0].owner_watch.projects["proj"].acts == p.acts
    with pytest.raises(ValueError):
        store.save(lambda raw: raw["owner_watch"]["projects"]["proj"]["acts"].update(fly="ask"))
    store.save(lambda raw: raw["owner_watch"]["projects"]["proj"].update(keep_days=40))
    assert store.config.owner_watch.projects["proj"].keep_days == 40


def test_the_routers_own_calls_for_a_chat_say_no_yes(b):
    """The operator chat, Full admin and the tools of an agent reach the router by its own inner call."""
    b.begin()
    inner = {INTERNAL_ADMIN_HEADER: INTERNAL_ADMIN_TOKEN, INTERNAL_ACTOR_HEADER: "boss2"}
    refused_everywhere(b, lambda path, body: b.c.post(URL + "/act" + path, headers=inner, json=body))
    b.ok("", {"id": b.asks()[0]["id"], "yes": False})
    b.move("T-1", "BLOCKED", "READY")
    b.blocked()
    s, h = b.door.login()                                            # also with a sign-in beside it
    refused_everywhere(b, lambda path, body: s.post(URL + "/act" + path, headers={**h, **inner}, json=body))


def test_no_tool_of_a_chat_or_of_the_owners_door_names_such_an_act(b):
    names = set(b.svc.chat.tools)
    assert names and not [n for n in names if "owner_act" in n or "act_undo" in n]
    for p in (STATIC.parents[1]).glob("*.py"):
        text = p.read_text(encoding="utf-8")
        if p.name not in ("owner_acts.py", "control_center.py"):
            assert ".owner_act(" not in text and "owner_acts.decide" not in text.replace(
                "owner_acts.decide, _eng", "") and "owner_acts.undo" not in text.replace("owner_acts.undo, _eng", ""), p.name
    assert "owner_act" not in (STATIC.parents[1] / "alert_buttons.py").read_text(encoding="utf-8")


def test_an_operators_own_key_may_say_yes(b):
    b.begin()
    b.ok("", {"id": b.ask()["id"], "yes": True}, OPERATOR)
    assert b.claim()[0]["payload"]["yes"]["way"] == "key"


@pytest.mark.parametrize("yes", [{"name": "user:anna", "way": "page"}, {"name": "boss2", "way": "key"}, "anna", None])
def test_a_row_written_by_another_way_is_never_handed_out(b, yes):
    b.begin()
    b.ask()
    r = b.row()
    for ref in (r["ref"], "made-up"):
        b.svc.control.owner_act(GATE.ACTOR, "proj", "T-1", {
            "ref": ref, "act": "unblock", "target": "T-1", "yes": yes, "seen": {"state": "BLOCKED", "move": b.n}}, "x", "coordinator:ws", 120)
        b.svc.control.owner_act("anna", "proj", "T-1", {"ref": "u" + ref, "undo": ref, "by": yes}, "x", "coordinator:ws", 120)
    assert b.claim() == []
    got = b.db.query("SELECT status, status_detail FROM cc_actions WHERE kind='owner_act'")
    assert len(got) == 4 and {(x["status"], x["status_detail"]) for x in got} == {("cancelled", "nobody is known who said yes to it")}


# ------------------------------------------------------------------ the question

def test_a_look_makes_a_question_and_a_yes_sends_it_once(b):
    b.begin()
    x = b.ask()
    assert (x["says"], x["why"], x["yes"]) == ("Try T-1 again?", "y", True) and b.claim() == []
    assert [a["status"] for a in b.db.query("SELECT status FROM cc_alerts WHERE kind='watch'")] == ["new"]
    assert OW.small(b.svc, ["proj"], False)[0]["asks"][0] == {"task": "T-1", "text": "Try T-1 again?"}
    v = b.ok("", {"id": x["id"], "yes": True})
    assert v["asks"] == [] and v["done"][0]["status"] == "sent"
    assert "is over" in b.no("", {"id": x["id"], "yes": True})
    [a] = b.claim()
    p = a["payload"]
    assert (a["actor"], p["act"], p["target"], p["yes"]) == (
        GATE.ACTOR, "unblock", "T-1", {"name": "boss2", "way": "key"})
    assert p["seen"] == {"state": "BLOCKED", "move": b.n, "slot": ""} and b.claim() == []
    b.told(a, detail="T-1 is tried again")
    d = b.page()["acts"]
    assert d["done"][0]["status"] == "done" and d["done"][0]["said"] == "T-1 is tried again"
    assert d["counts"] == {"unblock": {"yes": 1, "no": 0, "undone": 0}}


def test_who_said_yes_comes_from_the_sign_in_only(b):
    b.begin()
    x = b.ask()
    for more in ({"by": "anna"}, {"who": "anna"}, {"undo": "x"}):
        assert "not known here" in b.no("", {"id": x["id"], "yes": True, **more})
    for odd in ("yes", 1, None):
        assert "true or false" in b.no("", {"id": x["id"], "yes": odd})
    for i in (str(x["id"]), x["id"] + 1, None, True):
        assert "no such question" in b.no("", {"id": i, "yes": True})
    s, _ = b.door.login()
    assert s.post(URL + "/act", json={"project": "proj", "id": x["id"], "yes": True}).status_code == 403      # no token
    assert b.send("", {"id": x["id"], "yes": True}, project="other").status_code == 404 and b.claim() == []


def test_what_it_would_do_is_only_asked_when_it_can_be_done(b):
    b.begin(acts={k: "ask" for k in OA.ACTS if k not in OA.NEWER})
    b.say(("unblock", "S-1", ""), ("resume", "T-1", ""), ("reorder", "S-3", "to the top"), ("note", "S-1", " "),
          ("unblock", "S-99", ""), ("start", "S-1", ""))
    got = {(r["act"], r["target"]): r["said"] for r in b.db.query("SELECT * FROM owner_acts")}
    assert b.asks() == [] and set(got) == {("unblock", "S-1"), ("resume", "T-1"), ("reorder", "S-3"), ("note", "S-1"), ("unblock", "S-99")}
    assert "has not stopped" in got["unblock", "S-1"] and "not paused" in got["resume", "T-1"]
    assert "does not say which sprint" in got["reorder", "S-3"] and "no sprint of this project" in got["unblock", "S-99"]


def test_only_what_is_switched_on_is_asked(b):
    b.begin(acts={"reorder": "ask", "unblock": "off"})
    b.say(("unblock", "T-1", ""), ("reorder", "S-3", "before S-1"))
    [x] = b.asks()
    assert x["says"] == "Move S-3 before S-1 in the queue?" and x["passes"] == ["S-1", "S-2"]
    b.ok("", {"id": x["id"], "yes": True})
    [a] = b.claim()
    assert (a["payload"]["before"], a["payload"]["stretch"]) == ("S-1", ["S-1", "S-2", "S-3"])


def test_after_a_no_it_is_not_asked_again_until_the_sprint_moved(b):
    b.begin()
    b.ok("", {"id": b.ask()["id"], "yes": False})
    b.say(("unblock", "T-1", ""))
    assert b.asks() == [] and b.claim() == []
    b.move("T-1", "BLOCKED", "READY")
    b.blocked()
    assert b.ask()["says"] == "Try T-1 again?"


def test_a_question_is_over_when_the_sprint_went_on_or_a_day_passed(b):
    b.begin()
    b.ask()
    b.move("T-1", "BLOCKED", "READY")
    d = b.page()["acts"]
    assert d["asks"] == [] and (d["done"][0]["status"], d["done"][0]["said"]) == ("gone", "T-1 went on without it")
    b.ask(("reorder", "S-3", "before S-1"))
    b.queue("S-1", "S-3", "S-2")
    assert b.asks() == []
    b.ask(("note", "S-1", "look there"))
    b.now += 86401
    assert b.asks() == [] and b.row()["said"] == "nobody answered in a day"


def test_at_most_five_questions_and_none_right_after_a_person(b):
    b.begin()
    b.queue(*(f"S-{i}" for i in range(1, 8)))
    b.say(*(("note", f"S-{i}", "x") for i in range(1, 8)))
    assert len(b.asks()) == OA.ASKS
    b.click("steer", "T-1")
    b.say(("unblock", "T-1", ""))
    assert b.row()["status"] == "left" and "a person did" in b.row()["said"]


# ------------------------------------------------------------------ Stop acting, and what the claim asks

def test_stop_acting_works_at_once_and_only_an_admin_starts_it_again(b):
    b.begin()
    b.say(("unblock", "T-1", ""), ("note", "S-1", "x"))
    note, un = b.asks()
    b.ok("", {"id": un["id"], "yes": True})
    assert "is an admin's" in b.no("/stop", {"stop": True, "all": True}, LIMITED)
    v = b.ok("/stop", {"stop": True}, LIMITED)               # whoever may write in the project
    assert v["asks"] == [] and v["stopped"]["by"] == "limited" and OA.stopped(b.db, "proj")
    assert b.claim() == [] and "Stop acting" in b.page()["acts"]["done"][1]["said"]
    assert "is over" in b.no("", {"id": note["id"], "yes": True})
    b.move("T-1", "BLOCKED", "READY")
    b.blocked()
    b.say(("unblock", "T-1", ""))
    assert b.asks() == [] and "is an admin's" in b.no("/stop", {"stop": False}, LIMITED)
    b.ok("/stop", {"stop": False})
    assert OA.stopped(b.db, "proj") == {}
    b.ok("/stop", {"stop": True, "all": True})
    assert OA.stopped(b.db, "other")["all"] is True
    b.ok("/stop", {"stop": False, "all": True})
    assert OA.stopped(b.db, "other") == {}


def test_what_was_switched_off_or_waits_too_long_is_not_handed_out(b):
    b.begin()
    b.ok("", {"id": b.ask()["id"], "yes": True})
    OW.save(b.svc, "proj", {"acts": {}}, "boss2")
    assert b.claim() == [] and b.page()["acts"]["done"][0]["said"] == "it was switched off"
    OW.save(b.svc, "proj", {"acts": ALL}, "boss2")
    b.move("T-1", "BLOCKED", "READY")
    b.blocked()
    b.ok("", {"id": b.ask()["id"], "yes": True})
    b.now += OA.TTL_S + 1
    assert b.claim() == []
    b.now += OA.TTL_S
    assert b.page()["acts"]["done"][0]["status"] == "lost"


def test_a_persons_own_action_goes_first(b):
    b.begin()
    b.ok("", {"id": b.ask()["id"], "yes": True})
    b.click("slot_ask", "", status="accepted")                       # the whole project's, and no person's pause or order
    b.click("prep_run_now", "T-1", status="accepted", who="foundry:slots")
    b.told(b.claim()[0])
    b.move("T-1", "BLOCKED", "READY")
    b.blocked()
    b.now += 7200
    b.ok("", {"id": b.ask()["id"], "yes": True})
    b.click("cancel", "T-1", status="accepted")
    assert b.claim() == [] and "a person does something" in b.page()["acts"]["done"][0]["said"]


@pytest.mark.parametrize("how", ["too late", "told too late", "a person was at it", "off and on", "stop and go"])
def test_a_yes_that_was_lost_is_asked_again_at_the_next_look(b, how):
    b.begin()
    i = b.ask()["id"]
    if how != "stop and go":
        b.ok("", {"id": i, "yes": True})
    if how == "too late":
        b.now += OA.TTL_S + 10
    elif how == "told too late":
        b.told(b.claim()[0], "rejected", GATE.LATE)
    elif how == "a person was at it":
        b.click("cancel", "T-1", status="accepted")
        assert b.claim() == []
        b.db.execute("UPDATE cc_actions SET status='rejected' WHERE kind='cancel'")
        b.now += 7200
    elif how == "off and on":
        OW.save(b.svc, "proj", {"acts": {}}, "boss2")
        b.claim()
        OW.save(b.svc, "proj", {"acts": ALL}, "boss2")
    else:
        b.ok("/stop", {"stop": True})
        b.ok("/stop", {"stop": False})
    b.claim()
    assert b.ask()["id"] > i


def test_what_cannot_be_checked_stops_that_act_alone(b, monkeypatch):
    b.begin()
    b.ok("", {"id": b.ask()["id"], "yes": True})
    b.db.execute(
        "INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, task_id, run_id, session_id, request_id, payload, "
        "summary, expected, status, status_detail, created_ts, expires_ts, updated_ts, seq) VALUES ('p1','kp1','anna','pause',"
        "'proj','S-2','','','','{}','x','{}','accepted','',?,?,?,0)", (b.now, b.now + 600, b.now))
    with monkeypatch.context() as m:
        m.setattr(OA, "_known", lambda *a: 1 / 0)
        r = b.c.post("/v1/foundry/control/claim", headers=COORD, json={"source_id": "coordinator:ws", "projects": ["proj"]})
    assert [a["kind"] for a in r.json()["actions"]] == ["pause"]
    assert b.page()["acts"]["done"][0]["said"] == "it could not be checked"


def test_one_fetched_already_is_offered_again_only_to_ask_what_became_of_it(b):
    b.begin()
    b.ok("", {"id": b.ask()["id"], "yes": True})
    assert len(b.claim()) == 1
    b.now += 61
    assert b.claim()[0]["expires_ts"] > b.now - 61
    b.ok("/stop", {"stop": True})
    b.now += 61
    [a] = b.claim()
    assert a["expires_ts"] == 1.0                            # the gate does nothing with it any more
    b.told(a)
    assert b.page()["acts"]["done"][0]["status"] == "done"


def test_an_older_coordinator_or_a_second_one_gets_nothing(b):
    b.begin()
    x = b.ask()
    b.features = []
    b.beat()
    assert "needs an update" in b.no("", {"id": x["id"], "yes": True}) and "needs an update" in b.page()["acts"]["problem"]
    b.features = [OA.FEATURE]
    b.beat()
    b.ok("", {"id": x["id"], "yes": True})
    r = b.c.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json={
        "source": {"id": "coordinator:two", "kind": "coordinator"}, "sent_ts": b.now, "projects": ["proj"],
        "features": [OA.FEATURE]})
    assert r.status_code == 200
    assert b.claim("coordinator:two") == [] and len(b.claim()) == 1
    b.move("T-1", "BLOCKED", "READY")
    b.blocked()
    b.say(("unblock", "T-1", ""))
    assert b.asks() == []


# ------------------------------------------------------------------ Undo, and what became of it

def test_undo_is_sent_as_the_person_who_pressed_it(b):
    b.begin()
    i = b.done()
    b.move("T-1", "BLOCKED", "READY", actor=GATE.ACTOR)
    d = b.page()["acts"]["done"][0]
    assert d["can_undo"]["name"] == "Pause it" and "running session stops now" in d["can_undo"]["hint"]
    b.ok("/stop", {"stop": True})                                     # a person's own: Stop does not hold it
    b.ok("/undo", {"id": i})
    [a] = b.claim()
    assert a["actor"] == "boss2" and a["payload"]["by"] == {"name": "boss2", "way": "key"} and a["payload"]["undo"] == b.row(i)["ref"]
    assert b.no("/undo", {"id": i})
    b.told(a, "rejected", "it cannot be paused")
    d = b.page()["acts"]["done"][0]
    assert d["status"] == "done" and d["undo"]["said"] == "it cannot be paused" and d["can_undo"]
    b.ok("/undo", {"id": i})
    [a] = b.claim()
    b.told(a, detail="T-1 is paused")
    v = b.page()["acts"]
    assert v["done"][0]["status"] == "undone" and v["counts"]["unblock"]["undone"] == 1


def test_undo_is_there_for_a_day_and_not_for_what_is_finished(b):
    b.begin()
    i = b.done()
    b.move("T-1", "BLOCKED", "READY")
    b.now += 86401
    assert "more than a day" in b.no("/undo", {"id": i}) and "no_undo" in b.page()["acts"]["done"][0]
    b.say(("note", "S-1", "x"))
    assert "nothing to take back" in b.no("/undo", {"id": b.asks()[0]["id"]})


def test_two_hours_later_it_says_how_the_sprint_stands(b):
    b.begin()
    b.done()
    b.move("T-1", "BLOCKED", "READY", actor=GATE.ACTOR)
    b.now += 600
    b.move("T-1", "READY", "BLOCKED")
    b.later(121)
    assert b.page()["acts"]["done"][0]["became"] == "Two hours later it had stopped again (BLOCKED)."


# ------------------------------------------------------------------ what it does is never counted as a person's

def test_its_own_acts_are_nobodys_in_the_comparison(b):
    assert OC._side(GATE.ACTOR) == "coordinator" and OC._side("boss2") == "people"
    b.begin()
    OW.save(b.svc, "proj", {"compare": True}, "boss2")
    b.later(1)
    b.say(("unblock", "T-1", ""), ("reorder", "S-3", "before S-1"))
    for x in b.asks():
        b.ok("", {"id": x["id"], "yes": True})
    for a in b.claim():
        b.told(a)
    b.move("T-1", "BLOCKED", "READY", actor=GATE.ACTOR)
    b.queue("S-3", "S-1", "S-2")
    b.later(2)
    for act in ("unblock", "reorder"):
        f = b.fig(act)
        assert not f.get("same") and not f.get("different") and "not said people" not in f and "not said ?" not in f, (act, f)
    assert [r for r in OW.rows(b.db, "proj", b.now) if r["kind"] == "act"] == []


# ------------------------------------------------------------------ who sees what

def test_a_limited_sign_in_sees_no_words_of_a_model_and_says_no_yes_to_a_note(b):
    b.begin()
    b.say(("note", "S-1", "the secret plan"), ("unblock", "T-1", ""))
    un, note = b.page(LIMITED)["acts"]["asks"]
    assert (note["text"], note["why"], note["model"], note["yes"]) == ("", "", "", False) and un["yes"] is True
    assert "the secret plan" not in json.dumps(b.page(LIMITED)["acts"])
    assert "only an admin" in b.no("", {"id": note["id"], "yes": True}, LIMITED)
    assert b.asks()[1]["text"] == "the secret plan"
    b.ok("", {"id": note["id"], "yes": False}, LIMITED)
    b.ok("", {"id": un["id"], "yes": True}, LIMITED)
    b.told(b.claim()[0], "rejected", "no model is free. The plan is at 91%")
    assert "91%" not in json.dumps(b.page(LIMITED)["acts"]) and "91%" in json.dumps(b.page()["acts"])


def test_its_tables_go_with_the_project_and_old_rows_with_the_log(b):
    assert {"owner_acts", "owner_acts_stop"} <= set(new_game.DATA_TABLES)
    b.begin(keep_days=7)
    b.ok("", {"id": b.ask()["id"], "yes": False})
    b.later(8 * 1440)
    assert b.row() is None


def test_a_deleted_users_name_and_a_project_that_was_given_away_leave_nothing(b):
    from foundry_router import owner_chat
    b.begin()
    i = b.ask()["id"]
    OA.decide(b.svc, "proj", i, False, {"name": "user:jane", "way": "page"}, False)
    OA.stop(b.svc, "proj", "user:jane")
    owner_chat.user_gone(b.db, "jane")
    assert "jane" not in json.dumps(b.db.query("SELECT * FROM owner_acts") + b.db.query("SELECT * FROM owner_acts_stop"))
    assert b.page()["acts"]["counts"]["unblock"]["no"] == 1 and OA.stopped(b.db, "proj")
    OA.project_gone(b.db, "proj")
    assert b.db.query("SELECT * FROM owner_acts") == [] and OA.stopped(b.db, "proj") == {}


# ------------------------------------------------------------------ the page

def draws(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    files = "".join(f"require({json.dumps(str(STATIC / f))});" for f in ("owner_compare.js", "owner_acts.js", "owner_watch.js"))
    r = subprocess.run([node, "-e", f"global.window = {{}}; {files} const W = window.OwnerWatch, A = window.OwnerActs;"
                        f"const say = v => console.log(JSON.stringify(v));\n{body}"],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_the_card_asks_and_the_drawer_shows_what_it_did(b):
    evil = "<img src=x onerror=alert(1)>"
    b.begin()
    b.done()
    b.say(("note", "S-1", evil), ("reorder", "S-3", "before S-1"))
    card, drawer = draws(f"const v = {json.dumps(b.page())}; say([W.cardHtml(v), W.drawerHtml(v, 'proj')]);")
    for text in ("Move S-3 before S-1 in the queue?", "It passes S-1, S-2.", "data-oa-yes=", "data-oa-no=", "Stop acting", "&lt;img"):
        assert text in card, text
    assert "<img" not in card + drawer and "It changes nothing" not in card + drawer
    for text in ("What it did", "Try T-1 again?", "Pause it", "Its running session stops now", 'data-ow-act="unblock"',
                 "There is no switch for that", "Stop acting in every project", 'value="ask" selected'):
        assert text in drawer, text
    b.ok("/stop", {"stop": True})
    card, drawer = draws(f"const v = {json.dumps(b.page())}; say([W.cardHtml(v), W.drawerHtml(v, 'proj')]);")
    assert "pressed Stop acting" in card and "data-oa-stop" not in card and "data-oa-start" in drawer


def test_a_sign_in_that_cannot_say_yes_reads_why_and_sees_no_button(b):
    b.begin()
    b.done()
    b.say(("note", "S-1", "be quick"))
    v = b.page(with_key(b, "kilo-admin", "admin"))
    card, drawer = draws(f"const v = {json.dumps(v)}; say([W.cardHtml(v), W.drawerHtml(v, 'proj')]);")
    assert "You cannot answer with this sign-in" in card and "named like a program" in card
    assert "data-oa-yes" not in card and "data-oa-undo" not in drawer and "data-oa-stop" in card
    assert "you can switch these off, not on" in drawer and "The Owner says: y" in card and "in the Owner" in card
    b.ok("/stop", {"stop": True})
    v = b.page(with_key(b, "house", "admin", "inference"))
    [drawer] = draws(f"const v = {json.dumps(v)}; say([W.drawerHtml(v, 'proj')]);")
    assert "data-oa-start" not in drawer and "scope inference" in drawer


def test_with_everything_off_the_card_says_what_it_said(b):
    b.begin(acts={})
    card, drawer = draws(f"const v = {json.dumps(b.page())}; say([W.cardHtml(v), W.drawerHtml(v, 'proj')]);")
    assert "It only says what it would do. It changes nothing." in card and "oa-h" not in card
    assert "no start, no pause, no note, no approval" in drawer and "What it did" not in drawer


def test_the_form_sends_the_switches_and_the_buttons_their_question(b):
    out = draws("""const sel = (k, v) => ({value: v, getAttribute: () => k});
      const form = {querySelector: id => ({checked: true, value: "5"}), querySelectorAll: q => q === "[data-ow-act]" ? [sel("unblock", "ask"), sel("note", "off")] : []};
      const sent = [], btn = (n, v) => ({n, disabled: false, getAttribute: () => v});
      const all = [btn("data-oa-yes", "4"), btn("data-oa-no", "5"), btn("data-oa-undo", "6"), btn("data-oa-stop", "all"), btn("data-oa-start", "1")];
      A.wire({querySelectorAll: q => all.filter(x => q === `[${x.n}]`)}, async (p, body) => { sent.push([p, body]); });
      (async () => { for (const x of all) await x.onclick(); say([W.body(form, []).acts, sent, all.some(x => x.disabled)]); })();""")
    assert out == [{"unblock": "ask", "note": "off"}, [
        ["", {"id": 4, "yes": True}], ["", {"id": 5, "yes": False}], ["/undo", {"id": 6}],
        ["/stop", {"stop": True, "all": True}], ["/stop", {"stop": False, "all": False}]], False]


def test_the_page_loads_the_file(b):
    page = (STATIC / "automation.html").read_text(encoding="utf-8")
    assert page.index("/ui/owner_acts.js?v=") < page.index("/ui/owner_watch.js?v=")
    r = b.c.get("/ui/owner_acts.js")
    assert r.status_code == 200 and "OwnerActs" in r.text
