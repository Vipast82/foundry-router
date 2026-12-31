"""v0.181.321: the New Roblox game page (Roblox game factory plan phase 4, item 4.7, plan 7.2,
D18): open to every signed-in user, the project belongs to whoever makes it (an admin may make
one for any user), the id is unique across users, nothing is given to it, and the first
settings draft is the kit's."""

import argparse
import shlex
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foundry_router import users as U

ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse battery"
KEY = "fnd_admin_key_123456"
OPKEY = "fnd_plain_operator_123456"
H = {"Authorization": "Bearer " + KEY}


class Peer:
    def __init__(self, app, addr="192.168.0.20"):
        self.app, self.addr = app, addr

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            scope = {**scope, "client": (self.addr, 50123)}
        await self.app(scope, receive, send)


@pytest.fixture()
def env(app):
    from foundry_router.client_keys import hash_key
    from foundry_router import owners as O
    svc = app.state.services
    svc.config_store.save(lambda raw: raw.update(clients=[
        {"name": "ops", "key_hash": hash_key(KEY), "scopes": ["admin"]},
        {"name": "watcher", "key_hash": hash_key(OPKEY), "scopes": ["operator"]}]))
    O.clear_cache()
    peer = Peer(app)
    with TestClient(peer, base_url="https://testserver") as c:
        for name, role in (("victor", "admin"), ("son", "user")):
            assert c.post("/admin/api/users", json={"name": name, "role": role,
                                                    "password": PW}, headers=H).status_code == 200
        app.state.tls = True
        assert c.post("/admin/api/config/users_auth", json={"enabled": True},
                      headers=H).status_code == 200
        yield {"c": c, "peer": peer, "svc": svc, "app": app}
    O.clear_cache()


def _user(env, name="son"):
    c = TestClient(env["peer"], base_url="https://testserver")
    assert c.post("/auth/login", json={"username": name, "password": PW}).status_code == 200
    csrf = c.get("/control/api/session").json()["csrf"]
    return c, {"x-foundry-csrf": csrf}


def _key(env, key=KEY):
    c = TestClient(env["peer"], base_url="https://testserver")
    r = c.post("/control/api/login", json={"key": key})
    assert r.status_code == 200, r.text
    return c, {"x-foundry-csrf": r.json()["csrf"]}


GAME = {"id": "sonsgame", "name": "Son Game", "repo": "https://github.com/son/SonGame.git",
        "studio_sync": "mcp_push", "client": "opencode", "test_place_id": "123",
        "test_universe_id": 456, "live_place_id": 789}


def g(pid, **kw):
    """A game with its own ids (place ids are unique across projects)."""
    n = sum(map(ord, pid)) * 1000
    return {**GAME, "id": pid, "test_place_id": n + 1, "test_universe_id": n + 2,
            "live_place_id": n + 3, **kw}


def test_a_user_makes_a_game_that_is_theirs(env):
    c, h = _user(env)
    info = c.get("/control/api/newgame").json()
    assert info["may_make"] and not info["admin"] and info["me"] == "son"
    assert "users" not in info                                     # only an admin picks owners
    assert info["given"]["agents"] == 0 and len(info["given"]["waits"]) == 2
    assert c.post("/control/api/newgame", json=GAME).status_code == 403     # no CSRF header
    r = c.post("/control/api/newgame", json=GAME, headers=h)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["project"] == "sonsgame" and out["owner"] == "son"
    assert any("no agents assigned" in w for w in out["given"]["waits"])
    st = env["svc"].automation
    doc = st.draft("sonsgame")["doc"]
    rb = doc["settings"]["roblox"]
    assert rb["test_place_id"] == 123 and rb["test_universe_id"] == 456
    assert rb["never_publish_place_ids"] == [789] and rb["studio_sync"] == "mcp_push"
    assert doc["settings"]["workspace"]["clone_url"] == GAME["repo"]
    assert "path" not in doc["settings"]["workspace"]              # local keys stay out
    assert not [p for p in st.projects() if p["project"] == "sonsgame" and p["deployed_rev"]]
    from foundry_router.owners import project_owner
    assert project_owner(env["svc"], "sonsgame") == "son"
    # his own: he reads its settings and sees it in his games; the admin sees it with its owner
    assert c.get("/control/api/automation/projects/sonsgame/draft").status_code == 200
    assert [g["project"] for g in c.get("/control/api/newgame").json()["games"]] == ["sonsgame"]
    a, _ = _key(env)
    assert a.get("/control/api/newgame").json()["games"][0]["owner"] == "son"


def test_the_seed_command_is_the_kits(env):
    from foundry_coordinator import newgame as NG
    c, h = _user(env)
    out = c.post("/control/api/newgame", json={**GAME, "assets": False}, headers=h).json()
    argv = shlex.split(out["seed_command"])
    assert argv[:4] == ["python", "-m", "foundry_coordinator", "new-game"]
    p = argparse.ArgumentParser()
    NG.add_parser(p.add_subparsers(dest="cmd"))
    a = p.parse_args(argv[3:])
    assert (a.project_id, a.name, a.studio_sync, a.client, a.assets) == (
        "sonsgame", "Son Game", "mcp_push", "opencode", "off")
    assert (a.test_place, a.test_universe, a.live_place, a.push) == (123, 456, 789, True)


def test_ids_are_unique_across_users(env):
    c, h = _user(env)
    assert c.post("/control/api/newgame", json=GAME, headers=h).status_code == 200
    a, ah = _key(env)
    r = a.post("/control/api/newgame", json={**GAME, "name": "Other"}, headers=ah)
    assert r.status_code == 409 and "already exists" in r.text
    for pid in ("animaluprising", "roblox"):
        r = c.post("/control/api/newgame", json={**GAME, "id": pid}, headers=h)
        assert r.status_code == 409 and "reserved" in r.text
    env["svc"].db.execute("INSERT INTO project_owners (project, owner, set_ts, set_by) "
                          "VALUES ('gone', 'ghost', 0, 't')")       # an owner row of a deleted user
    assert c.post("/control/api/newgame", json={**GAME, "id": "gone"},
                  headers=h).status_code == 409


def test_who_owns_a_new_game(env):
    c, h = _user(env)
    r = c.post("/control/api/newgame", json={**GAME, "owner": "victor"}, headers=h)
    assert r.status_code == 403                                    # never for someone else
    assert c.post("/control/api/newgame", json={**GAME, "owner": "son"},
                  headers=h).status_code == 200
    a, ah = _key(env)
    r = a.post("/control/api/newgame", json=g("forson", owner="son"), headers=ah)
    assert r.json()["owner"] == "son", r.text
    assert a.post("/control/api/newgame", json=g("xtwo", owner="nobody"),
                  headers=ah).status_code == 400
    r = a.post("/control/api/newgame", json=g("mine", owner=""), headers=ah)
    assert r.json()["owner"] == "victor"                            # the first admin's
    # an admin user's own session: the game is theirs (not only the first admin's)
    v, vh = _user(env, "victor")
    assert v.get("/control/api/newgame").json()["me"] == "victor"
    r = v.post("/control/api/newgame", json=g("victorsown"), headers=vh)
    assert r.json()["owner"] == "victor", r.text
    # a plain operator key that belongs to nobody only reads
    w, wh = _key(env, OPKEY)
    assert w.get("/control/api/newgame").json()["may_make"] is False
    assert w.post("/control/api/newgame", json={**GAME, "id": "w1"}, headers=wh).status_code == 403


@pytest.mark.parametrize("bad", [
    {"id": "Bad"}, {"id": "a"}, {"id": "x" * 50}, {"name": 'say "hi"'}, {"name": "<b>"},
    {"name": "$(calc)"}, {"name": "a'b"}, {"name": "x;y"}, {"name": "%PATH%"},
    {"name": "Tom & Jerry"}, {"name": "-x"}, {"name": "a!b"}, {"name": "a(b)"},
    {"repo": "ssh://user:pw@host/x"}, {"repo": "ssh://-oProxyCommand=calc/x"},
    {"repo": "git@-oProxyCommand:x"}, {"repo": "https://-x.com/a"},
    {"repo": "file:///etc/passwd"}, {"repo": "https://x.y/a b"}, {"repo": "https://x.com/a;calc&b"},
    {"repo": "https://user:token@github.com/a/b.git"}, {"repo": "https://x.com/$(calc)"},
    {"studio_sync": "magic"},
    {"client": "vim"}, {"studio_only": True, "studio_sync": "rojo"},
    {"live_place_id": 123}, {"test_place_id": "abc"}, {"test_place_id": True},
    {"test_place_id": -5}])
def test_bad_fields_are_refused(env, bad):
    c, h = _user(env)
    r = c.post("/control/api/newgame", json={**GAME, **bad}, headers=h)
    assert r.status_code == 400, (bad, r.text)
    assert not [p for p in env["svc"].automation.projects() if p["project"] == "sonsgame"]


def test_a_studio_only_game_is_recorded(env):
    c, h = _user(env)
    r = c.post("/control/api/newgame", json={**GAME, "studio_only": True}, headers=h).json()
    assert r["studio_only"] and any("Studio import" in x for x in r["next"])
    assert c.get("/control/api/newgame").json()["games"][0]["studio_only"] == 1
    # v0.181.367: what is on, and what is still to set
    assert "the Lead" in r["on"][0] and any("Blender" in x for x in r["on"])
    assert any("Foundry-Kilo-Lead-Manager" in x for x in r["set"])


def test_a_limited_owners_game_names_only_their_personas(env):
    """v0.181.367: whoever makes it, the first settings switch off what would run on a persona
    the owner may not use (an admin's coordinator would run it on the admin's subscriptions)."""
    from foundry_coordinator import newgame as NG
    c = env["c"]
    mine = ["Foundry-Kilo-Implementer", "Foundry-Kilo-Review"]
    assert c.post("/admin/api/users", json={"name": "son", "personas": mine},
                  headers=H).status_code == 200
    ac, ah = _key(env)
    uc, uh = _user(env)
    for cl, h, body in ((uc, uh, g("lim-a")), (ac, ah, g("lim-b", owner="son"))):
        r = cl.post("/control/api/newgame", json=body, headers=h)
        assert r.status_code == 200, r.text
        assert "this owner may not use every persona" in r.json()["set"][0]
        s = env["svc"].automation.draft(body["id"], "t")["doc"]["settings"]
        assert not s["lead_manager"]["enabled"] and not s["helpers"]["enabled"]
        assert "the Lead" not in r.json()["on"][0]
        assert not [p for p in NG.named_personas(s) if "Helper" in p or "Opus" in p]


def test_given_counts_what_the_admin_gave(env):
    from tests.as_owner import as_owner
    a = env["c"]
    with as_owner():
        assert a.post("/admin/api/config/agent_leases", headers=H, json={
            "groups": [{"name": "local", "backends": ["strata"]}],
            "assignments": [{"user": "son", "group": "local", "count": 2}]}).status_code == 200
    c, _ = _user(env)
    g = c.get("/control/api/newgame").json()["given"]
    assert g["agents"] == 2 and not any("agents" in w for w in g["waits"])


def test_the_page():
    s = (ROOT / "foundry_router" / "ui" / "static" / "newgame.html").read_text(encoding="utf-8")
    assert '"use strict"' in s and "x-foundry-csrf" in s and "esc(r.seed_command)" in s
    acc = (ROOT / "foundry_router" / "ui" / "static" / "account.html").read_text(encoding="utf-8")
    assert 'href="/ui/newgame"' in acc


def test_the_page_is_served(env):
    r = env["c"].get("/ui/newgame")
    assert r.status_code in (200, 302, 303, 307)
    anon = TestClient(env["peer"], base_url="https://testserver", follow_redirects=False)
    r = anon.get("/ui/newgame")
    if r.status_code == 200:
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_ids_that_already_name_something_are_refused(env):
    """Secret groups, lane groups, shared, a key's project list, a machine's projects and a
    project a coordinator reports are all taken (the review's high finding)."""
    svc = env["svc"]
    c, h = _user(env)
    for pid in ("shared", "lane-slot4", "lane_x", "router-x"):
        r = c.post("/control/api/newgame", json=g(pid), headers=h)
        assert r.status_code == 409 and "reserved" in r.text, pid
    svc.secret_store.define("prepared", "OPEN_CLOUD")              # a name only, no value
    assert "prepared" in svc.secret_store.groups()
    r = c.post("/control/api/newgame", json=g("prepared"), headers=h)
    assert r.status_code == 409 and "secret group" in r.text
    svc.config_store.save(lambda raw: raw["clients"].append(
        {"name": "ws9", "key": "k" * 20, "scopes": ["inference"], "projects": ["keyed"]}))
    assert c.post("/control/api/newgame", json=g("keyed"), headers=h).status_code == 409
    svc.db.execute("INSERT INTO cc_sources (source_id, kind, client_id, detail, first_seen, "
                   "last_seen) VALUES ('coord:x', 'coordinator', 'coord', ?, 0, 0)",
                   ('{"projects": ["fromdisk"]}',))
    r = c.post("/control/api/newgame", json=g("fromdisk"), headers=h)
    assert r.status_code == 409 and "coordinator" in r.text


def test_place_ids_and_env_prefixes_in_use_are_refused(env):
    c, h = _user(env)
    assert c.post("/control/api/newgame", json=g("first"), headers=h).status_code == 200
    r = c.post("/control/api/newgame", json=g("second", test_place_id=g("first")["live_place_id"]),
               headers=h)
    assert r.status_code == 409 and "first" in r.text
    assert c.post("/control/api/newgame", json=g("my-game"), headers=h).status_code == 200
    r = c.post("/control/api/newgame", json=g("mygame"), headers=h)
    assert r.status_code == 409 and "env prefix" in r.text


def test_a_refused_draft_writes_nothing(env):
    c, h = _user(env)
    r = c.post("/control/api/newgame", json=g("hexname", name="a" * 40), headers=h)
    assert r.status_code == 400, r.text          # read as a literal secret: refused, not a 500
    assert not [p for p in env["svc"].automation.projects() if p["project"] == "hexname"]
    assert c.post("/control/api/newgame", json=g("hexname"), headers=h).status_code == 200


def test_limits_on_what_one_user_makes(env):
    c, h = _user(env)
    for i in range(10):
        assert c.post("/control/api/newgame", json=g(f"game{chr(97 + i)}"),
                      headers=h).status_code == 200
    r = c.post("/control/api/newgame", json=g("onemore"), headers=h)
    assert r.status_code == 429 and "nobody has deployed" in r.text
    big = c.post("/control/api/newgame", content=b'{"id": "' + b"x" * 70000 + b'"}',
                 headers={**h, "content-type": "application/json"})
    assert big.status_code == 413


def test_the_seed_command_quotes_every_value(env):
    c, h = _user(env)
    out = c.post("/control/api/newgame", json=g("quoted", name="My Big Game: 2?"), headers=h).json()
    assert "--name 'My Big Game: 2?'" in out["seed_command"]
    assert "--repo 'https://github.com/son/SonGame.git'" in out["seed_command"]


def test_old_data_under_an_id_keeps_it_taken(env):
    """Alerts, questions, pause status or sessions of a project nobody stores any more
    still name it: the id stays taken (second pass)."""
    svc = env["svc"]
    c, h = _user(env)
    svc.db.execute("CREATE TABLE IF NOT EXISTS cc_project_status (project_id TEXT PRIMARY KEY, "
                   "state TEXT)") if not svc.db.query(
        "SELECT name FROM sqlite_master WHERE name='cc_project_status'") else None
    cols = [r["name"] for r in svc.db.query("PRAGMA table_info(cc_project_status)")]
    svc.db.execute(f"INSERT INTO cc_project_status ({cols[0]}) VALUES ('petsim')")
    r = c.post("/control/api/newgame", json=g("petsim"), headers=h)
    assert r.status_code == 409 and "already keeps data" in r.text, r.text
    svc.db.execute("INSERT INTO work_sessions (session_id, project_id, created_ts, updated_ts) "
                   "VALUES ('w1', 'oldwork', 0, 0)")
    assert c.post("/control/api/newgame", json=g("oldwork"), headers=h).status_code == 409


def test_machines_and_assignments_keep_an_id_taken(env, monkeypatch):
    svc = env["svc"]
    c, h = _user(env)
    monkeypatch.setattr(svc.machines, "list", lambda *a, **k: [{"name": "m1", "project": "",
                                                               "projects": '["onabox"]'}])
    r = c.post("/control/api/newgame", json=g("onabox"), headers=h)
    assert r.status_code == 409 and "machine" in r.text, r.text

    def boom(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(svc.machines, "list", boom)
    r = c.post("/control/api/newgame", json=g("anyid"), headers=h)
    assert r.status_code == 409 and "could not be read" in r.text


def test_ids_only_the_deployed_revision_holds_are_in_use(env):
    """An undeployed draft that changed an id leaves the deployed id in use."""
    svc = env["svc"]
    a, ah = _key(env)
    assert a.post("/control/api/newgame", json=g("adminsgame"), headers=ah).status_code == 200
    st = svc.automation
    d = st.draft("adminsgame")
    st.deploy("adminsgame", d["etag"], "first", "test")
    d = st.draft("adminsgame")
    doc = d["doc"]
    old = doc["settings"]["roblox"]["test_place_id"]
    doc["settings"]["roblox"]["test_place_id"] = old + 77
    st.save_draft("adminsgame", doc, d["etag"], "test")
    c, h = _user(env)
    r = c.post("/control/api/newgame", json=g("claimer", test_place_id=old), headers=h)
    assert r.status_code == 409 and "adminsgame" in r.text


def test_a_users_key_makes_a_game_and_removes_it(env):
    from foundry_router.client_keys import hash_key
    svc = env["svc"]
    sk = "fnd_son_key_1234567890"
    svc.config_store.save(lambda raw: raw["clients"].append(
        {"name": "son.laptop", "key_hash": hash_key(sk), "scopes": ["operator"], "owner": "son"}))
    from foundry_router import owners as O
    O.clear_cache()
    c, h = _key(env, sk)
    r = c.post("/control/api/newgame", json=g("viakey"), headers=h)
    assert r.status_code == 200 and r.json()["owner"] == "son", r.text
    games = c.get("/control/api/newgame").json()["games"]
    assert [x["project"] for x in games] == ["viakey"] and not games[0]["deployed"]
    # someone else cannot remove it; its owner can; then the id stays taken (its history)
    v, vh = _user(env, "victor")
    a, ah = _key(env)
    assert a.post("/control/api/newgame", json=g("victors"), headers=ah).status_code == 200
    assert c.delete("/control/api/newgame/victors", headers=h).status_code == 404
    assert c.delete("/control/api/newgame/viakey").status_code == 403      # no CSRF
    r = c.delete("/control/api/newgame/viakey", headers=h)
    assert r.status_code == 200, r.text
    assert not [p for p in svc.automation.projects() if p["project"] == "viakey"]
    assert O.owner_of(svc, "viakey") != "son"
    assert c.post("/control/api/newgame", json=g("viakey"), headers=h).status_code == 409
    # a deployed game is an admin's to retire
    st = svc.automation
    st.deploy("victors", st.draft("victors")["etag"], "first", "test")
    assert a.delete("/control/api/newgame/victors", headers=ah).status_code == 409


def test_the_cap_counts_only_undeployed_games_still_theirs(env):
    svc = env["svc"]
    c, h = _user(env)
    for i in range(10):
        assert c.post("/control/api/newgame", json=g(f"cap{chr(97 + i)}"),
                      headers=h).status_code == 200
    assert c.post("/control/api/newgame", json=g("capover"), headers=h).status_code == 429
    st = svc.automation
    st.deploy("capa", st.draft("capa")["etag"], "first", "test")       # deployed: not counted
    assert c.post("/control/api/newgame", json=g("capk"), headers=h).status_code == 200
    assert c.delete("/control/api/newgame/capb", headers=h).status_code == 200
    assert c.post("/control/api/newgame", json=g("capl"), headers=h).status_code == 200


def test_a_users_key_never_pulls_a_lane_or_the_shared_group(env):
    from foundry_router.client_keys import hash_key
    from foundry_router import owners as O
    svc = env["svc"]
    sk = "fnd_son_secret_key_123456"
    svc.config_store.save(lambda raw: raw["clients"].append(
        {"name": "son.ws", "key_hash": hash_key(sk), "scopes": ["secrets"], "owner": "son"}))
    O.clear_cache()
    c = TestClient(env["peer"], base_url="https://testserver")
    for p in ("lane-slot4", "shared"):
        r = c.get("/v1/foundry/secrets/bundle", params={"project": p},
                  headers={"Authorization": "Bearer " + sk})
        assert r.status_code == 403, (p, r.text)
