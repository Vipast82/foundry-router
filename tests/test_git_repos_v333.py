"""v0.181.333: repos, deploy keys and mirrors on the LAN git server (git_repos.py; Roblox game
factory plan 12.2, 12.3; D34, D36, D37).

The New Roblox game page makes the game's repo on an enrolled server with a write deploy key
(its private half in the game's secret group), and undoes it when a later step refuses; the
game's owner ticks a GitHub push mirror; an admin sets up push and pull mirrors of any game; the
hourly check alerts on a mirror a day behind or failing. The server is a fake Forgejo API behind
git_servers.call (pinned HTTPS itself is tested in test_git_servers_v332)."""

from __future__ import annotations

import datetime
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foundry_router import git_repos as GR
from foundry_router import git_servers as GS

ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse battery"
PASS = "correct horse battery staple"
KEY = "fnd_admin_key_123456"
OPKEY = "fnd_plain_operator_123456"
H = {"Authorization": "Bearer " + KEY}
HOST_KEY = "ssh-ed25519 " + "A" * 68
GH_TOKEN = "github_pat_" + "x" * 40


class Peer:
    def __init__(self, app, addr="192.168.0.20"):
        self.app, self.addr = app, addr

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            scope = {**scope, "client": (self.addr, 50123)}
        await self.app(scope, receive, send)


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()


class FakeForgejo:
    def __init__(self):
        self.users = {"victor", "son"}
        self.repos: dict = {}
        self.calls: list = []
        self.fail: dict = {}

    def __call__(self, url, fp, method, path, token="", body=None, timeout=15.0):
        self.calls.append((method, path, body))
        assert token == "t" * 40, "every call carries the stored admin token"
        assert fp == "AB" * 32 and url == "https://192.168.0.60:3000"
        for (m, p), st in self.fail.items():
            if m == method and path.endswith(p):
                return st, {"message": "refused"}
        parts = path.split("/")
        if method == "GET" and path.startswith("/api/v1/users/"):
            return (200, {"login": parts[4]}) if parts[4] in self.users else (404, {})
        if method == "POST" and path.startswith("/api/v1/admin/users/") and path.endswith("/repos"):
            o, r = parts[5], body["name"]
            if (o, r) in self.repos:
                return 409, {"message": "exists"}
            self.repos[(o, r)] = {"keys": [], "push_mirrors": [], "mirror": False,
                                  "private": body["private"]}
            return 201, {"full_name": f"{o}/{r}"}
        if path.startswith("/api/v1/repos/") and len(parts) >= 6:
            o, r = parts[4], parts[5]
            rp = self.repos.get((o, r))
            if method == "DELETE" and len(parts) == 6:
                return (204, None) if self.repos.pop((o, r), None) else (404, {})
            if rp is None:
                return 404, {}
            if method == "GET" and len(parts) == 6:
                return 200, {"mirror": rp["mirror"], "mirror_updated": rp.get("mirror_updated", "")}
            if parts[6] == "keys" and method == "POST":
                rp["keys"].append(body)
                return 201, {"id": 1}
            if parts[6] == "push_mirrors":
                if method == "POST":
                    rp["push_mirrors"].append({**body, "remote_name": f"remote_mirror_{len(rp['push_mirrors'])}",
                                               "last_update": "", "last_error": ""})
                    return 200, {}
                if method == "GET":
                    return 200, [{k: v for k, v in pm.items() if k != "remote_password"}
                                 for pm in rp["push_mirrors"]]
                if method == "DELETE":
                    rp["push_mirrors"] = [pm for pm in rp["push_mirrors"]
                                          if pm["remote_name"] != parts[7]]
                    return 204, None
        if method == "POST" and path == "/api/v1/repos/migrate":
            k = (body["repo_owner"], body["repo_name"])
            if k in self.repos:
                return 409, {}
            self.repos[k] = {"keys": [], "push_mirrors": [], "mirror": True, "migrate": body,
                             "mirror_updated": ""}
            return 201, {}
        return 404, {"message": f"no fake for {method} {path}"}


@pytest.fixture()
def env(app, monkeypatch):
    from foundry_router import owners as O
    from foundry_router.client_keys import hash_key
    svc = app.state.services
    svc.config_store.save(lambda raw: raw.update(clients=[
        {"name": "ops", "key_hash": hash_key(KEY), "scopes": ["admin"]},
        {"name": "watcher", "key_hash": hash_key(OPKEY), "scopes": ["operator"]}]))
    O.clear_cache()
    peer = Peer(app)
    fake = FakeForgejo()
    with TestClient(peer, base_url="https://testserver") as c:
        for name, role in (("victor", "admin"), ("son", "user")):
            assert c.post("/admin/api/users", json={"name": name, "role": role,
                                                    "password": PW}, headers=H).status_code == 200
        app.state.tls = {"fingerprint": "", "port": 11443}   # a listener, as __main__ sets it
        assert c.post("/admin/api/config/users_auth", json={"enabled": True},
                      headers=H).status_code == 200
        assert c.post("/admin/api/secrets/init", json={"passphrase": PASS},
                      headers=H).status_code == 200
        code = c.post("/admin/api/git-servers", json={"name": "git-lan"},
                      headers=H).json()["code"]
        monkeypatch.setattr(GS, "probe", lambda *a: {"forgejo": "13.0.1", "admin": "victor"})
        r = c.post(GS.ENROLL_PATH, json={
            "code": code, "hostname": "foundry-git", "url": "https://192.168.0.60:3000",
            "ssh_port": 2222, "host_keys": [HOST_KEY + " foundry-git"], "tls_fingerprint": "AB" * 32,
            "admin_user": "victor", "admin_token": "t" * 40})
        assert r.status_code == 200, r.text
        monkeypatch.setattr(GS, "call", fake)
        yield {"c": c, "peer": peer, "svc": svc, "app": app, "fake": fake}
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


def game(pid, **kw):
    n = sum(map(ord, pid)) * 1000
    return {"id": pid, "name": pid, "repo": "", "studio_sync": "mcp_push", "client": "opencode",
            "test_place_id": n + 1, "test_universe_id": n + 2, "live_place_id": n + 3,
            "git_server": "git-lan", **kw}


def _draft_ws(env, pid):
    return env["svc"].automation.draft(pid)["doc"]["settings"]["workspace"]


# ----------------------------------------------------------------------------- D36

def test_a_user_makes_a_game_with_its_repo_on_the_lan_server(env):
    c, h = _user(env)
    info = c.get("/control/api/newgame", headers=h).json()
    assert info["git_servers"] == [{"name": "git-lan"}]      # never the admin's name
    r = c.post("/control/api/newgame", json=game("sonsgame"), headers=h)
    assert r.status_code == 200, r.text
    out = r.json()
    url = "ssh://git@192.168.0.60:2222/son/sonsgame.git"
    assert out["git"]["clone_url"] == url and url in out["seed_command"]
    rp = env["fake"].repos[("son", "sonsgame")]
    assert rp["private"] is True and rp["keys"][0]["read_only"] is False
    pub = rp["keys"][0]["key"]
    assert pub.startswith("ssh-ed25519 ") and pub.endswith(" foundry-sonsgame")
    got = env["svc"].secret_store.bundle(["sonsgame"], [GR.DEPLOY_KEY_SECRET])
    assert got[0]["value"].startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert got[0]["value"] not in r.text
    ws = _draft_ws(env, "sonsgame")
    assert ws["git_hosting"] == "lan" and ws["git_provider"] == "forgejo"
    assert ws["clone_url"] == url and ws["repo_key_secret"] == GR.DEPLOY_KEY_SECRET
    assert ws["ssh_host_key"] == ["[192.168.0.60]:2222 " + HOST_KEY]
    assert ws["web_url"] == "https://192.168.0.60:3000/son/sonsgame" and ws["push_chunk_mb"] == 0
    rows = c.get("/control/api/newgame", headers=h).json()["games"]
    assert rows[0]["git"] == {"server": "git-lan", "owner": "son", "repo": "sonsgame"}


def test_a_user_repo_is_always_under_their_own_forgejo_user(env):
    c, h = _user(env)
    r = c.post("/control/api/newgame", json=game("sonsgame", git_owner="victor"), headers=h)
    assert r.status_code == 403
    assert env["fake"].repos == {} and not GR.repos(env["svc"])


def test_an_admin_may_choose_the_forgejo_owner_and_name(env):
    c, h = _key(env)
    r = c.post("/control/api/newgame", json=game("adminsgame", git_owner="son",
                                                 git_repo="Admins-Game", owner="son"), headers=h)
    assert r.status_code == 200, r.text
    assert ("son", "Admins-Game") in env["fake"].repos


def test_no_forgejo_user_and_an_existing_repo_are_refused(env):
    c, h = _key(env)
    r = c.post("/control/api/newgame", json=game("g1", git_owner="nobody"), headers=h)
    assert r.status_code == 400 and r.json()["code"] == "no_user"
    env["fake"].repos[("victor", "g2")] = {"keys": [], "push_mirrors": [], "mirror": False}
    r = c.post("/control/api/newgame", json=game("g2"), headers=h)
    assert r.status_code == 409 and r.json()["code"] == "exists"
    assert env["fake"].repos[("victor", "g2")]["keys"] == []       # never taken over
    assert not env["svc"].secret_store.bundle(["g2"])


def test_a_later_refusal_takes_the_repo_and_key_away(env, monkeypatch):
    c, h = _key(env)
    st = env["svc"].automation
    monkeypatch.setattr(st, "_hard_refusals", lambda *a: [{"path": "x", "message": "no"}])
    r = c.post("/control/api/newgame", json=game("g3"), headers=h)
    assert r.status_code == 400
    assert ("victor", "g3") not in env["fake"].repos
    assert ("DELETE", "/api/v1/repos/victor/g3", None) in env["fake"].calls
    assert not env["svc"].secret_store.bundle(["g3"]) and not GR.repos(env["svc"])


def test_a_taken_id_inside_the_lock_takes_the_repo_away(env, monkeypatch):
    from foundry_router import new_game as N
    c, h = _key(env)
    calls = {"n": 0}
    real = N.taken

    def taken_second_time(svc, pid, ours=None):
        calls["n"] += 1
        return "taken meanwhile" if calls["n"] > 1 else real(svc, pid, ours=ours)
    monkeypatch.setattr(N, "taken", taken_second_time)
    r = c.post("/control/api/newgame", json=game("g4"), headers=h)
    assert r.status_code == 409
    assert ("victor", "g4") not in env["fake"].repos and not env["svc"].secret_store.bundle(["g4"])


def test_a_refused_deploy_key_takes_the_repo_away(env):
    c, h = _key(env)
    env["fake"].fail[("POST", "/keys")] = 422
    r = c.post("/control/api/newgame", json=game("g5"), headers=h)
    assert r.status_code == 502
    assert ("victor", "g5") not in env["fake"].repos and not env["svc"].secret_store.bundle(["g5"])


def test_a_locked_store_refuses_before_any_call(env):
    c, h = _key(env)
    env["svc"].secret_store.lock()
    r = c.post("/control/api/newgame", json=game("g6"), headers=h)
    assert r.status_code == 503 and env["fake"].calls == []


def test_a_url_and_a_lan_server_together_are_refused(env):
    c, h = _key(env)
    r = c.post("/control/api/newgame", json=game("g7", repo="https://github.com/a/b.git"),
               headers=h)
    assert r.status_code == 400 and env["fake"].calls == []
    r = c.post("/control/api/newgame", json=game("g8", git_repo="bad name"), headers=h)
    assert r.status_code == 400


def test_an_existing_deploy_key_secret_is_never_overwritten(env):
    st = env["svc"].secret_store
    st.define("g9", GR.DEPLOY_KEY_SECRET, "", "")
    st.set_value("g9", GR.DEPLOY_KEY_SECRET, "keep me", "test")
    c, h = _key(env)
    r = c.post("/control/api/newgame", json=game("g9"), headers=h)
    assert r.status_code == 409 and env["fake"].calls == []
    assert st.bundle(["g9"])[0]["value"] == "keep me"


def test_the_deploy_key_is_a_real_ed25519_pair():
    priv, pub = GR.new_deploy_key("foundry-x")
    from cryptography.hazmat.primitives import serialization as S
    k = S.load_ssh_private_key(priv.encode(), None)
    assert k.public_key().public_bytes(S.Encoding.OpenSSH, S.PublicFormat.OpenSSH).decode() \
        == pub.rsplit(" ", 1)[0]


# ----------------------------------------------------------------------------- D34, D37

def _known(env, *pids):
    for p in pids:
        env["svc"].automation.draft(p, "test")


def _token(env, project, name="GITHUB_MIRROR_TOKEN"):
    st = env["svc"].secret_store
    st.define(project, name, "", "")
    st.set_value(project, name, GH_TOKEN, "test")


def test_the_owner_ticks_a_github_push_mirror(env):
    c, h = _user(env)
    assert c.post("/control/api/newgame", json=game("sonsgame"), headers=h).status_code == 200
    body = {"remote_url": "https://github.com/son/SonsGame.git", "token_secret": "GITHUB_MIRROR_TOKEN"}
    r = c.post("/control/api/newgame/sonsgame/mirror", json=body, headers=h)
    assert r.status_code == 400 and r.json()["code"] == "no_secret"
    _token(env, "sonsgame")
    r = c.post("/control/api/newgame/sonsgame/mirror", json=body, headers=h)
    assert r.status_code == 200, r.text
    pm = env["fake"].repos[("son", "sonsgame")]["push_mirrors"][0]
    assert pm["remote_address"] == body["remote_url"] and pm["remote_password"] == GH_TOKEN
    assert pm["sync_on_commit"] is True
    assert GH_TOKEN not in r.text
    assert r.json()["mirror"]["settings_written"] is True
    ws = _draft_ws(env, "sonsgame")
    assert ws["git_hosting"] == "both" and ws["git_primary"] == "lan"
    assert ws["mirror_url"] == body["remote_url"] and ws["mirror_key_secret"] == "GITHUB_MIRROR_TOKEN"
    assert ws["mirror_web_url"] == "https://github.com/son/SonsGame"
    assert ws["clone_url"] == "ssh://git@192.168.0.60:2222/son/sonsgame.git"
    assert c.post("/control/api/newgame/sonsgame/mirror", json=body, headers=h).status_code == 409
    body2 = {**body, "remote_url": "https://github.com/son/Other.git"}
    assert c.post("/control/api/newgame/sonsgame/mirror", json=body2, headers=h).status_code == 409
    rows = c.get("/control/api/newgame", headers=h).json()["games"]
    assert rows[0]["mirrors"][0]["kind"] == "push"


def test_only_the_owner_or_an_admin_sets_up_a_games_mirror(env):
    c, h = _key(env)
    assert c.post("/control/api/newgame", json=game("adm", owner="victor"),
                  headers=h).status_code == 200
    _token(env, "adm")
    cs, hs = _user(env)
    body = {"remote_url": "https://github.com/v/adm.git", "token_secret": "GITHUB_MIRROR_TOKEN"}
    assert cs.post("/control/api/newgame/adm/mirror", json=body, headers=hs).status_code == 403
    co, ho = _key(env, OPKEY)
    assert co.post("/control/api/newgame/adm/mirror", json=body, headers=ho).status_code == 403
    assert env["fake"].repos[("victor", "adm")]["push_mirrors"] == []


@pytest.mark.parametrize("url", [
    "https://192.168.0.5/x.git", "https://user:pw@github.com/a/b.git", "http://github.com/a/b.git",
    "https://git.lan/a/b.git", "https://github.com/a/../../b.git", "ssh://git@github.com/a/b.git",
    "https://github.com./a/b.git", "https://2130706433/a.git", "https://truenas/a.git",
    "https://localhost/a.git", "https://github.com:8443/a/b.git", "https://evil.example/a.git",
    "https://github.com.evil.example/a.git", "https://notgithub.com/a.git",
    "https://github.com/a%2e%2e/b.git", "https://[::1]/a.git"])
def test_a_mirror_goes_only_to_a_mirror_host(env, url):
    with pytest.raises(GS.GitServerError):
        GR.check_remote(env["svc"], url)


def test_mirror_hosts_is_a_setting_with_its_own_checks(env):
    c = env["c"]
    assert GR.check_remote(env["svc"], "https://api.github.com/a/b.git")
    r = c.post("/admin/api/config/git_servers", json={"mirror_hosts": ["codeberg.org"],
                                                       "mirror_lag_hours": 48}, headers=H)
    assert r.status_code == 200, r.text
    assert env["svc"].config_store.config.git_servers.mirror_lag_hours == 48
    with pytest.raises(GS.GitServerError):
        GR.check_remote(env["svc"], "https://github.com/a/b.git")
    for bad in (["nas.lan"], ["192.168.0.5"], ["localhost"], ["x.nip.io"], ["truenas"],
                ["nip.io"], ["sslip.io"], ["home.arpa"], ["*.github.com"], ["lvh.me"]):
        assert c.post("/admin/api/config/git_servers", json={"mirror_hosts": bad},
                      headers=H).status_code == 400
    assert c.post("/admin/api/config/git_servers", json={
        "mirror_hosts": ["github.com", "codeberg.org", "gitlab.com"], "mirror_lag_hours": 24},
        headers=H).status_code == 200
    assert "git_servers" not in env["svc"].config_store.raw       # defaults are not written


def test_the_page_reads_back_what_it_saved(env):
    c = env["c"]
    assert c.post("/admin/api/config/git_servers", json={
        "mirror_hosts": ["codeberg.org"], "mirror_lag_hours": 12}, headers=H).status_code == 200
    st = c.get("/admin/api/git-servers", headers=H).json()["settings"]
    assert st["mirror_hosts"] == ["codeberg.org"] and st["mirror_lag_hours"] == 12
    ix = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "st.mirror_hosts" in ix and "st.mirror_lag_hours" in ix


@pytest.mark.parametrize("project,secret", [
    ("router-only", "GIT_GIT_LAN_ADMIN_TOKEN"), ("shared", "GITHUB_MIRROR_TOKEN"),
    ("lane-x", "GITHUB_MIRROR_TOKEN"), ("nosuchgame", "GITHUB_MIRROR_TOKEN"),
    ("realgame", "GIT_DEPLOY_KEY"), ("realgame", "ROBLOX_OPEN_CLOUD_KEY"),
    ("realgame", "MIRROR_TOKEN_X")])
def test_a_mirror_can_never_hand_out_another_secret(env, project, secret):
    _known(env, "realgame")
    st = env["svc"].secret_store
    for g in ("shared", "realgame"):
        st.define(g, secret if g == "realgame" else "GITHUB_MIRROR_TOKEN", "", "")
    r = env["c"].post("/admin/api/git-servers/git-lan/mirrors", json={
        "project": project, "kind": "pull", "owner": "victor", "repo": "x",
        "remote_url": "https://github.com/a/b.git", "token_secret": secret}, headers=H)
    assert r.status_code == 400, r.text
    assert not any(m == "POST" and p == "/api/v1/repos/migrate" for m, p, _b in env["fake"].calls)


def test_the_mirror_token_read_is_recorded_as_a_pull(env):
    _known(env, "au")
    _token(env, "au")
    GR.add_mirror(env["svc"], "git-lan", "au", "pull", "victor", "AU",
                  "https://github.com/Vipast82/AnimalUprising.git", "GITHUB_MIRROR_TOKEN", "test")
    p = env["svc"].secret_store.pulls(limit=1, project="au")[0]
    assert p["client"] == "router" and "git mirror" in str(p.get("detail"))


def test_an_admin_sets_up_a_pull_mirror_of_a_github_game(env):
    c = env["c"]
    _known(env, "animaluprising")
    body = {"project": "animaluprising", "kind": "pull", "owner": "victor",
            "repo": "AnimalUprising", "remote_url": "https://github.com/Vipast82/AnimalUprising.git",
            "token_secret": ""}
    r = c.post("/admin/api/git-servers/git-lan/mirrors", json=body, headers=H)
    assert r.status_code == 200, r.text
    mg = env["fake"].repos[("victor", "AnimalUprising")]["migrate"]
    assert mg["mirror"] is True and mg["private"] is True and "auth_password" not in mg
    m = r.json()["mirror"]
    assert m["settings_written"] is False          # not a game made here: never a draft
    assert m["settings"]["git_primary"] == "github"
    assert m["settings"]["mirror_url"] == "ssh://git@192.168.0.60:2222/victor/AnimalUprising.git"
    lst = c.get("/admin/api/git-servers", headers=H).json()["mirrors"]
    assert lst[0]["kind"] == "pull" and lst[0]["project"] == "animaluprising"
    # a push mirror needs a token
    body2 = {**body, "kind": "push", "remote_url": "https://github.com/Vipast82/Other.git"}
    assert c.post("/admin/api/git-servers/git-lan/mirrors", json=body2,
                  headers=H).status_code == 400


def test_the_hourly_check_alerts_on_a_failing_or_late_mirror(env):
    svc = env["svc"]
    _known(env, "pm")
    _token(env, "pm")
    env["fake"].repos[("victor", "pm")] = {"keys": [], "push_mirrors": [], "mirror": False}
    m = GR.add_mirror(svc, "git-lan", "pm", "push", "victor", "pm",
                      "https://github.com/v/pm.git", "GITHUB_MIRROR_TOKEN", "test")
    key = f"git_mirror:pm:push:{m['id']}"
    now = time.time()
    pm = env["fake"].repos[("victor", "pm")]["push_mirrors"][0]
    pm["last_update"] = _iso(now - 3600)
    assert GR.check_mirrors(svc, now) == 0
    pm["last_update"] = _iso(now - 30 * 3600)
    assert GR.check_mirrors(svc, now) == 1
    a = svc.db.query_one("SELECT * FROM cc_alerts WHERE dedupe_key=?", (key,))
    assert a["status"] == "new" and "30 h behind" in a["detail"] and a["kind"] == "git_server"
    pm["last_update"], pm["last_error"] = _iso(now - 60), "authentication failed"
    assert GR.check_mirrors(svc, now) == 1
    a = svc.db.query_one("SELECT * FROM cc_alerts WHERE dedupe_key=?", (key,))
    assert "authentication failed" in a["detail"]
    pm["last_error"] = ""
    assert GR.check_mirrors(svc, now) == 0
    assert svc.db.query_one("SELECT status FROM cc_alerts WHERE dedupe_key=?",
                            (key,))["status"] == "resolved"
    # gone from the repo
    env["fake"].repos[("victor", "pm")]["push_mirrors"] = []
    assert GR.check_mirrors(svc, now) == 1


def test_a_pull_mirror_reads_mirror_updated(env):
    svc = env["svc"]
    _known(env, "au")
    GR.add_mirror(svc, "git-lan", "au", "pull", "victor", "AU",
                  "https://github.com/Vipast82/AnimalUprising.git", "", "test")
    now = time.time()
    env["fake"].repos[("victor", "AU")]["mirror_updated"] = _iso(now - 600)
    assert GR.check_mirrors(svc, now) == 0
    assert GR.mirrors(svc, "au")[0]["last_sync_ts"] == pytest.approx(now - 600, abs=2)
    env["fake"].repos[("victor", "AU")]["mirror_updated"] = _iso(now - 2 * 86400)
    assert GR.check_mirrors(svc, now) == 1


def test_stopping_a_push_mirror_takes_it_off_the_repo(env):
    svc = env["svc"]
    _known(env, "pm2")
    _token(env, "pm2")
    env["fake"].repos[("victor", "pm2")] = {"keys": [], "push_mirrors": [], "mirror": False}
    m = GR.add_mirror(svc, "git-lan", "pm2", "push", "victor", "pm2",
                      "https://github.com/v/pm2.git", "GITHUB_MIRROR_TOKEN", "test")
    r = env["c"].delete(f"/admin/api/git-servers/mirrors/{m['id']}", headers=H)
    assert r.status_code == 200 and r.json()["note"] == ""
    assert env["fake"].repos[("victor", "pm2")]["push_mirrors"] == []
    assert GR.mirrors(svc) == []


def test_a_deployed_games_draft_is_never_changed(env, monkeypatch):
    c, h = _user(env)
    assert c.post("/control/api/newgame", json=game("sonsgame"), headers=h).status_code == 200
    st = env["svc"].automation
    real = st._latest
    monkeypatch.setattr(st, "_latest", lambda p: {"rev": 3, "doc": {}, "ts": 1.0, "actor": "victor"} if p == "sonsgame"
                        else real(p))
    _token(env, "sonsgame")
    r = c.post("/control/api/newgame/sonsgame/mirror", json={
        "remote_url": "https://github.com/son/S.git", "token_secret": "GITHUB_MIRROR_TOKEN"},
        headers=h)
    assert r.status_code == 200 and r.json()["mirror"]["settings_written"] is False
    assert _draft_ws(env, "sonsgame")["git_hosting"] == "lan"


def test_fleet_shows_each_projects_mirror(env):
    svc = env["svc"]
    _known(env, "au")
    GR.add_mirror(svc, "git-lan", "au", "pull", "victor", "AU",
                  "https://github.com/Vipast82/AnimalUprising.git", "", "test")
    from foundry_router import fleet
    env["fake"].repos[("victor", "AU")]["mirror_updated"] = _iso(time.time() - 3 * 86400)
    GR.check_mirrors(svc)
    d = fleet.build(svc)
    assert any(w["kind"] == "git_mirror" and "au" in w["text"] for w in d["warnings"])


def test_removing_the_game_keeps_its_repo_and_says_so(env):
    c, h = _user(env)
    assert c.post("/control/api/newgame", json=game("sonsgame"), headers=h).status_code == 200
    r = c.delete("/control/api/newgame/sonsgame", headers=h)
    assert r.status_code == 200 and "son/sonsgame on git-lan stays" in r.json()["kept"][0]
    assert ("son", "sonsgame") in env["fake"].repos
    assert env["svc"].secret_store.bundle(["sonsgame"], [GR.DEPLOY_KEY_SECRET])
    r = c.post("/control/api/newgame", json=game("sonsgame"), headers=h)
    assert r.status_code == 409 and len(env["fake"].repos) == 1


def test_the_owner_stops_their_mirror_and_nobody_elses(env):
    c, h = _user(env)
    assert c.post("/control/api/newgame", json=game("sonsgame"), headers=h).status_code == 200
    _token(env, "sonsgame")
    m = c.post("/control/api/newgame/sonsgame/mirror", json={
        "remote_url": "https://github.com/son/S.git", "token_secret": "GITHUB_MIRROR_TOKEN"},
        headers=h).json()["mirror"]
    _known(env, "other")
    _token(env, "other")
    env["fake"].repos[("victor", "other")] = {"keys": [], "push_mirrors": [], "mirror": False}
    om = GR.add_mirror(env["svc"], "git-lan", "other", "push", "victor", "other",
                       "https://github.com/v/o.git", "GITHUB_MIRROR_TOKEN", "test")
    assert c.delete(f"/control/api/newgame/sonsgame/mirror/{om['id']}",
                    headers=h).status_code == 404
    assert c.delete(f"/control/api/newgame/other/mirror/{om['id']}", headers=h).status_code == 403
    r = c.delete(f"/control/api/newgame/sonsgame/mirror/{m['id']}", headers=h)
    assert r.status_code == 200
    assert env["fake"].repos[("son", "sonsgame")]["push_mirrors"] == []


def test_a_push_mirror_the_server_cannot_list_is_never_dropped(env):
    svc = env["svc"]
    _known(env, "pm3")
    _token(env, "pm3")
    env["fake"].repos[("victor", "pm3")] = {"keys": [], "push_mirrors": [], "mirror": False}
    m = GR.add_mirror(svc, "git-lan", "pm3", "push", "victor", "pm3",
                      "https://github.com/v/pm3.git", "GITHUB_MIRROR_TOKEN", "test")
    env["fake"].fail[("GET", "/push_mirrors")] = 500
    r = env["c"].delete(f"/admin/api/git-servers/mirrors/{m['id']}", headers=H)
    assert r.status_code == 502 and len(GR.mirrors(svc)) == 1


def test_a_locked_store_or_offline_server_never_marks_mirrors_failed(env, monkeypatch):
    svc = env["svc"]
    _known(env, "au")
    GR.add_mirror(svc, "git-lan", "au", "pull", "victor", "AU",
                  "https://github.com/Vipast82/AnimalUprising.git", "", "test")
    svc.secret_store.lock()
    assert GR.check_mirrors(svc, time.time() + 3 * 86400) == 0
    assert GR.mirrors(svc)[0]["last_error"] == ""
    assert svc.db.query_one("SELECT COUNT(*) AS n FROM cc_alerts WHERE dedupe_key LIKE "
                            "'git_mirror:%'")["n"] == 0


def test_an_error_text_that_changes_never_raises_the_alert_again(env):
    svc = env["svc"]
    _known(env, "pm4")
    _token(env, "pm4")
    env["fake"].repos[("victor", "pm4")] = {"keys": [], "push_mirrors": [], "mirror": False}
    GR.add_mirror(svc, "git-lan", "pm4", "push", "victor", "pm4",
                  "https://github.com/v/pm4.git", "GITHUB_MIRROR_TOKEN", "test")
    pm = env["fake"].repos[("victor", "pm4")]["push_mirrors"][0]
    now = time.time()
    pm["last_update"], pm["last_error"] = _iso(now), "push failed at /tmp/abc123def"
    GR.check_mirrors(svc, now)
    a1 = svc.db.query_one("SELECT * FROM cc_alerts WHERE dedupe_key LIKE 'git_mirror:pm4:%'")
    pm["last_error"] = "push failed at /tmp/fff999eee"
    GR.check_mirrors(svc, now + 3600)
    rows = svc.db.query("SELECT * FROM cc_alerts WHERE dedupe_key LIKE 'git_mirror:pm4:%'")
    assert a1 and len(rows) == 1 and rows[0]["status"] == "new"
    assert rows[0]["alert_id"] == a1["alert_id"]                   # the same alert, not a new one


def test_removing_a_git_server_forgets_its_mirrors(env):
    svc = env["svc"]
    _known(env, "au")
    GR.add_mirror(svc, "git-lan", "au", "pull", "victor", "AU",
                  "https://github.com/Vipast82/AnimalUprising.git", "", "test")
    assert env["c"].delete("/admin/api/git-servers/git-lan", headers=H).status_code == 200
    assert GR.mirrors(svc) == []


def test_a_slow_pull_mirror_is_adopted_when_the_server_made_it(env, monkeypatch):
    svc = env["svc"]
    _known(env, "au")
    fake = env["fake"]
    real = fake.__call__

    def slow(url, fp, method, path, token="", body=None, timeout=15.0):
        if path == "/api/v1/repos/migrate":
            assert timeout >= 600
            real(url, fp, method, path, token, body, timeout)
            fake.repos[("victor", "AU")]["original_url"] = body["clone_addr"]
            raise TimeoutError("timed out")
        if method == "GET" and path == "/api/v1/repos/victor/AU":
            return 200, {"mirror": True, "original_url":
                         fake.repos[("victor", "AU")]["original_url"]}
        return real(url, fp, method, path, token, body, timeout)
    monkeypatch.setattr(GS, "call", slow)
    m = GR.add_mirror(svc, "git-lan", "au", "pull", "victor", "AU",
                      "https://github.com/Vipast82/AnimalUprising.git", "", "test")
    assert m["kind"] == "pull" and len(GR.mirrors(svc)) == 1


def test_two_makes_of_one_id_never_share_a_repo(env):
    from foundry_router import new_game as N
    with N._reserve("racegame"):
        c, h = _key(env)
        r = c.post("/control/api/newgame", json=game("racegame"), headers=h)
        assert r.status_code == 409 and env["fake"].repos == {}


@pytest.mark.parametrize("v,ok", [("2026-12-15T10:00:00Z", True), ("2026-12-15T10:00:00+01:00", True),
                                  ("Tue, 15 Dec 2026 10:00:00 +0000", True), ("", False),
                                  ("0001-01-01T00:00:00Z", False), ("nonsense", False)])
def test_forgejo_times_both_formats(v, ok):
    assert (GR._ts(v) is not None) is ok


def test_the_chat_never_reaches_an_encoded_admin_path():
    from foundry_router import chat_router_tools as C
    assert C._admin_path_problem("/admin/api/git%2Dservers/x/mirrors", "POST")
    assert C._admin_path_problem("/admin/api/git-servers\\x", "POST")
    for p in ("/admin/api/./git-servers/x/mirrors", "/admin/api//git-servers/x",
              "/admin/api/git-servers/.", "/admin/api/./code-checks"):
        assert C._admin_path_problem(p, "POST"), p
    assert not C._admin_path_problem("/admin/api/config/routing", "GET")


def test_the_installer_limits_mirror_hosts_on_the_server():
    s = (ROOT / "install" / "git-server.sh").read_text(encoding="utf-8")
    assert "[migrations]" in s and "ALLOW_LOCALNETWORKS = false" in s
    assert "ALLOWED_DOMAINS = $md" in s and "--mirror-domains" in s


def test_a_reused_id_never_gets_an_old_games_repo(env):
    from foundry_router import new_game as N
    c, h = _user(env)
    assert c.post("/control/api/newgame", json=game("foo"), headers=h).status_code == 200
    assert c.delete("/control/api/newgame/foo", headers=h).status_code == 200
    svc = env["svc"]
    svc.secret_store.delete("foo", GR.DEPLOY_KEY_SECRET)          # as the kept note says
    # the removed game's audit rows keep its id taken; the repo record is a second guard,
    # checked here on its own (no audit rows: a record from an older router, say)
    svc.db.execute("DELETE FROM automation_audit WHERE project='foo'")
    why = N.taken(svc, "foo")
    assert "repo was made for a game named foo" in why and "forget" in why
    assert N.taken(svc, "foo", ours={"server": "git-lan", "owner": "son", "repo": "foo"}) == ""
    r = env["c"].delete("/admin/api/git-servers/repos/foo", headers=H)
    assert r.status_code == 200 and "stays on git-lan" in r.json()["note"]
    assert N.taken(svc, "foo") == ""
    ca, ha = _key(env)
    plain = {**game("foo"), "git_server": "", "repo": "https://github.com/bob/foo.git"}
    assert ca.post("/control/api/newgame", json=plain, headers=ha).status_code == 200
    _token(env, "foo")
    r = ca.post("/control/api/newgame/foo/mirror", json={
        "remote_url": "https://github.com/bob/x.git", "token_secret": "GITHUB_MIRROR_TOKEN"},
        headers=ha)
    assert r.status_code == 400 and env["fake"].repos[("son", "foo")]["push_mirrors"] == []


def test_an_old_repo_record_never_serves_a_newer_game(env):
    c, h = _user(env)
    assert c.post("/control/api/newgame", json=game("sonsgame"), headers=h).status_code == 200
    env["svc"].db.execute("UPDATE git_repos SET created_ts=created_ts-86400 WHERE "
                          "project='sonsgame'")
    _token(env, "sonsgame")
    r = c.post("/control/api/newgame/sonsgame/mirror", json={
        "remote_url": "https://github.com/son/S.git", "token_secret": "GITHUB_MIRROR_TOKEN"},
        headers=h)
    assert r.status_code == 409 and env["fake"].repos[("son", "sonsgame")]["push_mirrors"] == []


def test_forget_waits_for_the_mirrors(env):
    c, h = _user(env)
    assert c.post("/control/api/newgame", json=game("sonsgame"), headers=h).status_code == 200
    _token(env, "sonsgame")
    assert c.post("/control/api/newgame/sonsgame/mirror", json={
        "remote_url": "https://github.com/son/S.git", "token_secret": "GITHUB_MIRROR_TOKEN"},
        headers=h).status_code == 200
    assert env["c"].delete("/admin/api/git-servers/repos/sonsgame",
                           headers=H).status_code == 409


def test_a_failed_write_after_the_draft_leaves_nothing(env, monkeypatch):
    from foundry_router import owners as O
    c, h = _user(env)

    real_set = O._set_owner

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(O, "_set_owner", boom)
    with pytest.raises(RuntimeError):
        c.post("/control/api/newgame", json=game("halfgame"), headers=h)
    svc = env["svc"]
    assert not svc.db.query_one("SELECT 1 AS x FROM automation_drafts WHERE project='halfgame'")
    assert not svc.db.query_one("SELECT 1 AS x FROM new_games WHERE project='halfgame'")
    assert ("son", "halfgame") not in env["fake"].repos and not GR.repos(svc)
    monkeypatch.setattr(O, "_set_owner", real_set)
    from foundry_router import new_game as N
    assert "halfgame" not in N._RESERVING                       # the id is free again
    # the draft's audit rows are kept (audit is never deleted), so the id stays taken, as
    # after Remove; the reservation is gone and another id works
    r = c.post("/control/api/newgame", json=game("halfgame"), headers=h)
    assert r.status_code == 409 and "automation_audit" in r.json()["error"]
    assert c.post("/control/api/newgame", json=game("halfgame2"), headers=h).status_code == 200


def test_only_ours_needs_the_group_to_hold_only_the_deploy_key(env):
    from foundry_router import new_game as N
    c, h = _key(env)
    assert c.post("/control/api/newgame", json=game("g10"), headers=h).status_code == 200
    ours = {"server": "git-lan", "owner": "victor", "repo": "g10"}
    st = env["svc"].secret_store
    st.define("g10", "OTHER_KEY", "", "")
    assert not N._only_ours(env["svc"], "g10", ours)
    assert not N._only_ours(env["svc"], "g10", {**ours, "repo": "x"})


def test_stopping_a_pull_mirror_stops_its_syncs(env, monkeypatch):
    svc = env["svc"]
    _known(env, "au")
    m = GR.add_mirror(svc, "git-lan", "au", "pull", "victor", "AU",
                      "https://github.com/Vipast82/AnimalUprising.git", "", "test")
    calls = []
    real = GS.call

    def spy(url, fp, method, path, token="", body=None, timeout=15.0):
        if method == "PATCH":
            calls.append((path, body))
            return 200, {}
        return real(url, fp, method, path, token, body, timeout)
    monkeypatch.setattr(GS, "call", spy)
    r = env["c"].delete(f"/admin/api/git-servers/mirrors/{m['id']}", headers=H)
    assert r.status_code == 200 and "no longer syncs" in r.json()["note"]
    assert calls == [("/api/v1/repos/victor/AU", {"mirror_interval": "0s"})]


@pytest.mark.parametrize("value,ok", [("GIT_DEPLOY_KEY", True), ("GITHUB_MIRROR_TOKEN", True),
                                      ("", True), ("ghp_" + "a" * 36, False),
                                      ("git_deploy_key", False), ("-----BEGIN OPENSSH", False),
                                      ("A" * 65, False), ("KEY\n", False)])
def test_a_secret_name_key_takes_a_name_never_a_value(value, ok):
    from foundry_automation.schema import walk_secrets
    from foundry_coordinator import profile as PR
    for k in ("repo_key_secret", "mirror_key_secret"):
        doc = {"workspace": {k: value}}
        assert (walk_secrets(doc) == []) is ok, (k, value)
        assert (PR._walk_secrets(doc) == []) is ok, (k, value)
    # every other *_secret key is still refused with any value
    assert walk_secrets({"workspace": {"other_secret": "GIT_DEPLOY_KEY"}})
    assert PR._walk_secrets({"x": {"api_key": "ABC"}})
    # the two names are exempt only in the workspace table
    for k in ("repo_key_secret", "mirror_key_secret"):
        assert walk_secrets({"clients": [{k: "JBSWY3DPEHPK3PXP"}]})
        assert PR._walk_secrets({"other": {k: "JBSWY3DPEHPK3PXP"}})
        assert walk_secrets({"workspace": {k: "A" * 40}})          # hex-looking: still a value


def test_a_mirror_stopped_while_it_is_read_raises_nothing(env, monkeypatch):
    svc = env["svc"]
    _known(env, "au")
    m = GR.add_mirror(svc, "git-lan", "au", "pull", "victor", "AU",
                      "https://github.com/Vipast82/AnimalUprising.git", "", "test")
    real = GR.read_mirror

    def read_then_stop(svc_, mm):
        out = real(svc_, mm)
        svc.db.execute("DELETE FROM git_mirrors WHERE id=?", (m["id"],))
        return None, "the mirror repo is gone from the server"
    monkeypatch.setattr(GR, "read_mirror", read_then_stop)
    assert GR.check_mirrors(svc, time.time() + 3 * 86400) == 0
    assert svc.db.query_one("SELECT COUNT(*) AS n FROM cc_alerts WHERE dedupe_key LIKE "
                            "'git_mirror:%'")["n"] == 0


def test_the_chat_never_changes_git_server_settings(env):
    from foundry_router import chat_router_tools as C
    assert C._admin_path_problem("/admin/api/config/git_servers", "POST")
    for path, value in (("git_servers.mirror_hosts", ["evil.example"]),
                        ("git_servers", {"mirror_lag_hours": 720})):
        with pytest.raises(C.ChatError):
            C.plan_config(env["svc"], {path: value})


def test_the_installer_checks_each_mirror_domain():
    s = (ROOT / "install" / "git-server.sh").read_text(encoding="utf-8")
    body = s[s.index("md_ok() {"):s.index("\n}\n", s.index("md_ok() {"))]
    assert 'read -ra parts <<< "$1"' in body and "[a-z]{2,63}$" in body
    for suffix in ("*.lan", "*.local", "*.nip.io", "*.home.arpa", "*.internal"):
        assert suffix in body
    assert 'elif ! md_ok "$md"; then' in s


def test_the_retention_loop_checks_mirrors():
    assert "git_repos.check_mirrors, self" in (ROOT / "foundry_router" / "main.py").read_text(
        encoding="utf-8")


def test_the_chat_cannot_set_up_or_stop_mirrors():
    from foundry_router import chat_router_tools as C
    for p in ("/admin/api/git-servers/git-lan/mirrors", "/admin/api/git-servers/mirrors/3"):
        assert any(rx.search(p) for rx, _ in C.WRITE_DENY)


def test_the_pages_offer_it():
    ng = (ROOT / "foundry_router" / "ui" / "static" / "newgame.html").read_text(encoding="utf-8")
    assert 'id="where"' in ng and "body.git_server" in ng and "button.mir" in ng
    ix = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="gm-add"' in ix and "data-gs-unmirror" in ix and "Repos made by Foundry" in ix
