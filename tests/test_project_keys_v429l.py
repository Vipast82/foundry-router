"""v0.181.429: a key with the admin scope that is limited to projects is held to them in the admin
addresses too, as in the control center; one rule (client_auth.limited_refusal). An admin key
without that limit, an admin's sign-in and a router whose page is open notice nothing."""
import asyncio
import json
import pathlib

import pytest
from fastapi.testclient import TestClient

from foundry_router import client_auth as CA
from tests.test_users_v315 import PW, Peer, _ck

ROOT = pathlib.Path(__file__).resolve().parents[1]
A = "/admin/api/"
KEYS = {"full": "fnd_full_admin_123456", "limited": "fnd_limited_admin_123",
        "member": "fnd_members_key_12345", "operator": "fnd_operator_key_1234"}
GAME, OTHER = "game-one", "game-two"
AUTO = {"X-Foundry-Automation": "1"}


def H(kind):
    return {"Authorization": "Bearer " + KEYS[kind]} if kind else {}


@pytest.fixture()
def env(app):
    from foundry_router.client_keys import hash_key
    svc = app.state.services

    def add(raw):
        raw["clients"] = [
            {"name": "full", "key_hash": hash_key(KEYS["full"]), "scopes": ["admin"]},
            {"name": "limited", "key_hash": hash_key(KEYS["limited"]), "scopes": ["admin"],
             "projects": [GAME]},
            {"name": "member", "key_hash": hash_key(KEYS["member"]), "scopes": ["inference"]},
            {"name": "operator", "key_hash": hash_key(KEYS["operator"]), "scopes": ["operator"],
             "projects": [GAME]}]
    svc.config_store.save(add)
    peer = Peer(app)
    with TestClient(peer, base_url="https://testserver") as c:
        yield {"c": c, "peer": peer, "app": app, "svc": svc}


def _protect(env, on=True):
    env["svc"].config_store.save(
        lambda raw: raw.setdefault("client_auth", {}).update(protect_admin=on))


def _users(env):
    """An admin (anna) and a user who owns the key `member` (ben); then users are on."""
    c = env["c"]
    for name, role in (("anna", "admin"), ("ben", "user")):
        r = c.post(A + "users", json={"name": name, "role": role, "password": PW}, headers=H("full"))
        assert r.status_code == 200, r.text
    r = c.post(A + "owners", json={"kind": "client", "name": "member", "owner": "ben"},
               headers=H("full"))
    assert r.status_code == 200, r.text
    r = c.post(A + "config/users_auth", json={"enabled": True, "allow_http_login": True},
               headers=H("full"))
    assert r.status_code == 200, r.text


def _browser(env, **body):
    """A browser of its own that signed in on the page, and its CSRF header."""
    b = TestClient(env["peer"], base_url="https://testserver")     # no second start of the app
    r = b.post("/auth/login", json=body)
    assert r.status_code == 200, r.text
    return b, {"X-Foundry-CSRF": _ck(b, "fr_csrf")}


def _limit(env, name, projects):
    env["svc"].config_store.save(lambda raw: [k.update(projects=projects) for k in raw["clients"]
                                              if k["name"] == name])


def _code(r):
    try:
        e = r.json().get("error")
    except ValueError:
        return ""
    return e.get("code", "") if isinstance(e, dict) else ""


def _held(r):
    return r.status_code == 403 and _code(r) == "limited_to_projects"


def _routes(app):
    """[(method, address)] of everything below /admin/api, names filled in."""
    import re
    out = []
    for r in app.routes:
        p = getattr(r, "path", "")
        if p.startswith(A):
            out += [(m, re.sub(r"\{project\}", OTHER, p) if "{project}" in p
                     else re.sub(r"\{\w+\}", "1", p)) for m in sorted(r.methods)]
    return out


# written down twice on purpose: a change of the rule is a change here too
READ_AND_CHANGED = ["setup/clients", "users", "owners", "user-access", "secrets", "secrets/pulls",
                    "provider-keys", "backup", "export", "data/export", "data/export-all",
                    "mcp-aggregator", "machines/s1/studio-password", "user-access/try",
                    "devlog", "lessons", "alerts/digests", "insights", "diagnostics",
                    "media", "media/artifacts/j1/0", "media/webhook",
                    "backup/download/x", f"automation/projects/{OTHER}/draft"]
CHANGED = [("POST", "setup/clients"), ("POST", "setup/clients/full/rotate"),
           ("PATCH", "setup/clients/limited"), ("DELETE", "setup/clients/full"),
           ("POST", "setup/client_auth"), ("DELETE", "setup/retired-names/x"),
           ("DELETE", "setup/rejected"), ("POST", "users"), ("POST", "users/anna/delete"),
           ("POST", "users/sessions/0123456789ab/end"), ("POST", "config/users_auth"),
           ("POST", "owners"), ("POST", "config/user_access"), ("POST", "secrets/init"),
           ("POST", "secrets/unlock"), ("PUT", "secrets/g/n"), ("POST", "secrets/settings"),
           ("PUT", "provider-keys/X"), ("POST", "backup"), ("POST", "backup/restore"),
           ("POST", "backup/restore/upload"), ("POST", "import"), ("POST", "config/versions/1/restore"),
           ("POST", "snapshots/1/restore"), ("POST", "config/backends"), ("POST", "config/pool"),
           ("POST", "config/pool_mode"), ("POST", "config/brain"), ("POST", "config/semantic_cache"),
           ("POST", "config/meridian"), ("POST", "config/media"), ("POST", "openrouter/backend"),
           ("POST", "meridian/auth_config"), ("POST", "mcp-aggregator"), ("POST", "mcp_servers"),
           ("POST", "mcp_servers/token"), ("POST", "gateway/add"), ("POST", "gateway/config_set"),
           ("POST", "gateway/inspect_config"), ("POST", "agents"), ("POST", "a2a"),
           ("POST", "code-checks"), ("POST", "media/webhook"), ("POST", "training/capture"),
           ("POST", "machines"), ("POST", "machines/s1/code"), ("POST", "machines/s1/studio-password"),
           ("POST", "machines/s1/assign"), ("POST", "git-servers"), ("POST", "git-servers/g/code"),
           ("POST", "config/git_servers"), ("POST", "config/releases"),
           ("POST", "releases/read-account"), ("POST", "config/agent_leases"),
           ("PUT", f"automation/projects/{OTHER}/draft"),
           ("POST", f"automation/projects/{OTHER}/deploy"),
           ("PUT", "automation/projects/_router/draft"), ("POST", "automation/projects/_router/deploy")]
# and changes that read like harmless ones: the alerts, the limits, the data, a test that sends a key
CHANGED += [("PUT", "alerts/settings"), ("POST", "alerts/ntfy"), ("POST", "alerts/test"),
            ("POST", "data/clear"), ("POST", "data/prune"), ("POST", "events/clear"),
            ("POST", "config/budgets"), ("POST", "config/cutoffs"), ("POST", "config/server"),
            ("PUT", "config/updates"), ("POST", "update/start"), ("POST", "restart"),
            ("PUT", "usage-guard"), ("POST", "usage-guard/override"), ("POST", "personas"),
            ("POST", "personas/setup"), ("POST", "backends/enabled"), ("POST", "backends/test"),
            ("POST", "semcache/test"), ("POST", "recall/search"), ("POST", "bench/run"),
            ("POST", "snapshots"), ("POST", "setup/queue"), ("POST", "setup/wizard"),
            ("POST", "dash/layouts"), ("POST", "agent-assignments/leases/1/release")]
# all it changes, and two addresses that only work out an answer
FREE = {("PUT", "automation/projects/{project}/draft"), ("POST", "automation/projects/{project}/deploy"),
        ("POST", "automation/projects/{project}/draft/reset"),
        ("POST", "automation/projects/{project}/import"),
        ("POST", "automation/projects/{project}/rollback"),
        ("POST", "automation/projects/{project}/validate"), ("POST", "automation/prep/actions"),
        ("POST", "training/grades"), ("POST", "automation/role-rules/preview"),
        ("POST", "automation/role-rules/test-path")}
TABLE = [("GET", p) for p in READ_AND_CHANGED] + CHANGED


def test_the_table_over_the_addresses_and_the_keys(env):
    c, svc = env["c"], env["svc"]
    _protect(env)
    before = json.dumps(svc.config_store.raw, sort_keys=True)
    real = {m for m, _ in _routes(env["app"])}
    assert {"GET", "POST", "PUT", "PATCH", "DELETE"} <= real
    for method, path in TABLE:
        body = None if method == "GET" else {}
        for kind, status, code in ((None, 401, "admin_key_required"),
                                   ("member", 403, "admin_key_required"),
                                   ("operator", 403, "admin_key_required"),
                                   ("limited", 403, "limited_to_projects")):
            r = c.request(method, A + path, headers={**H(kind), **AUTO}, json=body)
            assert (r.status_code, _code(r)) == (status, code), (method, path, kind, r.text)
        assert "limited to projects" in r.json()["error"]["message"]
        assert CA.limited_refusal({"scopes": ["admin"], "projects": []}, method, A + path) == ""
    assert json.dumps(svc.config_store.raw, sort_keys=True) == before


def test_the_table_names_real_addresses(env):
    """Every rule of the list stands for an address this router has, and every row above too."""
    have = _routes(env["app"])
    assert {("POST", A + p) for p in CA.CHANGED_BY_LIMITED} <= set(have)
    for rule in CA.NOT_FOR_LIMITED:
        assert any(CA._below(p.split("/")[3:], rule) for _, p in have), rule
    for method, path in TABLE:
        said = [CA.limited_refusal({"scopes": ["admin"], "projects": [GAME]}, m, p) for m, p in have
                if m == method and len(p.split("/")) == len((A + path).split("/"))
                and p.split("/")[3] == path.split("/")[0]]
        assert any(said), (method, path)


def test_the_same_with_a_sign_in_on_the_page(env):
    c, svc = env["c"], env["svc"]
    _users(env)
    limited, lh = _browser(env, key=KEYS["limited"])
    full, fh = _browser(env, key=KEYS["full"])
    anna, ah = _browser(env, username="anna", password=PW)
    ben, bh = _browser(env, username="ben", password=PW)
    before = json.dumps(svc.config_store.raw, sort_keys=True)
    for method, path in TABLE:
        body = None if method == "GET" else {}
        r = limited.request(method, A + path, headers={**lh, **AUTO}, json=body)
        assert _held(r), (method, path, r.text)
        r = c.request(method, A + path, headers={**H("limited"), **AUTO}, json=body)
        assert _held(r), (method, path, r.text)
        for who, h in ((ben, bh), (c, H("member")), (c, {})):
            r = who.request(method, A + path, headers={**h, **AUTO}, json=body)
            assert r.status_code in (401, 403) and not _held(r), (method, path, r.text)
    assert json.dumps(svc.config_store.raw, sort_keys=True) == before
    for who, h in ((full, fh), (anna, ah)):
        for path in ("setup/clients", "users", "owners", "user-access", "provider-keys", "backup",
                     "mcp-aggregator", "export"):
            assert who.get(A + path).status_code == 200, path
        r = who.post(A + "setup/client_auth", json={"mode": "optional"}, headers=h)
        assert r.status_code == 200, r.text
    # the CSRF token and the sign-in are asked for as before
    assert _code(anna.post(A + "setup/client_auth", json={"mode": "optional"})) == "csrf"


def test_it_makes_no_key_and_keeps_its_own_limit(env):
    c, svc = env["c"], env["svc"]
    _protect(env)
    for method, path, body in (
            ("POST", "setup/clients", {"name": "new", "scopes": ["admin"]}),
            ("POST", "setup/clients", {"name": "new", "scopes": ["inference"], "projects": [GAME]}),
            ("POST", "setup/clients/full/rotate", {}), ("DELETE", "setup/clients/full", None),
            ("PATCH", "setup/clients/limited", {"projects": []}),
            ("PATCH", "setup/clients/limited", {"note": "x"}),
            ("POST", "setup/client_auth", {"protect_admin": False}),
            ("POST", "config/users_auth", {"enabled": False}),
            ("POST", "import", {"bundle": {"format": "foundry-router-export",
                                           "config": {"clients": []}}})):
        r = c.request(method, A + path, json=body, headers=H("limited"))
        assert _held(r) and "key" not in r.json(), (path, r.text)
    now = {k.name: k for k in svc.config_store.config.clients}
    assert set(now) == {"full", "limited", "member", "operator"}
    assert now["limited"].projects == [GAME] and svc.config_store.config.client_auth.protect_admin
    assert c.get(A + "setup/clients", headers=H("full")).status_code == 200


@pytest.mark.parametrize("path", [
    "/admin/api/setup/clients/", "/admin/api/setup//clients", "//admin/api/setup/clients",
    "/admin//api/setup/clients", "/admin/api/Setup/Clients", "/ADMIN/API/setup/clients",
    "/admin/api/setup%2Fclients", "/admin/api/%73etup/clients", "/admin/api/./setup/clients",
    "/admin/api/status/../setup/clients", "/admin/api/status/%2e%2e/setup/clients",
    "/admin/api/setup/clients;x=1", "/admin/api/setup/clients%00", "/admin/api/setup/clients%2F",
    "/admin/api/setup\\clients", "/ui/../admin/api/setup/clients", "/admin/api/setup/clients?x=1",
    "/admin/api/setup/clients%0A", "/admin/api/setup/clients%0a%0A", "/admin/api/setup/clients%0D",
    "/admin/api/setup/clients%0D%0A", "/admin/api/setup/clients%09", "/admin/api/setup/clients%7F",
    "/admin/api/setup/clients%20", "/admin/api/setup/clients/%0A", "/admin/api/setup%0A/clients",
    "%0A/admin/api/setup/clients", "/admin/api/users%0A", "/admin/api/export%0A"])
def test_another_spelling_of_an_address_gives_nothing_either(env, path):
    svc = env["svc"]
    _protect(env)
    n = len(svc.config_store.config.clients)
    body = json.dumps({"name": "new", "scopes": ["admin"]}).encode()
    for method in ("GET", "HEAD", "OPTIONS", "POST", "PUT"):
        status, text = _raw(env["app"], method, path, H("limited"), body)
        assert status in (307, 403, 404, 405), (method, path, status)
        assert b"fnd_" not in text and b'"clients"' not in text, (method, path)
    assert len(svc.config_store.config.clients) == n


def _call(app, method, target, headers, body=b""):
    """One request with the address exactly as written: a test client would tidy it. The path is
    decoded once, as the web server does it."""
    from urllib.parse import unquote
    path, _, query = target.partition("?")
    got = {"status": 0, "body": b""}

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(m):
        if m["type"] == "http.response.start":
            got["status"] = m["status"]
        elif m["type"] == "http.response.body":
            got["body"] += m.get("body", b"")
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "https", "path": unquote(path), "raw_path": path.encode(),
             "query_string": query.encode(), "root_path": "", "server": ("testserver", 443),
             "client": ("192.0.2.20", 50123),
             "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"),
                         (b"content-length", str(len(body)).encode())]
             + [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    return got, app(scope, receive, send)


def _raw(app, method, target, headers, body=b""):
    got, call = _call(app, method, target, headers, body)
    asyncio.run(call)
    return got["status"], got["body"]


ENDS = ("\n", "\n\n", "\r", "\r\n", "\0", "\t", "\x0b", "\x1f", "\x7f", " ",
        "%0A", "%0a%0A", "%0D", "%00", "%09", "%7F", "%20")


def test_an_odd_ending_changes_no_answer(env):
    """Every address and method of the router, each with every ending: one with a control character
    gets no answer whoever asks, and with a space the answer of the check is the one without."""
    import re
    reached, svc = [], env["svc"]

    async def inner(scope, receive, send):
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    _protect(env)
    guard = CA.ClientAuthMiddleware(inner, lambda: svc.config_store.config)
    rows = sorted({(m, re.sub(r"\{\w+(:\w+)?\}", v, r.path)) for r in env["app"].routes
                   for m in getattr(r, "methods", None) or () for v in ("1", GAME, OTHER)})
    assert len(rows) > 600
    limited = {"scopes": ["admin"], "projects": [GAME]}

    async def run():
        for method, path in rows:
            plain = CA.limited_refusal(limited, method, path) if path.startswith("/admin") else ""
            for end in ENDS:
                for kind in ("limited", "full", None) if end in ("%0A", "%20") else ("limited",):
                    got, call = _call(guard, method, path + end, H(kind))
                    await call
                    if end in (" ", "%20"):
                        if kind == "limited":
                            if path.startswith("/admin"):
                                assert CA.limited_refusal(limited, method, path + " ") == plain, path
                            assert (b"limited_to_projects" in got["body"]) == bool(plain), (method, path)
                        reached.clear()
                    else:
                        assert got["status"] == 404 and not reached, (method, path, end, kind)
    asyncio.run(run())


def test_addresses_with_control_characters_get_no_answer(env):
    """In the router itself, page protected or open, and for the addresses anybody may read."""
    for on in (True, False):
        _protect(env, on)
        for path in ("/health", "/v1/models", "/ui", "/admin/api/status", "/openapi.json"):
            for kind in ("full", "member", None):
                for end in ("%0A", "%00"):
                    status, text = _raw(env["app"], "GET", path + end, H(kind))
                    assert (status, json.loads(text)["error"]["code"]) == (404, "not_found"), path


def test_the_pages_it_may_use_go_on_working(env):
    c = env["c"]
    _protect(env)
    for path in ("status", "config", "personas", "machines", "git-servers", "releases", "agents",
                 "mcp_servers", "meridian/auth", "config/versions", "snapshots", "data/tables",
                 "setup/queue", "setup/limits", "setup/wizard", "agent-assignments", "slot-pool",
                 "automation/schema"):
        a, b = (c.get(A + path, headers=H(k)) for k in ("limited", "full"))
        assert a.status_code == b.status_code == 200, (path, a.text[:200])


def test_a_projects_settings_by_its_key(env):
    c, st = env["c"], env["svc"].automation
    _protect(env)
    for p in (GAME, OTHER):
        st.draft(p, "test")
    P = A + "automation/projects"
    seen = {k: {x["project"] for x in c.get(P, headers=H(k)).json()["projects"]}
            for k in ("limited", "full")}
    assert GAME in seen["limited"] and OTHER not in seen["limited"]
    assert {GAME, OTHER} <= seen["full"]
    d = c.get(f"{P}/{GAME}/draft", headers=H("limited"))
    assert d.status_code == 200
    r = c.put(f"{P}/{GAME}/draft", json={"doc": d.json()["doc"], "etag": d.json()["etag"]},
              headers={**H("limited"), **AUTO})
    assert r.status_code == 200, r.text
    assert c.get(f"{P}/_router/draft", headers=H("limited")).status_code == 200      # shown, not changed
    for name in (OTHER, "_router", "Game-One", "game-one%20", "%67ame-two"):
        r = c.put(f"{P}/{name}/draft", json={"doc": {}, "etag": "x"}, headers={**H("limited"), **AUTO})
        assert _held(r), (name, r.text)
    assert c.get(f"{P}/{OTHER}/draft", headers=H("full")).status_code == 200


def test_a_projects_repo_changes_by_its_key(env, monkeypatch):
    c, cc, seen = env["c"], env["svc"].control, []
    _protect(env)
    monkeypatch.setattr(cc, "prep_view", lambda projects, project="": {"kept_to": projects})
    monkeypatch.setattr(cc, "action_view", lambda i, with_log=False: {"kind": "prep_add",
                                                                      "project_id": OTHER})
    real = cc.create_action
    monkeypatch.setattr(cc, "create_action", lambda *a, **k: seen.append(a[1]) or real(*a, **k))
    P = A + "automation/prep"
    for kind, kept in (("limited", [GAME]), ("full", [])):
        assert c.get(P, headers=H(kind)).json() == {"kept_to": kept}
        r = c.post(P + "/actions", headers={**H(kind), **AUTO}, json={
            "action": "remove", "project": OTHER, "idempotency_key": "key-" + kind, "entry_id": "x"})
        assert seen.pop() == kept and (r.json().get("code") == "forbidden") == (kind == "limited"), r.text
        assert c.get(P + "/actions/a1", headers=H(kind)).status_code == (404 if kept else 200)
    _protect(env, False)
    assert c.get(P, headers=H("limited")).json() == {"kept_to": []}        # an open page: as before


def test_a_sign_in_that_is_open_follows_its_key(env):
    """The page's sign-in and the control center's: a key that is limited afterwards holds both."""
    svc = env["svc"]
    _protect(env)
    k = TestClient(env["peer"], base_url="https://testserver")
    assert k.post("/control/api/login", json={"key": KEYS["full"]}).status_code == 200
    csrf = {"X-Foundry-CSRF": k.get("/control/api/session").json()["csrf"]}
    assert k.get("/control/api/session").json()["projects"] == []
    assert k.get("/control/api/chat/settings").status_code in (200, 404)
    _limit(env, "full", [GAME])
    assert k.get("/control/api/session").json()["projects"] == [GAME]
    r = k.put("/control/api/helpers/policy", json={"policy": {}}, headers=csrf)
    assert r.status_code == 403 and "restricted to projects" in r.text
    _limit(env, "full", [OTHER])
    assert k.get("/control/api/session").json()["projects"] == [OTHER]
    _limit(env, "full", [])
    _users(env)
    b, h = _browser(env, key=KEYS["full"])
    assert b.get(A + "setup/clients").status_code == 200
    _limit(env, "full", [GAME])
    assert _held(b.get(A + "setup/clients"))
    assert _held(b.post(A + "setup/clients", json={"name": "new", "scopes": ["admin"]}, headers=h))
    assert b.get(A + "status").status_code == 200
    assert "new" not in [x.name for x in svc.config_store.config.clients]


def test_the_chat_of_such_a_sign_in_changes_nothing_of_the_router(env):
    from foundry_router.chat_engine import Ctx
    eng = env["svc"].chat
    for tool, args in (("admin_get", {"path": A + "setup/clients"}), ("list_admin_endpoints", {}),
                       ("admin_call", {"method": "POST", "path": A + "setup/queue", "body": {}}),
                       ("get_router_config", {}), ("set_router_config", {"changes": {"logging.level": "INFO"}})):
        call = {"id": "1", "tool": tool, "args": args}
        ctx = Ctx(eng, "limited", [GAME], ["admin"], "t", "u")
        clean, why = eng.validate_call(call, ctx)
        assert clean is None and "limited to projects" in why, tool
        assert eng.validate_call(call, Ctx(eng, "full", [], ["admin"], "t", "u"))[1] != why, tool


def test_an_open_page_is_as_before(env):
    """protect_admin off: whoever calls gets what a call without a key gets."""
    c = env["c"]
    for path in ("setup/clients", "users", "provider-keys", "backup", "export", "mcp-aggregator",
                 f"automation/projects/{OTHER}/draft"):
        codes = [c.get(A + path, headers=H(k)).status_code for k in (None, "full", "limited")]
        assert codes == [200, 200, 200], path
    for i, k in enumerate((None, "full", "limited")):
        r = c.post(A + "setup/clients", json={"name": f"n{i}", "scopes": ["inference"]}, headers=H(k))
        assert r.status_code == 200, r.text


def test_what_asks_for_an_admins_key_on_an_open_page_too(env):
    c = env["c"]
    for kind, status in ((None, 403), ("limited", 403), ("full", 404)):
        r = c.post(A + "machines/none/studio-password", json={}, headers=H(kind))
        assert r.status_code == status, (kind, r.text)
        assert ("not limited to projects" in r.text) == (kind == "limited")
    r = c.post(A + "config/releases", json={}, headers=H("limited"))
    assert r.status_code == 403 and "not limited to projects" in r.text


def test_a_router_without_keys_is_as_before(app):
    with TestClient(Peer(app), base_url="https://testserver") as c:
        for path in ("setup/clients", "users", "provider-keys", "backup", "export", "status"):
            assert c.get(A + path).status_code == 200, path


def test_an_unlimited_admin_passes_every_address_unchanged(env):
    """The check itself around an app that only says what it was given: for every admin address the
    answer and what the routes learn about the caller are the same as without the rule."""
    seen = []

    async def inner(scope, receive, send):
        seen.append(CA.current())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    _protect(env)
    svc = env["svc"]
    guard = CA.ClientAuthMiddleware(inner, lambda: svc.config_store.config)
    rows = _routes(env["app"])
    assert len(rows) > 300
    for method, path in rows:
        assert _raw(guard, method, path, H("full")) == (200, b"ok"), (method, path)
        cur = seen.pop()
        assert cur["client_id"] == "full" and cur["projects"] == [] and "held_to_projects" not in cur
        status, _ = _raw(guard, method, path, H("limited"))
        held = bool(CA.limited_refusal({"scopes": ["admin"], "projects": [GAME]}, method, path))
        assert (status == 403) == held, (method, path)
        if not held:
            assert seen.pop()["held_to_projects"] is True


def test_every_change_of_the_router_is_decided(env):
    """A new address is refused until it is looked at: then it goes on the list, with its reason."""
    cur = {"scopes": ["admin"], "projects": [GAME]}
    free = {(m, p[len(A):].replace(f"/{GAME}/", "/{project}/")) for r in env["app"].routes
            for m in getattr(r, "methods", None) or () if m not in ("GET", "HEAD", "OPTIONS")
            for p in [r.path.replace("{project}", GAME)]
            if p.startswith("/admin") and not CA.limited_refusal(cur, m, p)}
    assert free == FREE, "look at it, then client_auth.CHANGED_BY_LIMITED and FREE"


def test_a_new_address_is_covered():
    cur = {"scopes": ["admin"], "projects": [GAME]}
    for path in ("setup/clients/x/new/thing", "secrets/new", "users/new", "backup/new/thing"):
        for method in ("GET", "HEAD", "OPTIONS", "POST", "DELETE"):
            assert CA.limited_refusal(cur, method, A + path), (method, path)
    for path in ("machines/new", "something/new", "training/grades/new", "automation/prep/actions/x/new",
                 f"automation/project/{GAME}/draft", "automation/projects"):
        for method in ("POST", "PUT", "PATCH", "DELETE", "NEW"):
            assert CA.limited_refusal(cur, method, A + path), (method, path)
        assert not CA.limited_refusal(cur, "GET", A + path), path
    for path in ("agent-runs", "users-x", "setup/clients-x", "status"):                 # whole parts
        assert not CA.limited_refusal(cur, "GET", A + path), path
    for who in (None, {}, {"scopes": ["admin"]}, {"scopes": ["operator"], "projects": [GAME]}):
        assert CA.limited_refusal(who, "POST", A + "users") == ""


def test_its_projects_settings_as_far_as_the_projects_owner(env):
    """What only an admin changes in a project's settings (commands, slots, personas, publishing) stays
    an admin's: in a draft, a reset, an import, a deploy and a rollback."""
    from foundry_automation import schema as S
    c, st = env["c"], env["svc"].automation
    _protect(env)
    P, h = f"{A}automation/projects/{GAME}", {**H("limited"), **AUTO}
    lim, full = h, {**H("full"), **AUTO}

    def put(headers, **settings):
        d = c.get(P + "/draft", headers=headers).json()
        doc = json.loads(json.dumps(d["doc"]))
        for k, v in settings.items():
            t, _, f = k.partition("__")
            doc["settings"].setdefault(t, {})[f] = v
        return c.put(P + "/draft", headers=headers, json={"doc": doc, "etag": d["etag"]})

    def refused(r):
        return r.status_code == 403 and r.json()["code"] == "admin_only"
    r = put(full, roles__implementer="Foundry-Coder")
    assert r.status_code == 200, r.text
    d = st.draft(GAME, "test")
    r = c.post(P + "/deploy", headers=lim, json={"etag": d["etag"]})
    assert refused(r) and "first deploy" in r.text
    r = c.post(P + "/deploy", headers=full, json={"etag": d["etag"]})
    assert r.status_code == 200, r.text
    assert S.is_admin_only("automation.playbook_path") and not S.is_admin_only("limits.max_attempts")
    r = put(lim, limits__max_attempts=3)
    assert r.status_code == 200, r.text
    for key, value in (("prep_queue__enabled", True), ("git__main_checkout", "C:/x"),
                       ("closeout__command", ["x"])):
        assert refused(put(lim, **{key: value})), key
    r = c.post(P + "/deploy", headers=lim, json={"etag": c.get(P + "/draft", headers=lim).json()["etag"]})
    assert r.status_code == 200 and "router_notes" not in r.json(), r.text
    assert put(full, prep_queue__enabled=True).status_code == 200
    e = c.get(P + "/draft", headers=lim).json()["etag"]
    assert refused(c.post(P + "/deploy", headers=lim, json={"etag": e}))          # an admin's edit waits
    assert refused(c.post(P + "/draft/reset", headers=lim, json={}))
    assert c.post(P + "/deploy", headers=full, json={"etag": e}).status_code == 200
    assert refused(c.post(P + "/rollback", headers=lim, json={"rev": 1}))
    toml = f'id = "{GAME}"\n[prep_queue]\npush = false\n'
    assert c.post(P + "/import", headers=lim, json={"toml": toml, "dry_run": True}).status_code == 200
    assert refused(c.post(P + "/import", headers=lim, json={"toml": toml}))
    assert c.post(P + "/import", headers=full, json={"toml": toml}).status_code == 200


def test_its_repo_changes_hold_no_command(env, monkeypatch):
    """As for an operator limited to projects, also from the control center."""
    c, cc = env["c"], env["svc"].control
    _protect(env)
    monkeypatch.setattr(cc, "coordinator_online", lambda *a, **k: True)
    k = TestClient(env["peer"], base_url="https://testserver")
    assert k.post("/control/api/login", json={"key": KEYS["limited"]}).status_code == 200
    csrf = {"X-Foundry-CSRF": k.get("/control/api/session").json()["csrf"]}
    rows = ({"entry_kind": "script", "command": "make"}, {"source": "x.patch"},
            {"patch_text": "diff", "after_actions": ["run:make"]})
    for i, row in enumerate((*rows, {"patch_text": "diff"})):
        ok, body = i == len(rows), {"message": "m", **row}
        r = c.post(A + "automation/prep/actions", headers={**H("limited"), **AUTO}, json={
            **body, "action": "add", "project": GAME, "idempotency_key": f"limited-{i}"})
        assert r.status_code == (200 if ok else 403), (row, r.text)
        assert ok or r.json()["code"] == "admin_only"
        r = k.post("/control/api/actions", headers=csrf, json={
            **body, "kind": "prep_add", "project_id": GAME, "idempotency_key": f"control-{i}"})
        assert r.status_code == (200 if ok else 403), (row, r.text)
        r = c.post(A + "automation/prep/actions", headers={**H("full"), **AUTO}, json={
            **body, "action": "add", "project": OTHER, "idempotency_key": f"full-key-{i}"})
        assert r.status_code == 200, (row, r.text)
    r = k.put("/control/api/settings", headers=csrf, json={"collect_reasoning": False})
    assert r.status_code == 403 and "restricted to projects" in r.text


def test_grading_and_the_role_rules_keep_to_its_projects(env, monkeypatch):
    c, svc = env["c"], env["svc"]
    _protect(env)
    monkeypatch.setattr(svc.control, "coordinator_online", lambda *a, **k: True)
    for kind, project, status in (("limited", OTHER, 403), ("limited", GAME, 200), ("full", OTHER, 200)):
        r = c.post(A + "training/grades", headers=H(kind), json={"project": project, "op": "count"})
        assert r.status_code == status, (kind, project, r.text)
    for p in (GAME, OTHER):
        svc.automation.draft(p, "test")
    from foundry_automation import role_rules as RR
    for path, more in (("preview", {}), ("test-path", {"op": "edit", "path": "x.txt"})):
        for kind, project, status in (("limited", OTHER, 404), ("limited", GAME, 200), ("full", OTHER, 200)):
            r = c.post(f"{A}automation/role-rules/{path}", headers={**H(kind), **AUTO},
                       json={"role": RR.RULE_ROLES[0], "project": project, **more})
            assert r.status_code == status, (path, kind, project, r.text)


def test_the_key_every_slot_trusts_is_not_its_own(env):
    """An admin key limited to projects registers no workstation key; a coordinator's key does."""
    c, svc = env["c"], env["svc"]
    pub = "ssh-ed25519 " + "AAAAC3NzaC1lZDI1NTE5AAAAI" + "B" * 43
    w = "/v1/foundry/control/workstation-ssh"
    for on in (True, False):
        _protect(env, on)
        r = c.post(w, headers=H("limited"), json={"name": "pc", "public_key": pub})
        assert r.status_code == 403 and _code(r) == "limited_to_projects", r.text
    assert c.post(w, headers=H("full"), json={}).status_code == 400
    svc.config_store.save(lambda raw: [k.update(scopes=["inference", "orchestration"], projects=[])
                                       for k in raw["clients"] if k["name"] == "limited"])
    assert c.post(w, headers=H("limited"), json={}).status_code == 400


def test_what_it_is_shown_holds_no_login(env):
    """No user and password in an address, no hash of a key, no address that is a secret itself; an
    unlimited admin's pages show what they showed."""
    c, svc = env["c"], env["svc"]
    _protect(env)

    def add(raw):
        raw.setdefault("backend_pool", {}).setdefault("internal", {}).setdefault("backends", []).append(
            {"name": "far", "type": "ollama", "url": "http://ben:example-Secret1@192.0.2.9:11434", "enabled": False})
        raw["alerts"] = {"ways": [{"name": "phone", "kind": "ntfy", "webhook_url":
                                   "https://ntfy.example.com/secret-topic-77"}]}
    svc.config_store.save(add)
    c.portal.call(svc.rebuild_pool)
    full = c.get(A + "config", headers=H("full")).text
    assert "example-Secret1" in full and "secret-topic-77" in full
    assert "example-Secret1" in c.get(A + "status", headers=H("full")).text
    vid = c.get(A + "config/versions", headers=H("full")).json()["versions"][0]["id"]
    for path in ("config", "status", "host/backends", "perf/advisor", "setup/wizard", "alerts/settings",
                 "config/versions", f"config/versions/{vid}", "connections", "backends"):
        r = c.get(A + path, headers=H("limited"))
        assert r.status_code in (200, 404), (path, r.text[:200])
        for hidden in ("example-Secret1", "secret-topic-77", svc.config_store.config.clients[0].key_hash):
            assert hidden not in r.text, path
    assert "192.0.2.9:11434" in c.get(A + "config", headers=H("limited")).text
    assert "https://ntfy.example.com/<redacted>" in c.get(A + "config", headers=H("limited")).text
    assert "key_hash: <redacted>" in c.get(f"{A}config/versions/{vid}", headers=H("full")).text


LINK = "Look at http://192.0.2.7/page?key=example-Secret2 and ask"


def _settings_with_a_login(env):
    """The project's settings, deployed by an unlimited admin, with a key in an address."""
    c, st = env["c"], env["svc"].automation
    for p in (GAME, OTHER):
        doc = st.draft(p, "test")["doc"]
        doc["settings"] = {"roles": {"implementer": "Foundry-Coder"}, "review": {"question": LINK},
                           "git": {"web_url": "https://ben:example-Secret1@git.example.com/g"}}
        for verb, path, body in (("PUT", "draft", {"doc": doc}), ("POST", "deploy", {})):
            r = c.request(verb, f"{A}automation/projects/{p}/{path}", headers={**H("full"), **AUTO},
                          json={**body, "etag": st.draft(p, "test")["etag"]})
            assert r.status_code == 200, r.text
    return st


def test_its_own_settings_come_back_whole(env):
    """The page saves the whole document it was given: nothing in it is a mark."""
    c = env["c"]
    _protect(env)
    st, P, h = _settings_with_a_login(env), f"{A}automation/projects/{GAME}", {**H("limited"), **AUTO}
    d = c.get(P + "/draft", headers=h).json()
    assert d["doc"]["settings"]["review"]["question"] == LINK
    for path in ("/revisions", "/revisions/1", "/diff"):
        assert "<redacted>" not in c.get(P + path, headers=h).text, path
    d["doc"]["settings"]["limits"] = {"max_attempts": 4}
    r = c.put(P + "/draft", headers=h, json={"doc": d["doc"], "etag": d["etag"]})
    assert r.status_code == 200, r.text
    r = c.post(P + "/deploy", headers=h, json={"etag": r.json()["etag"]})
    assert r.status_code == 200, r.text
    now = st.deployed(GAME)["doc"]["settings"]
    assert now["review"]["question"] == LINK and "example-Secret1" in now["git"]["web_url"]
    for path in (f"automation/projects/{OTHER}/draft", "automation/projects/_router/draft", "config"):
        assert "example-Secret" not in c.get(A + path, headers=h).text, path
    mine = {"scopes": ["admin"], "projects": [GAME]}
    assert CA._own_settings(mine, f"{A}automation/projects/{GAME}/draft")
    for path in (f"automation/projects/{OTHER}/draft", "automation/projects/_router/draft",
                 "automation/projects", "config", f"automation/prep/{GAME}"):
        assert not CA._own_settings(mine, A + path), path


def test_the_mark_of_a_hidden_value_is_never_stored(env):
    """Whoever saves, imports or deploys it, and whether a value stands there or not. Only a text that
    is stored just so already may stay."""
    c = env["c"]
    _protect(env)
    st, P, h = _settings_with_a_login(env), f"{A}automation/projects/{GAME}", {**H("full"), **AUTO}
    d = st.draft(GAME, "test")
    bad = json.loads(json.dumps(d["doc"]).replace("example-Secret2", "<redacted>"))
    r = c.put(P + "/draft", headers=h, json={"doc": bad, "etag": d["etag"]})
    assert r.status_code == 422 and r.json()["code"] == "hidden_value", r.text
    for said in ("settings.review.question", "Type the value there, or reload the page"):
        assert said in r.json()["error"]
    assert st.draft(GAME, "test") == d
    r = c.post(P + "/import", headers=h, json={
        "toml": f'id = "{GAME}"\n[review]\nquestion = "see http://192.0.2.7/?key=<redacted>"\n'})
    assert r.status_code == 422 and st.draft(GAME, "test") == d, r.text
    etag = st._write_draft(GAME, bad, 1, "test")                       # a draft from before
    r = c.post(P + "/deploy", headers=h, json={"etag": etag})
    assert r.status_code == 422 and st.deployed(GAME)["rev"] == 1, r.text
    r = c.put(P + "/draft", headers=h, json={"doc": bad, "etag": etag})          # as it is stored
    assert r.status_code == 200, r.text
    assert c.post(P + "/draft/reset", headers=h, json={}).status_code == 200
    d = st.draft(GAME, "test")
    for more, at in (({"closeout": {"steps_text": "a <redacted>"}}, "settings.closeout.steps_text"),
                     ({"roblox": {"devices": ["phone", "<redacted>"]}}, "settings.roblox.devices[1]")):
        doc = {**d["doc"], "settings": {**d["doc"]["settings"], **more}}
        r = c.put(P + "/draft", headers=h, json={"doc": doc, "etag": d["etag"]})
        assert r.status_code == 422 and at in r.json()["error"], r.text
    d = st.draft(OTHER, "new")                                         # a project never deployed
    etag = st._write_draft("game-new", {**d["doc"], "project": "game-new", "settings": bad["settings"]},
                           None, "test")
    r = c.post(f"{A}automation/projects/game-new/deploy", headers=h, json={"etag": etag})
    assert r.status_code == 422 and r.json()["code"] == "hidden_value", r.text


W = "/v1/foundry/work/"
T = "/v1/foundry/training/"


def _bound(env):
    """A session of each project, bound by an unlimited admin."""
    for sid, p in (("own", GAME), ("far", OTHER)):
        r = env["c"].post(W + "sessions", headers=H("full"), json={
            "session_id": sid, "project_id": p, "task_id": "S-1", "run_id": "run-" + sid,
            "role": "implementer", "persona": "P"})
        assert r.status_code == 200, r.text


def _scopes(env, *scopes):
    env["svc"].config_store.save(lambda raw: [k.update(scopes=list(scopes)) for k in raw["clients"]
                                              if k["name"] == "limited"])


def _rows(db):
    return [[dict(r) for r in db.query(f"SELECT * FROM {t} ORDER BY rowid")]
            for t in ("work_sessions", "work_tasks", "work_events", "training_outcomes", "training_status")]


def test_the_work_routes_keep_to_its_projects(env):
    c, db = env["c"], env["svc"].db
    _bound(env)
    h, before = H("limited"), _rows(db)
    for method, path, body in (
            ("POST", W + "sessions", {"session_id": "n1", "project_id": OTHER}),
            ("POST", W + "sessions", {"session_id": "far", "project_id": GAME}),
            ("POST", W + "sessions", {"session_id": "n2", "project_id": GAME, "parent_session_id": "far"}),
            ("POST", W + "sessions/far/end", {"outcome": "failed"}), ("GET", W + "sessions/far", None),
            ("GET", W + "sessions/far/served", None), ("PUT", W + f"tasks/{OTHER}/S-1", {"state": "COMPLETE"}),
            ("GET", W + f"usage?project={OTHER}", None), ("GET", W + "usage?session=far", None),
            ("GET", W + "usage?run=run-far", None), ("GET", W + "usage?task=S-1", None),
            ("GET", W + "denials?session=far", None), ("GET", W + "denials?run=run-far", None),
            ("GET", T + "events/cursor", None), ("POST", T + "events", {}), ("GET", T + "outcomes", None),
            ("POST", T + "outcomes", {}), ("GET", T + "grades", None), ("POST", T + "grades", {}),
            ("POST", T + "grades/calls", {}), ("POST", T + "datasets/a-set-of-data", {}),
            ("PUT", T + "status/p", {}), ("POST", T + "episodes/p", {})):
        r = c.request(method, path, headers=h, json=body)
        assert r.status_code in (400, 403, 404), (method, path, r.status_code, r.text)
        assert not path.startswith(T) or r.json()["code"] == "limited_to_projects", path
    event = {"event_id": "e1", "type": "x", "project_id": OTHER, "task_id": "S-1"}
    r = c.post(W + "events", headers=h, json={"events": [event]})
    assert r.json() == {"ok": True, "recorded": 0, "skipped_project_not_allowed": 1}
    assert _rows(db) == before
    # its own project, and every training address of the router is among the rows above
    for method, path, body in (
            ("POST", W + "sessions", {"session_id": "n3", "project_id": GAME, "task_id": "S-1",
                                      "role": "implementer"}),
            ("GET", W + "sessions/own", None), ("GET", W + f"usage?project={GAME}", None),
            ("GET", W + "denials?session=own", None), ("PUT", W + f"tasks/{GAME}/S-1", {"state": "REVIEWING"}),
            ("POST", W + "sessions/own/end", {"outcome": "ok"})):
        r = c.request(method, path, headers=h, json=body)
        assert r.status_code == 200, (method, path, r.text)
    r = c.post(W + "events", headers=h, json={"events": [{**event, "event_id": "e2", "project_id": GAME}]})
    assert r.json() == {"ok": True, "recorded": 1}
    assert len([1 for r in env["app"].routes for m in getattr(r, "methods", ()) or ()
                if r.path.startswith(T) and m != "HEAD"]) == 10


def test_the_work_routes_serve_a_running_coordinator_as_before(env):
    c = env["c"]
    _bound(env)
    _scopes(env, "orchestration")
    for method, path, body in (
            ("POST", W + "sessions", {"session_id": "n1", "project_id": GAME, "role": "implementer"}),
            ("GET", W + "sessions/own", None), ("PUT", W + f"tasks/{GAME}/S-1", {"state": "REVIEWING"}),
            ("GET", W + "usage?task=S-1", None), ("GET", W + "denials?run=run-own", None),
            ("POST", W + "sessions/own/end", {"outcome": "ok"}), ("GET", T + "outcomes", None),
            ("GET", T + "grades", None), ("PUT", T + "status/p", {"a": 1})):
        r = c.request(method, path, headers=H("limited"), json=body)
        assert r.status_code == 200, (method, path, r.text)


def test_a_heartbeat_hands_it_no_token_of_the_phone_service(env, monkeypatch):
    import time
    from foundry_router.control_center import CONTRACT
    from foundry_router.ui import alerts_routes as AR
    monkeypatch.setattr(AR, "client_place", lambda svc, watch: {"url": "u", "token": "t"})
    for scopes in (("admin",), ("operator",), ("orchestration",)):
        _scopes(env, *scopes)
        for kind in ("limited", "full"):
            r = env["c"].post("/v1/foundry/telemetry/heartbeat", headers=H(kind), json={
                "contract": CONTRACT, "source": {"id": "client:pc", "kind": "client"}, "sent_ts": time.time(),
                "router_watch": {"on": True}})
            assert r.status_code == 200, (scopes, kind, r.text)
            assert ("alert_place" in r.json()) == (kind == "full"), (scopes, kind)


def test_an_answer_is_cut_as_a_whole():
    from foundry_router.configops import without_logins
    got = []

    async def send(m):
        got.append(m)

    async def run(kind, *parts):
        got.clear()
        out = without_logins(send)
        await out({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", kind), (b"content-length", b"%d" % sum(map(len, parts)))]})
        for i, p in enumerate(parts):
            await out({"type": "http.response.body", "body": p, "more_body": i + 1 < len(parts)})
        return dict(got[0]["headers"]), b"".join(m.get("body", b"") for m in got[1:])
    h, body = asyncio.run(run(b"application/json", b'{"u": "http://a:b', b'c@h/x", "n": 1}'))
    assert json.loads(body) == {"u": "http://a:<redacted>@h/x", "n": 1}
    assert h[b"content-length"] == str(len(body)).encode()
    same = b'{"u":  "http://h/x"}'
    assert asyncio.run(run(b"application/json", same))[1] == same                  # nothing to cut
    assert asyncio.run(run(b"text/plain; charset=utf-8", b"see http://a:bc@h"))[1] == b"see http://a:<redacted>@h"
    for kind in (b"text/event-stream", b"application/zip"):
        assert asyncio.run(run(kind, b"http://a:b", b"c@h"))[1] == b"http://a:bc@h" and len(got) == 3


def test_an_export_keeps_what_an_import_needs(env):
    """Only what is shown hides a key's hash: a bundle without secrets still brings the keys along."""
    from foundry_router.configops import redact
    raw = env["svc"].config_store.raw
    assert redact(raw)["clients"][0]["key_hash"] == raw["clients"][0]["key_hash"]
    assert redact(raw, hashes=True)["clients"][0]["key_hash"] == "<redacted>"


def test_a_name_with_a_line_break_is_no_name():
    from foundry_router import automation_store, git_servers, machines, orchestration, provider_keys
    from foundry_router import secret_store, users
    from foundry_router.ui import setup_routes
    for rx, good in ((users.NAME_RE, "ben"), (users.HOST_RE, "a.example.com"), (setup_routes.NAME_RE, "k-1"),
                     (secret_store.GROUP_RE, "g"), (secret_store.NAME_RE, "N"), (machines.SLOT_RE, "s1"),
                     (machines.HOST_RE, "192.0.2.5"), (provider_keys.NAME_RE, "X"),
                     (git_servers.NAME_RE, "git"), (orchestration._ID, "a:b"),
                     (automation_store._PROJECT, "_router")):
        assert rx.match(good) and not rx.match(good + "\n"), rx.pattern


def test_the_page_keeps_a_key_that_can_manage_the_others(env):
    c = env["c"]
    r = c.post(A + "setup/client_auth", json={"protect_admin": True}, headers=H("limited"))
    assert r.status_code == 409 and "lock you out" in r.text
    assert c.post(A + "setup/client_auth", json={"protect_admin": True},
                  headers=H("full")).status_code == 200
    for method, body in (("DELETE", None), ("PATCH", {"projects": [GAME]}), ("PATCH", {"enabled": False})):
        r = c.request(method, A + "setup/clients/full", json=body, headers=H("full"))
        assert r.status_code == 409 and "last admin key" in r.text, r.text
    r = c.patch(A + "setup/clients/full", json={"projects": [], "note": "n"}, headers=H("full"))
    assert r.status_code == 200, r.text
    r = c.patch(A + "setup/clients/limited", json={"projects": [GAME, OTHER]}, headers=H("full"))
    assert r.status_code == 200, r.text


def test_the_data_page_says_why_there_is_no_backup():
    html = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    card = html[html.index("async function backupCard()"):html.index("async function providerKeysCard()")]
    assert "if (e.status === 403) no = e.message;" in card and "${esc(no)}" in card
    assert '"#dx-all, .dx-exp, #ex-btn, #im-go, .dx-clear, #dx-prune, #dx-save, #hf-save' in card and "b.disabled = true" in card


def test_a_limited_key_is_no_last_admin_key(env):
    """It manages no keys, so it is switched off and deleted like any other, and the setup page does not
    count it."""
    c, svc = env["c"], env["svc"]
    _users(env)
    anna, h = _browser(env, username="anna", password=PW)
    svc.config_store.save(lambda raw: raw.update(clients=[k for k in raw["clients"] if k["name"] != "full"]))
    assert anna.get(A + "setup/wizard").json()["steps"]["admin"]["admins"] == []
    for method, body in (("PATCH", {"enabled": False}), ("PATCH", {"enabled": True}),
                         ("PATCH", {"scopes": ["inference"]}), ("PATCH", {"scopes": ["admin"]}),
                         ("DELETE", None)):
        r = anna.request(method, A + "setup/clients/limited", json=body, headers=h)
        assert r.status_code == 200, (method, body, r.text)


def test_the_provider_keys_card_says_why_it_is_empty():
    html = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    card = html[html.index("async function providerKeysCard()"):]
    card = card[:card.index("d.keys.map")]
    assert "if (e.status === 403) no = e.message;" in card and "${esc(no)}" in card
