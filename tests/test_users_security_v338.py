"""v0.181.338: users and security (Roblox game factory gap audit release 4, items 27-29,
decisions D45, D46, D50, D51).

- /mcp takes client keys too; a user's key sees only its allowed personas' tools and never
  the router's own data servers (SQLite, memory); the shared token keeps full access.
- An admin limits each user to some personas (D45); the limit applies to that user's keys.
- Calls a user's key makes with no bound session count against the user's agent number (D46).
- capture/records?include_users=1 needs an admin key (D50).
- Users cannot be turned on while Foundry-MCP is on with no token, and the token cannot be
  taken away while users are on (D51).
- A user stores and rotates their own projects' secrets, write-only (item 28).
- An optional Host name check against DNS rebinding (item 29), off by default.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from foundry_router import users as U
from tests.test_isolation_v317 import COORD, H, PW, SON_KEY, env  # noqa: F401

SON = {"Authorization": "Bearer " + SON_KEY}


def _son(env):                                                  # noqa: F811
    c = TestClient(env["peer"], base_url="https://testserver")
    assert c.post("/auth/login", json={"username": "son", "password": PW}).status_code == 200
    return c, {"x-foundry-csrf": c.get("/control/api/session").json()["csrf"]}


@pytest.fixture()
def senv(env):                                                  # noqa: F811
    app = env["app"]
    if not any(getattr(r, "path", "") == "/auth/me/secrets" for r in app.routes):
        from foundry_router.my_secrets import router
        app.include_router(router)
    return env


# ------------------------------------------------------------------------------ D50

def test_include_users_needs_an_admin_key(env):                 # noqa: F811
    c = env["c"]
    r = c.get("/v1/foundry/capture/records?include_users=1", headers=COORD)
    assert r.status_code == 403 and "admin scope" in r.text
    assert c.get("/v1/foundry/capture/records", headers=COORD).status_code == 200
    assert c.get("/v1/foundry/capture/records?include_users=1", headers=H).status_code == 200


# ------------------------------------------------------------------------------ D51

def test_users_on_needs_a_foundry_mcp_token(env, monkeypatch):     # noqa: F811
    c, svc = env["c"], env["svc"]
    with monkeypatch.context() as m:         # (an admin who signed in, v0.181.403)
        m.setattr("foundry_router.usage_stop.the_owner", lambda: "victor")
        assert c.post("/admin/api/config/users_auth", json={"enabled": False},
                      headers=H).status_code == 200

    def mcp(raw, token):
        raw.setdefault("mcp_aggregator", {}).update(enabled=True, token=token)
    svc.config_store.save(lambda raw: mcp(raw, None))
    r = c.post("/admin/api/config/users_auth", json={"enabled": True}, headers=H)
    assert r.status_code == 409 and r.json()["error"]["code"] == "mcp_token_needed", r.text
    svc.config_store.save(lambda raw: mcp(raw, "a-long-shared-token"))
    r = c.post("/admin/api/config/users_auth", json={"enabled": True}, headers=H)
    assert r.status_code == 200, r.text
    # and the token cannot be emptied while users are on
    r = c.post("/admin/api/mcp-aggregator", json={"enabled": True, "token": ""}, headers=H)
    assert r.status_code == 409 and "token" in r.text, r.text


# ------------------------------------------------------------------------------ D45

def test_personas_are_cleaned_and_limited():
    assert U.clean_personas(None) is None and U.clean_personas([]) is None
    assert json.loads(U.clean_personas(["a", " b ", "a", ""])) == ["a", "b"]
    assert json.loads(U.clean_personas("a, b")) == ["a", "b"]
    for bad in ([1], {"a": 1}, ["x" * 81], ["a\nb"]):
        with pytest.raises(U.UserError):
            U.clean_personas(bad)
    assert U.limit_personas(["a", "b"], []) == ["a", "b"]
    assert U.limit_personas([], ["a"]) == ["a"]
    assert U.limit_personas(["a", "b"], ["b", "c"]) == ["b"]
    assert U.limit_personas(["a"], ["c"]) == [U.NO_PERSONA]        # nothing left: nothing
    assert U.personas_of_row({"personas": "not json"}) == [U.NO_PERSONA]
    assert U.personas_of_row({"personas": None}) == []


def test_an_admin_limits_a_users_personas(env):               # noqa: F811
    c, svc = env["c"], env["svc"]
    r = c.post("/admin/api/users", json={"name": "son", "personas": ["Foundry-Chat"]},
               headers=H)
    assert r.status_code == 200 and r.json()["user"]["personas"] == ["Foundry-Chat"], r.text
    assert U.user_personas(svc, "son") == ["Foundry-Chat"]
    assert [u["personas"] for u in c.get("/admin/api/users", headers=H).json()["users"]
            if u["name"] == "son"] == [["Foundry-Chat"]]
    # the son's key carries the limit on every request (client_auth)
    from foundry_router import client_auth
    seen = {}

    @env["app"].get("/__t338_who")
    async def who():                                      # pragma: no cover - route body
        seen.update(client_auth.current())
        return {}
    c.get("/__t338_who", headers=SON)
    assert seen.get("personas") == ["Foundry-Chat"]
    assert client_auth.persona_allowed.__name__            # the check every route uses
    # an empty list gives every persona back
    assert c.post("/admin/api/users", json={"name": "son", "personas": []},
                  headers=H).json()["user"]["personas"] == []
    r = c.post("/admin/api/users", json={"name": "son", "personas": [7]}, headers=H)
    assert r.status_code == 400


# ------------------------------------------------------------------------------ item 27

class _Reg:
    def __init__(self, tools):
        self.tools = {t.name: t for t in tools}

    def enabled(self):
        return list(self.tools.values())

    def get(self, n):
        return self.tools.get(n)

    def mcp_tools_for_persona(self, p):
        return [self.tools[n] for n in p["tools"] if n in self.tools]


def _td(n, s):
    return SimpleNamespace(name=n, server=s, kind="mcp", disabled=False, description="",
                           parameters=None, annotations=None, read_only=None, destructive=None,
                           mcp_tool=None)


def _agg(clients=(), token="tok", users_on=True):
    from foundry_router.facade.mcp_aggregator import MCPAggregator
    reg = _Reg([_td("SQLite__read_query", "SQLite"), _td("memory__read_graph", "memory"),
                _td("web__search", "web"), _td("media__image", "media"),
                _td("playwright__run_code", "playwright")])       # no persona grants it
    personas = {"Chat": {"tools": ["web__search", "SQLite__read_query"]},
                "Media": {"tools": ["media__image"]}}
    cfg = SimpleNamespace(mcp_aggregator=SimpleNamespace(
        token=token, token_header="X-API-KEY", progress_heartbeat_seconds=0,
        user_hidden_servers=["SQLite", "memory"]),
        users_auth=SimpleNamespace(enabled=users_on), clients=list(clients))
    svc = SimpleNamespace(config_store=SimpleNamespace(config=cfg), tool_registry=reg,
                          personas=SimpleNamespace(get=personas.get,
                                                   list=lambda enabled_only=False: list(personas.values())))
    return MCPAggregator(svc), svc


def _client(name, key, scopes=("inference",), personas=(), owner=""):
    from foundry_router.client_keys import hash_key
    return SimpleNamespace(name=name, key=None, key_hash=hash_key(key), enabled=True,
                           scopes=list(scopes), personas=list(personas), owner=owner,
                           queue_class=None, projects=[], secret_names=[], slots=[])


def test_mcp_takes_client_keys_and_limits_a_users_key(monkeypatch):
    from foundry_router import owners as O
    agg, svc = _agg([_client("sons", "fnd_sons_key_1234567", owner="son"),
                     _client("ops", "fnd_ops_key_12345678", scopes=("admin",)),
                     _client("media-only", "fnd_media_key_123456", scopes=("media",))])
    monkeypatch.setattr(O, "key_owner_user", lambda s, cid: {"name": "son", "enabled": 1}
                        if cid == "sons" else None)
    monkeypatch.setattr(O, "key_refused", lambda s, cid, on=None: "")
    monkeypatch.setattr(U, "user_personas", lambda s, n: [])
    # the shared token and an admin's key: every tool
    assert agg._caller({"x-api-key": "tok"}) is None
    assert agg._caller({"authorization": "Bearer fnd_ops_key_12345678"}) is None
    # a key without inference or admin is not let in at all
    assert agg._key_of({"authorization": "Bearer fnd_media_key_123456"})[0] is None
    assert agg._key_of({"authorization": "Bearer nope"}) == (None, "unknown Foundry client key")
    # the son's key: only tools some persona grants, never the hidden (router data) servers
    lim = agg._caller({"authorization": "Bearer fnd_sons_key_1234567"})
    assert lim == {"user": "son", "personas": []}
    assert agg._caller_names(lim, None) == {"web__search", "media__image"}
    svc.config_store.config.mcp_aggregator.user_hidden_servers = ["web"]       # a setting
    assert agg._caller_names(lim, None) == {"SQLite__read_query", "media__image"}
    svc.config_store.config.mcp_aggregator.user_hidden_servers = ["SQLite", "memory"]
    # an admin's persona limit for the son narrows it to that persona's tools
    monkeypatch.setattr(U, "user_personas", lambda s, n: ["Chat"])
    lim = agg._caller({"authorization": "Bearer fnd_sons_key_1234567"})
    assert lim["personas"] == ["Chat"]
    assert agg._caller_names(lim, None) == {"web__search"}             # SQLite never
    assert agg._caller_names(lim, {"media__image", "web__search"}) == {"web__search"}
    # the owner could not be read, or the key went away after the guard: nothing
    monkeypatch.setattr(O, "key_owner_user", lambda s, cid: 1 / 0)
    lim = agg._caller({"authorization": "Bearer fnd_sons_key_1234567"})
    assert agg._caller_names(lim, None) == set()
    lim = agg._caller({"authorization": "Bearer fnd_gone_key_123456789"})
    assert agg._caller_names(lim, None) == set()
    # users off: every caller the guard let in sees every tool, as before
    svc.config_store.config.users_auth.enabled = False
    assert agg._caller({"authorization": "Bearer fnd_sons_key_1234567"}) is None


def test_hidden_servers_match_gateway_prefixes_and_star_personas_need_naming(monkeypatch):
    from foundry_router import owners as O
    agg, svc = _agg([_client("sons", "fnd_sons_key_1234567", owner="son"),
                     _client("sonadm", "fnd_sons_admin_12345", scopes=("admin",), owner="son")])
    gw = _td("SQLite__read_query", "docker-gateway")              # through the MCP gateway
    gw.mcp_tool = "SQLite__read_query"
    svc.tool_registry.tools["SQLite__read_query"] = gw
    monkeypatch.setattr(O, "key_owner_user", lambda s, cid: {"name": "son", "enabled": 1})
    monkeypatch.setattr(O, "key_refused", lambda s, cid, on=None: "")
    monkeypatch.setattr(U, "user_personas", lambda s, n: [])
    lim = agg._caller({"authorization": "Bearer fnd_sons_key_1234567"})
    assert "SQLite__read_query" not in agg._caller_names(lim, None)
    # a persona granting every tool ("*") does not count for a user who was given no list
    svc.personas = SimpleNamespace(get=lambda n: None, list=lambda enabled_only=False: [
        {"name": "Chat", "preferred_mcp_tools": '["*"]'}])
    assert agg._caller_names(lim, None) == set()
    # a user's key with only the admin scope acts with no scopes: not let in
    assert agg._key_of({"authorization": "Bearer fnd_sons_admin_12345"})[0] is None


def test_the_mcp_servers_list_and_call_apply_the_limit(monkeypatch):
    """The wiring: the real MCP server's list and call handlers read the caller per call."""
    import mcp.types as types
    from mcp.server.lowlevel.server import request_ctx
    from foundry_router import owners as O
    agg, svc = _agg([_client("sons", "fnd_sons_key_1234567", owner="son")])
    monkeypatch.setattr(O, "key_owner_user", lambda s, cid: {"name": "son", "enabled": 1}
                        if cid == "sons" else None)
    monkeypatch.setattr(O, "key_refused", lambda s, cid, on=None: "")
    monkeypatch.setattr(U, "user_personas", lambda s, n: [])
    called = []

    async def fake_dispatch(server, name, arguments, server_filter, hb, names, scope, client):
        called.append((name, names))
        return SimpleNamespace()
    monkeypatch.setattr(agg, "_dispatch_with_heartbeat", fake_dispatch)
    monkeypatch.setattr(agg, "_reply", lambda r: [])

    def req(headers, path="/mcp/"):
        return SimpleNamespace(request=SimpleNamespace(
            headers=headers, url=SimpleNamespace(path=path)))

    async def go(server, headers, path="/mcp/"):
        tok = request_ctx.set(req(headers, path))
        try:
            r = await server.request_handlers[types.ListToolsRequest](
                types.ListToolsRequest(method="tools/list"))
            names = sorted(t.name for t in r.root.tools)
            await server.request_handlers[types.CallToolRequest](types.CallToolRequest(
                method="tools/call", params=types.CallToolRequestParams(
                    name="SQLite__read_query", arguments={})))
            return names
        finally:
            request_ctx.reset(tok)
    server = agg._build_server("all", None)
    son = {"authorization": "Bearer fnd_sons_key_1234567"}
    assert asyncio.run(go(server, son)) == ["media__image", "web__search"]
    assert "SQLite__read_query" not in called[-1][1]          # the call carries the limit
    assert asyncio.run(go(server, {"x-api-key": "tok"})) == [
        "SQLite__read_query", "media__image", "memory__read_graph", "playwright__run_code",
        "web__search"]
    assert called[-1][1] is None                               # the token: every tool
    # the persona endpoint: a persona the user is not allowed is refused
    monkeypatch.setattr(U, "user_personas", lambda s, n: ["Media"])
    pserver = agg._build_server("persona", None, persona_mode=True)
    assert asyncio.run(go(pserver, son, "/mcp/persona/Media/")) == ["media__image"]
    with pytest.raises(Exception):
        asyncio.run(go(pserver, son, "/mcp/persona/Chat/"))


def test_the_mcp_guard_lets_keys_in_and_closes_an_empty_token_with_users_on(monkeypatch):
    from foundry_router import owners as O
    monkeypatch.setattr(O, "key_refused", lambda s, cid, on=None: "")
    agg, svc = _agg([_client("sons", "fnd_sons_key_1234567", owner="son")], token="")
    handled = []

    class Mgr:
        async def handle_request(self, scope, receive, send):
            handled.append(True)
            await send({"type": "http.response.start", "status": 200, "headers": []})
    app = agg._guarded(Mgr(), svc.config_store.config.mcp_aggregator)

    def call(headers):
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)
        asyncio.run(app({"type": "http", "headers": headers}, receive, send))
        return sent[0]["status"]
    son = [(b"authorization", b"Bearer fnd_sons_key_1234567")]
    assert call([]) == 401                                    # users on: never open
    assert call(son) == 200
    svc.config_store.config.users_auth.enabled = False
    assert call([]) == 200                                    # users off, no token: as before
    svc.config_store.config.mcp_aggregator.token = "tok"
    assert call([]) == 401 and call([(b"x-api-key", b"tok")]) == 200
    assert call(son) == 401                                   # users off: the token only
    # users on: a key whose owner is turned off is refused
    svc.config_store.config.users_auth.enabled = True
    assert call(son) == 200
    monkeypatch.setattr(O, "key_refused", lambda s, cid, on=None: "owner off")
    assert call(son) == 401


# ------------------------------------------------------------------------------ D46

def test_a_users_unbound_calls_count_against_their_agents(monkeypatch):
    from foundry_router import agent_guard as AG
    from foundry_router import budget as B
    from foundry_router.config import AgentLeasesConfig
    c = AgentLeasesConfig.model_validate({
        "enforce": True, "groups": [{"name": "claude", "backends": ["cc"]}],
        "assignments": [{"user": "son", "group": "claude", "count": 1}]})
    app_cfg = SimpleNamespace(agent_leases=c, clients=[
        SimpleNamespace(name="sons-key", owner="son"), SimpleNamespace(name="ops", owner=""),
        SimpleNamespace(name="o*", owner="son"),
        SimpleNamespace(name="sons-coord", owner="son", scopes=["inference", "orchestration"])])
    active = {}
    monkeypatch.setattr(AG, "_SVC", SimpleNamespace(ledger=SimpleNamespace(_active=active)))
    monkeypatch.setattr(AG, "_projects_of", lambda u: ["sonsgame"])
    # an admin's (or any user's while users are off) keys never get the unbound arm
    monkeypatch.setattr(AG, "_nonadmin", lambda u: False)
    AG._CACHE["rules"] = (None, [])
    only = AG.backstop_rules(app_cfg)[0].match
    assert not B.matches(only, B.CallCtx(backend="cc", client_id="sons-key", persona="Chat"))
    monkeypatch.setattr(AG, "_nonadmin", lambda u: u == "son")
    AG._CACHE["rules"] = (None, [])
    rules = AG.backstop_rules(app_cfg)
    assert len(rules) == 1
    m = rules[0].match
    unbound = B.CallCtx(backend="cc", client_id="sons-key", persona="Chat")
    bound = B.CallCtx(backend="cc", client_id="coordinator", project_id="sonsgame",
                      role="implementer", session_id="ses_1")
    assert B.matches(m, unbound) and B.matches(m, bound)
    assert not B.matches(m, B.CallCtx(backend="cc", client_id="ops"))         # an admin's key
    assert B.matches(m, B.CallCtx(backend="cc", client_id="o*"))     # a name is never a glob
    # the user's coordinator key: its sprint work counts through bound sessions only
    assert not B.matches(m, B.CallCtx(backend="cc", client_id="sons-coord"))
    # and a workstation's Kilo key (inference + media) is a machine's too
    app_cfg.clients.append(SimpleNamespace(name="sonpc-kilo", owner="son",
                                           scopes=["inference", "media"]))
    AG._CACHE["rules"] = (None, [])
    assert B.matches(AG.backstop_rules(app_cfg)[0].match,
                     B.CallCtx(backend="cc", client_id="sonpc-kilo"))
    AG._SVC.machines = SimpleNamespace(list=lambda: [{"kind": "workstation", "name": "sonpc"}])
    AG._CACHE["rules"] = (None, [])
    assert not B.matches(AG.backstop_rules(app_cfg)[0].match,
                         B.CallCtx(backend="cc", client_id="sonpc-kilo"))
    AG._CACHE["rules"] = (None, [])
    assert not B.matches(m, B.CallCtx(backend="other", client_id="sons-key"))
    assert not B.matches(m, B.CallCtx(backend="cc", client_id="coordinator",
                                      project_id="sonsgame", role="reviewer"))
    # an unbound call holds its place only while it is in flight; an ended bound session never
    from foundry_router import orchestration as OR
    monkeypatch.setattr(OR, "_REGISTRY", SimpleNamespace(lookup=lambda k: None))
    assert AG.counts(None, rules[0], unbound.key("session")) is False
    active[1] = unbound
    assert AG.counts(None, rules[0], unbound.key("session")) is True
    assert AG.counts(None, rules[0], "ses_ended") is False
    # a user's own session header keeps their sessions apart
    from foundry_router import client_auth as CA
    monkeypatch.setattr(B, "account_of", lambda be, m: "")
    monkeypatch.setattr(B, "is_paid", lambda be: False)
    tok = CA._client.set({"client_id": "sons-key", "session_key": "user:son:ses_2"})
    try:
        s2 = B.context_for("m", SimpleNamespace(name="cc"))
    finally:
        CA._client.reset(tok)
    assert s2.key("session") == "user:son:ses_2" != unbound.key("session")
    active[2] = s2
    assert AG.counts(None, rules[0], "user:son:ses_2") is True
    proj = SimpleNamespace(name="agents:sonsgame:claude")
    assert AG.counts(None, proj, "sons-key/Chat") is False          # project rows as before
    AG._CACHE["rules"] = (None, [])


# ------------------------------------------------------------------------------ item 28

def test_a_user_sets_and_clears_their_own_secrets(senv, monkeypatch):
    svc = senv["svc"]
    store = svc.secret_store
    if store.state() == "uninitialized":
        store.initialize("a long test passphrase 1", "test")
    elif store.state() == "locked":
        store.unlock("a long test passphrase 1")
    c, h = _son(senv)
    r = c.get("/auth/me/secrets")
    assert r.status_code == 200, r.text
    assert [p["project"] for p in r.json()["projects"]] == ["sonsgame"]
    body = {"value": "the-sons-open-cloud-key"}
    assert c.put("/auth/me/secrets/sonsgame/OPEN_CLOUD_KEY", json=body).status_code == 403
    r = c.put("/auth/me/secrets/sonsgame/OPEN_CLOUD_KEY", json=body, headers=h)
    assert r.status_code == 200, r.text
    assert "the-sons-open-cloud-key" not in r.text and r.json()["set"] is True
    listed = c.get("/auth/me/secrets").json()["projects"][0]["secrets"]
    assert [s["name"] for s in listed] == ["OPEN_CLOUD_KEY"]
    assert "the-sons-open-cloud-key" not in json.dumps(listed)
    assert store.meta("sonsgame", "OPEN_CLOUD_KEY")["set_by"] == "user:son"
    # never another user's project, the shared group or the router's own group
    for g in ("animaluprising", "shared", "router-only", "Bad Group"):
        r = c.put(f"/auth/me/secrets/{g}/X", json=body, headers=h)
        assert r.status_code in (403, 404), (g, r.text)
    r = c.put("/auth/me/secrets/sonsgame/X", json={**body, "extra": 1}, headers=h)
    assert r.status_code == 400
    # a refused value leaves no entry; a shared name, a lane group and a taken file are refused
    r = c.put("/auth/me/secrets/sonsgame/EMPTY_ONE", json={"value": ""}, headers=h)
    assert r.status_code == 400
    assert not any(s["name"] == "EMPTY_ONE" for s in store.list())
    store.set_value("shared", "SHARED_ONE", "x", "test")
    r = c.put("/auth/me/secrets/sonsgame/SHARED_ONE", json=body, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "name_taken"
    r = c.put("/auth/me/secrets/sonsgame/OTHER", json={**body, "file": "open_cloud_key.txt"},
              headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "file_taken"
    from foundry_router import my_slots as MS
    monkeypatch.setattr(MS, "_own_projects", lambda svc, u: ["sonsgame", "lane-slot-1"])
    import foundry_router.my_secrets as MSE
    monkeypatch.setattr(MSE, "_own_projects", lambda svc, u: ["sonsgame", "lane-slot-1"])
    assert c.put("/auth/me/secrets/lane-slot-1/X", json=body, headers=h).status_code == 403
    # over plain HTTP: refused unless Access → Secrets allows it
    from foundry_router import secrets_api as SA
    with monkeypatch.context() as m:
        m.setattr(SA, "_transport", lambda request: "http")
        m.setattr(svc.config_store.config.secrets, "allow_http", False)
        r = c.put("/auth/me/secrets/sonsgame/OPEN_CLOUD_KEY", json=body, headers=h)
        assert r.status_code == 403 and r.json()["error"]["code"] == "https_only", r.text
    r = c.post("/auth/me/secrets/sonsgame/OPEN_CLOUD_KEY/clear", json={}, headers=h)
    assert r.status_code == 200 and r.json()["set"] is False
    assert c.post("/auth/me/secrets/animaluprising/OPEN_CLOUD_KEY/clear", json={},
                  headers=h).status_code == 403
    # a key's session has no account; nobody signed in gets nothing
    anon = TestClient(senv["peer"], base_url="https://testserver")
    assert anon.get("/auth/me/secrets").status_code == 401


def test_my_secrets_routes_are_classified():
    from foundry_router.route_classes import OWN
    for p in ("/auth/me/secrets", "/auth/me/secrets/{group}/{name}",
              "/auth/me/secrets/{group}/{name}/clear"):
        assert p in OWN


# ------------------------------------------------------------------------------ item 29

def test_the_host_name_check(monkeypatch):
    monkeypatch.setattr(U, "own_host_names", lambda: ["localhost", "router", "router.lan"])
    off = SimpleNamespace(host_check=False, host_names=[])
    on = SimpleNamespace(host_check=True, host_names=["*.ts.net", "foundry.home"])
    assert U.host_allowed("evil.example", off)                         # off: as before
    for ok in ("192.168.1.5:8080", "[::1]:11443", "localhost:8080", "router.lan",
               "ROUTER:80", "box.tail1.ts.net", "foundry.home", "", "app.localhost"):
        assert U.host_allowed(ok, on), ok
    for bad in ("evil.example", "ts.net", "router.lan.evil.example", "foundry.home.evil"):
        assert not U.host_allowed(bad, on), bad
    assert U.host_only("[fe80::1]:443") == "fe80::1" and U.host_only("A.B.:80") == "a.b"
    assert U.clean_host_names([" Router.LAN. ", "*.ts.net", "router.lan"]) == [
        "router.lan", "*.ts.net"]
    for bad in (["*"], ["a b"], ["x" * 254], "router", [1], ["*.com"], ["*.lan"]):
        with pytest.raises(U.UserError):
            U.clean_host_names(bad)
    assert U.clean_host_names(["*.home.lan"]) == ["*.home.lan"]
    # the names clients used: the would-refuse list
    U._HOSTS_SEEN.clear()
    U.note_host("router.lan:8080", "coordinator")
    U.note_host("foundry-docker-1f2e:8080", "slot-1")
    assert U.hosts_refused(on) == [{"host": "foundry-docker-1f2e", "client": "slot-1"}]
    U._HOSTS_SEEN.clear()


def test_own_names_never_do_a_reverse_lookup_on_the_request(monkeypatch):
    import socket
    U._OWN_NAMES.clear()
    started = []
    monkeypatch.setattr(socket, "getfqdn", lambda: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(U.threading, "Thread", lambda **k: SimpleNamespace(
        start=lambda: started.append(k["name"])))
    names = U.own_host_names()
    assert "localhost" in names and started == ["own-host-names"]
    U._OWN_NAMES.clear()


def test_the_host_name_check_refuses_unknown_names_and_never_its_own_page(env, monkeypatch):  # noqa: F811
    c = env["c"]
    monkeypatch.setattr(U, "own_host_names", lambda: ["localhost"])
    # the page came in as testserver: turning the check on without that name is refused
    r = c.post("/admin/api/config/users_auth", json={"host_check": True}, headers=H)
    assert r.status_code == 409 and r.json()["error"]["code"] == "host_refused", r.text
    r = c.post("/admin/api/config/users_auth", json={"host_check": True,
                                                     "host_names": ["testserver"]}, headers=H)
    assert r.status_code == 200, r.text
    st = c.get("/admin/api/users", headers=H).json()["settings"]
    assert st["host_check"] is True and st["host_names"] == ["testserver"]
    assert st["your_host"] == "testserver"
    r = c.get("/admin/api/users", headers={**H, "host": "rebound.example"})
    assert r.status_code == 421 and r.json()["error"]["code"] == "host_not_allowed"
    r = c.post("/admin/api/config/users_auth", json={"host_names": ["bad name"]}, headers=H)
    assert r.status_code == 400


def test_the_new_settings_have_ui_controls():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    page = (root / "foundry_router/ui/static/index.html").read_text(encoding="utf-8")
    for needle in ('id="ua-hostcheck"', 'id="ua-hosts"', 'data-f="personas"',
                   "host_check: $(\"#ua-hostcheck\").checked", 'id="agg-uhide"',
                   "user_hidden_servers: $(\"#agg-uhide\")", "pel.dataset.edited"):
        assert needle in page, needle
    acc = (root / "foundry_router/ui/static/account.html").read_text(encoding="utf-8")
    assert 'id="f-secret"' in acc and "/auth/me/secrets" in acc
    assert {"host_check", "host_names"} <= set(U.SETTINGS)
