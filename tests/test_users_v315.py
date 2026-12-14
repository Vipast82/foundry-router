"""v0.181.315: users and signing in (Roblox game factory plan 10.1-10.2, phase 4 item 4.1).

Off by default nothing changes. On: /admin needs an admin user's session (or an admin key),
writes with the cookie need the CSRF header, sign-in goes over HTTPS unless allowed over HTTP,
five wrong tries make each further try wait, only allowed addresses reach the router, and the
last admin who can sign in cannot be removed."""

import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foundry_router import users as U

ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse battery"
KEY = "fnd_admin_key_123456"
CHAT = "fnd_chat_key_1234567"
SCOPED = "fnd_scoped_admin_99999"
H = {"Authorization": "Bearer " + KEY}


class Peer:
    """The socket peer address the app sees (TestClient's own is not an address)."""

    def __init__(self, app, addr="192.168.0.20"):
        self.app, self.addr = app, addr

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            scope = {**scope, "client": (self.addr, 50123)}
        await self.app(scope, receive, send)


@pytest.fixture()
def env(app):
    from foundry_router.client_keys import hash_key
    svc = app.state.services

    def add(raw):
        raw["clients"] = [
            {"name": "ops", "key_hash": hash_key(KEY), "scopes": ["admin"]},
            {"name": "chat", "key_hash": hash_key(CHAT), "scopes": ["inference"]},
            {"name": "games", "key_hash": hash_key(SCOPED), "scopes": ["admin"],
             "projects": ["animaluprising"]}]
    svc.config_store.save(add)
    peer = Peer(app)
    with TestClient(peer, base_url="https://testserver") as c:
        yield {"c": c, "peer": peer, "app": app, "svc": svc}


def _admin(env, name="victor", role="admin", pw=PW):
    r = env["c"].post("/admin/api/users", json={"name": name, "role": role, "password": pw})
    assert r.status_code == 200, r.text
    return r.json()["user"]


def _on(env, **kw):
    r = env["c"].post("/admin/api/config/users_auth", json={"enabled": True, **kw}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["settings"]


def _login(c, name="victor", pw=PW):
    return c.post("/auth/login", json={"username": name, "password": pw})


def _ck(c, name):
    return c.cookies.get(U.HOST_PREFIX + name) or c.cookies.get(name)


def _csrf(c):
    return {"X-Foundry-CSRF": _ck(c, U.CSRF_COOKIE)}


def test_off_by_default_nothing_changes(env):
    c = env["c"]
    assert env["svc"].config_store.config.users_auth.enabled is False
    assert c.get("/admin/api/users").status_code == 200        # no key, as every admin route
    r = _login(c)
    assert r.status_code == 409 and r.json()["error"]["code"] == "users_off"
    assert "users_auth" not in env["svc"].config_store.raw     # the default writes nothing
    assert "x-frame-options" not in c.get("/ui").headers       # the page as before
    # a key without the admin scope is refused here
    assert c.get("/admin/api/users", headers={"Authorization": "Bearer " + CHAT}).status_code == 403


def test_users_are_kept_without_their_password(env):
    c = env["c"]
    u = _admin(env)
    assert u == {**u, "name": "victor", "role": "admin", "enabled": True, "has_password": True}
    assert "pw_hash" not in str(c.get("/admin/api/users").json())
    row = env["svc"].db.query_one("SELECT pw_hash FROM users WHERE name='victor'")
    assert row["pw_hash"].startswith("scrypt$") and PW not in row["pw_hash"]
    for body, code in (({"name": "x", "password": PW}, "bad_name"),
                       ({"name": "son", "password": "short"}, "weak_password"),
                       ({"name": "son", "role": "root"}, "bad_role"),
                       ({"name": "son", "is_admin": True}, "unknown_field"),
                       ({"name": "son", "roblox_user_id": "abc"}, "bad_roblox_user_id")):
        r = c.post("/admin/api/users", json=body)
        assert r.status_code == 400 and r.json()["error"]["code"] == code, (body, r.text)
    assert U.check_password(PW, row["pw_hash"]) and not U.check_password("wrong", row["pw_hash"])


def test_turning_users_on_needs_a_key_an_admin_and_https(env):
    c = env["c"]
    r = c.post("/admin/api/config/users_auth", json={"enabled": True, "allow_http_login": True})
    assert r.status_code == 403 and r.json()["error"]["code"] == "admin_key_required"
    r = c.post("/admin/api/config/users_auth", json={"enabled": True}, headers=H)
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_admin"
    _admin(env)
    r = c.post("/admin/api/config/users_auth", json={"enabled": True}, headers=H)
    assert r.status_code == 409 and r.json()["error"]["code"] == "https_needed"
    for bad in ({"allowlist": ["not-a-range"]}, {"session_hours": "x"}, {"pinned": ["1.2.3.4"]}):
        assert c.post("/admin/api/config/users_auth", json=bad, headers=H).status_code == 400, bad
    # saving with users off keeps no address
    assert c.post("/admin/api/config/users_auth", json={"session_hours": 8}).status_code == 200
    assert U.store(env["app"]).pinned() == []
    st = _on(env, allow_http_login=True)
    assert st["enabled"] and st["pinned"] == ["192.168.0.20"]       # the saving admin stays in
    assert st["https_running"] is False


def test_signed_in_admin_reaches_the_pages_and_writes_need_csrf(env):
    c = env["c"]
    _admin(env)
    _on(env, allow_http_login=True)
    r = c.get("/admin/api/users")
    assert r.status_code == 401 and r.json()["error"]["code"] == "login_required"
    assert _login(c, pw="wrong password").status_code == 401
    r = _login(c)
    assert r.status_code == 200 and r.json()["role"] == "admin" and "token" not in r.json()
    # over HTTPS the cookies carry the __Host- prefix (Secure, path /, this host only)
    assert c.cookies.get(U.HOST_PREFIX + U.COOKIE) and c.cookies.get(U.HOST_PREFIX + U.CSRF_COOKIE)
    assert c.cookies.get(U.COOKIE) is None
    assert c.get("/admin/api/users").status_code == 200
    assert c.get("/auth/session").json()["user"] == "victor"
    assert c.get("/ui").headers["x-frame-options"] == "DENY"
    body = {"name": "son", "role": "user", "password": PW}
    r = c.post("/admin/api/users", json=body)
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf"
    r = c.post("/admin/api/users", json=body, headers={**_csrf(c), "Origin": "https://evil.example"})
    assert r.status_code == 403
    assert c.post("/admin/api/users", json=body, headers=_csrf(c)).status_code == 200
    # the control center takes the same session, and its sign-out ends it
    s = c.get("/control/api/session")
    assert s.status_code == 200 and s.json()["actor"] == "user:victor"
    r = c.post("/control/api/logout", headers={"x-foundry-csrf": s.json()["csrf"]})
    assert r.status_code == 200
    assert c.get("/admin/api/users").status_code == 401
    assert _login(c).status_code == 200
    assert c.post("/auth/logout", headers=_csrf(c)).status_code == 200
    assert c.get("/admin/api/users").status_code == 401


def test_a_cookie_planted_over_http_is_not_read_over_https(env):
    c = env["c"]
    _admin(env)
    _on(env, allow_http_login=True)
    plain = TestClient(Peer(env["app"]), base_url="http://testserver")   # no lifespan: shares the app
    assert _login(plain).status_code == 200
    tok = plain.cookies.get(U.COOKIE)
    assert tok
    c.cookies.set(U.COOKIE, tok)
    assert c.get("/admin/api/users").status_code == 401             # https reads __Host- only


def test_a_user_signs_in_but_gets_no_admin_pages(env):
    c = env["c"]
    _admin(env)
    _admin(env, "son", "user")
    _on(env, allow_http_login=True)
    assert _login(c, "son").status_code == 200
    assert c.get("/admin/api/users").status_code == 403
    # v0.181.317 (4.4): the control center, limited to their projects (none given yet)
    s = c.get("/control/api/session").json()
    assert s["role"] == "user" and s["projects"] == ["(none)"]


def test_passwords_only_over_https_unless_allowed(env, app):
    c = env["c"]
    _admin(env)
    _on(env, allow_http_login=True)
    assert _login(c).status_code == 200
    r = c.post("/admin/api/config/users_auth", json={"allow_http_login": False}, headers=_csrf(c))
    assert r.status_code == 200, r.text
    plain = TestClient(Peer(app), base_url="http://testserver")   # no lifespan: shares the app
    r = _login(plain)
    assert r.status_code == 403 and r.json()["error"]["code"] == "https_only"
    assert r.json()["error"]["https_url"].startswith("https://testserver:11436/ui/login")
    assert _login(c).status_code == 200                                # the HTTPS side


def test_five_wrong_tries_make_each_next_try_wait(env):
    c = env["c"]
    _admin(env)
    _on(env, allow_http_login=True)
    clock = [1000.0]
    U.store(env["app"]).clock = lambda: clock[0]
    for _ in range(5):
        assert _login(c, pw="nope nope nope").status_code == 401
    r = _login(c)                                      # even the right password waits
    assert r.status_code == 429 and r.headers["Retry-After"]
    clock[0] += 31
    assert _login(c).status_code == 200
    clock[0] += 31          # the address keeps its earlier failures: the next try waits 30 s
    assert _login(c, "nobody", "x" * 12).status_code == 401           # same answer, no hint
    ev = env["svc"].db.query("SELECT message FROM event_log WHERE source='users'")
    msgs = " ".join(e["message"] for e in ev)
    assert "sign-in refused" in msgs and "victor signed in" in msgs and PW not in msgs


def test_tries_at_once_are_counted_before_the_password_check():
    users = U.Users.__new__(U.Users)
    users._tries, users.clock, users._tlock = {}, (lambda: 100.0), threading.Lock()
    keys = ("n:victor", "a:10.0.0.9")
    for _ in range(U.TRY_LIMIT):
        users._begin(keys)                             # five in flight, none finished
    with pytest.raises(U.UserError) as e:
        users._begin(keys)
    assert e.value.code == "try_later"
    users._ok(keys[:1])                                # one succeeded: its name count drops
    assert users._tries["n:victor"][0] == U.TRY_LIMIT - 1
    assert users._tries["a:10.0.0.9"][0] == U.TRY_LIMIT
    users.clock = lambda: 100.0 + U.TRY_FORGET_S + 1   # 15 quiet minutes: counts start again
    users._begin(keys)
    assert users._tries["a:10.0.0.9"][0] == 1
    assert U.Users.name_key("x" * 100000) == "n:?" and U.Users.name_key("victor") == "n:victor"


def test_a_key_sign_in_never_resets_the_address_count(env):
    c = env["c"]
    _admin(env)
    _on(env, allow_http_login=True)
    clock = [5000.0]
    U.store(env["app"]).clock = lambda: clock[0]
    for i in range(4):
        assert _login(c, f"guess{i}", "x" * 12).status_code == 401
    assert c.post("/auth/login", json={"key": CHAT}).status_code == 403   # not admin
    r = _login(c, "guess9", "x" * 12)
    assert r.status_code == 429                                           # still counted
    r = c.post("/auth/login", json={"username": "a" * 50000, "password": "x"})
    assert r.status_code == 413
    # a chunked body has no Content-Length: it is cut off as it streams
    r = c.post("/auth/login", content=iter([b'{"username": "', b"a" * 3000, b"a" * 3000, b'"}']))
    assert r.status_code == 413


def test_only_allowed_addresses_reach_the_router(env):
    c, peer = env["c"], env["peer"]
    _admin(env)
    _on(env, allow_http_login=True)
    peer.addr = "8.8.8.8"
    r = c.get("/health")
    assert r.status_code == 403 and r.json()["error"]["code"] == "address_not_allowed"
    assert c.get("/v1/models").status_code == 403
    for ok in ("10.1.2.3", "127.0.0.1", "::1", "192.168.0.20"):
        peer.addr = ok
        assert c.get("/health").status_code == 200, ok
    assert not U.address_allowed("testclient", env["svc"].config_store.config.users_auth)
    ua = env["svc"].config_store.config.users_auth.model_copy(update={"allowlist": ["10.0.0.0/8"]})
    assert U.address_allowed("10.0.0.5", ua) and not U.address_allowed("192.168.0.7", ua)
    assert U.address_allowed("192.168.0.7", ua, pinned=["192.168.0.7"])   # never locked out
    assert U.address_allowed("::ffff:10.0.0.9", ua)
    # X-Forwarded-For is never believed
    peer.addr = "8.8.8.8"
    assert c.get("/health", headers={"X-Forwarded-For": "192.168.0.5"}).status_code == 403


def test_kept_addresses_can_be_removed_and_are_bounded(env):
    c = env["c"]
    _admin(env)
    _on(env, allow_http_login=True)
    users = U.store(env["app"])
    for i in range(U.MAX_PINS - 1):
        users.pin(f"10.7.0.{i}")
    with pytest.raises(U.UserError):
        users.pin("10.7.1.1")                          # never pushes the first admin out
    assert users.pinned()[0] == "192.168.0.20"
    r = c.post("/admin/api/users/pins/remove", json={"addr": "10.7.0.0"}, headers=H)
    assert r.status_code == 200 and "10.7.0.0" not in r.json()["pinned"]
    assert c.post("/admin/api/users/pins/remove", json={"addr": "1.1.1.1"},
                  headers=H).status_code == 404


def test_the_last_admin_who_can_sign_in_stays(env):
    c = env["c"]
    _admin(env)
    _on(env, allow_http_login=True)
    _login(c)
    h = _csrf(c)
    r = c.post("/admin/api/users", json={"name": "victor", "role": "user"}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "last_admin"
    assert c.post("/admin/api/users/victor/delete", headers=h).status_code == 409
    assert c.post("/admin/api/users", json={"name": "victor", "enabled": False},
                  headers=h).status_code == 409


def test_a_changed_password_or_a_disabled_user_ends_their_sessions(env, app):
    c = env["c"]
    _admin(env)
    _admin(env, "second")
    _on(env, allow_http_login=True)
    other = TestClient(Peer(app), base_url="https://testserver")   # no lifespan: shares the app
    assert _login(other, "second").status_code == 200
    assert other.get("/admin/api/users").status_code == 200
    _login(c)
    sid = [s["id"] for s in c.get("/admin/api/users").json()["sessions"]
           if s["user"] == "second"][0]
    assert c.post(f"/admin/api/users/sessions/{sid}/end", headers=_csrf(c)).json()["ended"] == 1
    assert other.get("/admin/api/users").status_code == 401
    assert _login(other, "second").status_code == 200
    c.post("/admin/api/users", json={"name": "second", "password": "another long pw"},
           headers=_csrf(c))
    assert other.get("/admin/api/users").status_code == 401
    assert _login(other, "second").status_code == 401             # the old password is gone


def test_turning_users_off_ends_every_session(env):
    c = env["c"]
    _admin(env)
    _on(env, allow_http_login=True)
    assert _login(c).status_code == 200
    r = c.post("/admin/api/config/users_auth", json={"enabled": False}, headers=_csrf(c))
    assert r.status_code == 200
    assert env["svc"].db.query("SELECT * FROM ui_sessions") == []
    # a session made before users were last turned on never counts again (one made while
    # users were being turned off, say)
    users = U.store(env["app"])
    clock = [1000.0]
    users.clock = lambda: clock[0]
    old = users._new_session("victor", "admin", "", 12, "password")
    clock[0] = 2000.0
    users.mark_on()
    assert users.session(old["token"]) is None
    assert users.session(users._new_session("victor", "admin", "", 12, "password")["token"])


def test_a_router_started_with_proxy_headers_asks_for_a_restart(env):
    env["app"].state.proxy_headers = True
    _admin(env)
    st = _on(env, allow_http_login=True)
    assert st["restart_needed"] is True and [a["name"] for a in st["admins"]] == ["victor"]
    src = (ROOT / "foundry_router" / "__main__.py").read_text(encoding="utf-8")
    assert "while not tls.started and not t.done():" in src     # running only once bound


def test_an_admin_key_signs_in_and_its_session_lasts_while_the_key_does(env):
    from foundry_router.client_keys import hash_key
    svc = env["svc"]
    _admin(env)
    _on(env, allow_http_login=True)
    c = env["c"]
    assert c.get("/admin/api/users", headers=H).status_code == 200
    assert c.post("/auth/login", json={"key": CHAT}).status_code == 403
    r = c.post("/auth/login", json={"key": KEY})
    assert r.status_code == 200 and r.json()["user"] == "key:ops"
    assert c.get("/admin/api/users").status_code == 200

    def rotate(raw):
        raw["clients"][0]["key_hash"] = hash_key("fnd_admin_key_rotated")
    svc.config_store.save(rotate)
    assert c.get("/admin/api/users").status_code == 401              # the old key's session ended
    # a key limited to some projects keeps that limit in the control center
    assert c.post("/auth/login", json={"key": SCOPED}).status_code == 200
    assert c.get("/control/api/session").json()["projects"] == ["animaluprising"]


def test_the_pages_sign_in_and_send_the_csrf_header():
    html = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "async function tabUsers()" in html and '"Users":          tabUsers,' in html
    assert 'if (c) h["X-Foundry-CSRF"] = c;' in html and "_toLogin();" in html
    assert 'id="ua-signout"' in html and "users/pins/remove" in html and "would_refuse" in html
    for page in ("index.html", "automation.html", "setup.html"):
        src = (ROOT / "foundry_router" / "ui" / "static" / page).read_text(encoding="utf-8")
        assert 'location.protocol === "https:" ? /(?:^|;\\s*)__Host-fr_csrf=' in src \
            and "/ui/login?next=" in src, page
    login = (ROOT / "foundry_router" / "ui" / "static" / "login.html").read_text(encoding="utf-8")
    assert '/^\\/ui(\\/|$|\\?|#)/.test(n) && !n.startsWith("//")' in login
    assert 'localStorage.removeItem("foundryAdminKey")' in login


def test_the_login_page_is_served(env):
    r = env["c"].get("/ui/login")
    assert r.status_code == 200 and "Sign in to Foundry" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_the_server_believes_no_forwarding_header_while_users_are_on():
    src = (ROOT / "foundry_router" / "__main__.py").read_text(encoding="utf-8")
    assert src.count("proxy_headers=proxy") == 4
    from foundry_router.admin_origin import protected
    assert protected("/auth/login")


def test_the_api_map_is_for_admins_while_users_are_on(env):
    """v0.181.316: /openapi.json lists every admin route. Open while users are off (as
    before); with users on it needs an admin key or an admin's session."""
    c = env["c"]
    assert c.get("/openapi.json").status_code == 200
    _admin(env)
    env["app"].state.tls = True
    _on(env)
    anon = TestClient(env["peer"], base_url="https://testserver")
    assert anon.get("/openapi.json").status_code == 401
    assert anon.get("/openapi.json", headers={"Authorization": "Bearer " + CHAT}).status_code == 403
    assert anon.get("/openapi.json", headers=H).status_code == 200
    assert _login(anon).status_code == 200
    assert anon.get("/openapi.json").status_code == 200
