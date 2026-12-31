"""v0.181.339: the gap audit's smaller users and git hosting items (release 5, items 30, 31, D47).

- Agent assignments: a save of the whole list answers 409 when the rows changed meanwhile.
- Rate limits on My slots moves, share saves and the Inbox's slot Check again.
- The logs carry a project and an owner; media jobs an owner.
- Git hosting: the deploy key's id is kept (Rotate, Forget remove the key), one slow repo no
  longer skips the server's other mirrors, Sync now, Put into draft, and a missing Forgejo
  user is made with sign-in prohibited (D47).
"""

from __future__ import annotations

import socket
import time

import pytest

from foundry_router import git_repos as GR
from foundry_router import rate_limit as RL
from tests.test_git_repos_v333 import (H, FakeForgejo, _key, _token, _user,  # noqa: F401
                                       env, game)


class Fake2(FakeForgejo):
    """The v0.181.333 fake plus admin users, key ids and key removal."""

    def __init__(self):
        super().__init__()
        self.next_key = 10
        self.prohibited: set = set()

    def __call__(self, url, fp, method, path, token="", body=None, timeout=15.0):
        parts = path.split("?")[0].split("/")
        assert token == "t" * 40, "every call carries the stored admin token"
        if (method, path) == getattr(self, "raise_on", None):
            self.calls.append((method, path, body))
            raise socket.timeout("timed out")
        if method == "POST" and path.endswith(("/push_mirrors-sync", "/mirror-sync")):
            self.calls.append((method, path, body))
            return 200, None
        if method == "POST" and path == "/api/v1/admin/users":
            self.calls.append((method, path, body))
            if ("POST", "/admin/users") in self.fail:
                return self.fail[("POST", "/admin/users")], {"message": "refused"}
            self.users.add(body["username"])
            return 201, {"login": body["username"]}
        if method == "PATCH" and path.startswith("/api/v1/admin/users/"):
            self.calls.append((method, path, body))
            if body.get("prohibit_login"):
                self.prohibited.add(parts[5])
            return 200, {}
        if method == "DELETE" and path.startswith("/api/v1/admin/users/"):
            self.calls.append((method, path, body))
            if (method, path) in self.fail:
                return self.fail[(method, path)], {"message": "refused"}
            self.users.discard(parts[5])
            return 204, None
        if method == "PATCH" and path.startswith("/api/v1/repos/") and len(parts) == 6:
            self.calls.append((method, path, body))
            rp = self.repos.get((parts[4], parts[5]))
            if rp is None:
                return 404, {}
            rp.update(body or {})
            return 200, {}
        if path.startswith("/api/v1/repos/") and len(parts) >= 7 and parts[6] == "keys":
            rp = self.repos.get((parts[4], parts[5]))
            if rp is None:
                return 404, {}
            if method == "POST":
                self.calls.append((method, path, body))
                if ("POST", "/keys") in self.fail:
                    return self.fail[("POST", "/keys")], {"message": "refused"}
                self.next_key += 1
                rp["keys"].append({**body, "id": self.next_key})
                return 201, {"id": self.next_key}
            if method == "DELETE":
                self.calls.append((method, path, body))
                before = len(rp["keys"])
                rp["keys"] = [k for k in rp["keys"] if str(k.get("id")) != parts[7]]
                return (204, None) if len(rp["keys"]) < before else (404, {})
        return super().__call__(url, fp, method, path, token, body, timeout)


@pytest.fixture()
def genv(env, monkeypatch):                                     # noqa: F811
    from foundry_router import git_servers as GS
    fake = Fake2()
    monkeypatch.setattr(GS, "call", fake)
    env["fake"] = fake
    return env


# ------------------------------------------------------------------------------ D47 + key ids

def test_a_missing_forgejo_user_is_made_with_sign_in_prohibited(genv):
    c, h = _user(genv)
    genv["fake"].users.discard("son")
    r = c.post("/control/api/newgame", json=game("sonsgame"), headers=h)
    assert r.status_code == 200, r.text
    f = genv["fake"]
    assert "son" in f.users and "son" in f.prohibited
    made = [b for m, p, b in f.calls if m == "POST" and p == "/api/v1/admin/users"][0]
    assert made["username"] == "son" and made["must_change_password"] is False
    rec = GR.repo_of(genv["svc"], "sonsgame")
    assert rec["made_user"] == 1 and rec["deploy_key_id"] == f.repos[("son", "sonsgame")]["keys"][0]["id"]


def test_a_user_made_for_a_repo_that_failed_is_taken_away(genv):
    c, h = _user(genv)
    f = genv["fake"]
    f.users.discard("son")
    f.fail[("POST", "/repos")] = 500                       # the repo make fails
    r = c.post("/control/api/newgame", json=game("sonsgame"), headers=h)
    assert r.status_code >= 400
    assert "son" not in f.users                            # made in this make: removed again
    f.fail.clear()
    f.users.add("son")                                     # one that was there stays
    f.calls.clear()
    f.fail[("POST", "/keys")] = 500
    r = c.post("/control/api/newgame", json=game("sonsgame2"), headers=h)
    assert r.status_code >= 400 and "son" in f.users
    assert ("son", "sonsgame2") not in f.repos                 # its repo was taken away
    assert not any(m == "DELETE" and "/admin/users/" in p for m, p, _b in f.calls)
    # a user is never purged (a repo someone made under it meanwhile would go with it)
    assert not any("purge" in p for _m, p, _b in f.calls)


def test_an_admins_typed_owner_is_never_made(genv):
    c, h = _key(genv)
    genv["fake"].users.discard("son")
    r = c.post("/control/api/newgame", json=game("adminsgame", owner="son", git_owner="sno"),
               headers=h)
    assert r.status_code == 400 and r.json()["code"] == "no_user", r.text
    assert not any(p == "/api/v1/admin/users" for _m, p, _b in genv["fake"].calls)
    # a typo in the game's owner is refused before anything reaches the server
    genv["fake"].calls.clear()
    r = c.post("/control/api/newgame", json=game("adminsgame", owner="sonn"), headers=h)
    assert r.status_code == 400 and r.json()["code"] == "bad_owner", r.text
    assert not any(m != "GET" for m, _p, _b in genv["fake"].calls), genv["fake"].calls


def test_a_user_that_could_not_be_taken_away_is_named(genv):
    f = genv["fake"]
    f.users.discard("son")
    rec = GR.make_repo(genv["svc"], "git-lan", "son", "sonsgame", "sonsgame", "test",
                       make_user_ok=True)
    assert GR.repo_of(genv["svc"], "sonsgame")["made_user"] == 1
    f.fail[("DELETE", "/api/v1/admin/users/son")] = 500
    left = GR.undo_made_repo(genv["svc"], rec["server"], rec["owner"], rec["repo"], "sonsgame")
    assert any("Forgejo user son" in x for x in left), left


def test_a_user_create_that_landed_before_it_failed_is_taken_away(genv):
    c, h = _user(genv)
    f = genv["fake"]
    f.users.discard("son")
    real = f.__class__.__call__

    def landed(self, url, fp, method, path, token="", body=None, timeout=15.0):
        if method == "POST" and path == "/api/v1/admin/users":
            self.calls.append((method, path, body))
            self.users.add(body["username"])            # Forgejo made it, then the call failed
            raise socket.timeout("timed out")
        return real(self, url, fp, method, path, token, body, timeout)
    f.__class__ = type("Landed", (f.__class__,), {"__call__": landed})
    r = c.post("/control/api/newgame", json=game("sonsgame"), headers=h)
    assert r.status_code >= 400
    assert "son" not in f.users


def test_a_new_game_refused_after_its_repo_was_made_takes_the_new_user_away(genv, monkeypatch):
    from foundry_router import new_game as NG
    c, h = _user(genv)
    f = genv["fake"]
    f.users.discard("son")
    rec = {}
    real_undo = GR.undo_made_repo

    def spy(svc, server, owner, repo, project):
        rec.update(GR.repo_of(svc, project) or {})
        return real_undo(svc, server, owner, repo, project)
    monkeypatch.setattr(GR, "undo_made_repo", spy)
    NG._undo_lan(genv["svc"], GR.make_repo(genv["svc"], "git-lan", "son", "sonsgame", "sonsgame",
                                           "test", make_user_ok=True), "sonsgame")
    assert rec.get("made_user") == 1
    assert "son" not in f.users and ("son", "sonsgame") not in f.repos


def test_a_repo_call_that_times_out_takes_the_new_user_away(genv):
    c, h = _user(genv)
    f = genv["fake"]
    f.users.discard("son")
    f.raise_on = ("POST", "/api/v1/admin/users/son/repos")
    r = c.post("/control/api/newgame", json=game("sonsgame"), headers=h)
    assert r.status_code >= 400
    assert "son" not in f.users
    assert ("DELETE", "/api/v1/repos/son/sonsgame", None) in f.calls
    # a user that was there: the timed-out make never deletes a repo it cannot call its own
    f.users.add("son")
    f.calls.clear()
    r = c.post("/control/api/newgame", json=game("sonsgame3"), headers=h)
    assert r.status_code >= 400 and "son" in f.users
    assert not any(m == "DELETE" for m, _p, _b in f.calls)


def test_rotate_replaces_the_deploy_key_and_forget_removes_it(genv):
    c, h = _user(genv)
    assert c.post("/control/api/newgame", json=game("sonsgame"), headers=h).status_code == 200
    svc, f = genv["svc"], genv["fake"]
    rp = f.repos[("son", "sonsgame")]
    old_id = rp["keys"][0]["id"]
    old_val = svc.secret_store.bundle(["sonsgame"], [GR.DEPLOY_KEY_SECRET])[0]["value"]
    r = genv["c"].post("/admin/api/git-servers/repos/sonsgame/rotate-key", headers=H)
    assert r.status_code == 200, r.text
    assert [k["id"] for k in rp["keys"]] != [old_id] and len(rp["keys"]) == 1
    new_val = svc.secret_store.bundle(["sonsgame"], [GR.DEPLOY_KEY_SECRET])[0]["value"]
    assert new_val != old_val and new_val not in r.text
    assert GR.repo_of(svc, "sonsgame")["deploy_key_id"] == rp["keys"][0]["id"]
    # the user's own page cannot rotate (admin route)
    assert c.post("/admin/api/git-servers/repos/sonsgame/rotate-key", headers=h).status_code in (401, 403)
    r = genv["c"].delete("/admin/api/git-servers/repos/sonsgame", headers=H)
    assert r.status_code == 200 and "deploy key was removed" in r.json()["note"]
    assert rp["keys"] == []


def test_a_key_made_before_the_id_was_kept_is_named_on_forget(genv):
    c, h = _user(genv)
    assert c.post("/control/api/newgame", json=game("sonsgame"), headers=h).status_code == 200
    genv["svc"].db.execute("UPDATE git_repos SET deploy_key_id=NULL WHERE project='sonsgame'")
    r = genv["c"].delete("/admin/api/git-servers/repos/sonsgame", headers=H)
    assert r.status_code == 200 and "Deploy keys in Forgejo" in r.json()["note"]


# ------------------------------------------------------------------------------ mirrors

def test_one_slow_repo_does_not_skip_the_servers_other_mirrors(genv, monkeypatch):
    svc = genv["svc"]
    GR.ensure(svc.db)
    for i, repo in enumerate(("fine", "slow", "fine2")):
        svc.db.execute("INSERT INTO git_mirrors (project, server, kind, owner, repo, remote_url, "
                       "created_ts) VALUES (?,?,?,?,?,?,?)",
                       (f"p{i}", "git-lan", "pull", "son", repo,
                        f"https://github.com/son/{repo}.git", time.time()))
    read = []

    def fake_read(svc_, m):
        read.append(m["repo"])
        if m["repo"] == "slow":
            e = GR.GitServerError("cannot reach git-lan (timeout)", "unreachable", 502)
            e.timed_out = True
            raise e
        return time.time(), ""
    monkeypatch.setattr(GR, "read_mirror", fake_read)
    GR.check_mirrors(svc)
    assert read == ["fine", "slow", "fine2"]
    slow = svc.db.query_one("SELECT * FROM git_mirrors WHERE repo='slow'")
    assert slow["last_check_ts"] is None and slow["last_error"] == ""     # kept as it was
    # a server whose first read times out (it never answered this round) is skipped at once
    svc.db.execute("DELETE FROM git_mirrors WHERE repo='fine'")
    read.clear()
    GR.check_mirrors(svc)
    assert read == ["slow"]


def test_a_timeout_is_told_apart_from_a_refused_connection(genv, monkeypatch):
    from foundry_router import git_servers as GS
    row = GR.server_row(genv["svc"], "git-lan")

    def slow(*a, **k):
        raise socket.timeout("timed out")
    monkeypatch.setattr(GS, "call", slow)
    with pytest.raises(GR.GitServerError) as e:
        GR.api(genv["svc"], row, "GET", "/api/v1/version", token="t" * 40)
    assert e.value.code == "unreachable" and e.value.timed_out is True

    def refused(*a, **k):
        raise ConnectionRefusedError()
    monkeypatch.setattr(GS, "call", refused)
    with pytest.raises(GR.GitServerError) as e:
        GR.api(genv["svc"], row, "GET", "/api/v1/version", token="t" * 40)
    assert e.value.timed_out is False


def test_sync_now_and_put_into_draft(genv):
    c, h = _user(genv)
    assert c.post("/control/api/newgame", json=game("sonsgame"), headers=h).status_code == 200
    _token(genv, "sonsgame")
    r = c.post("/control/api/newgame/sonsgame/mirror", json={
        "remote_url": "https://github.com/son/S.git", "token_secret": "GITHUB_MIRROR_TOKEN"},
        headers=h)
    assert r.status_code == 200, r.text
    mid = r.json()["mirror"]["id"]
    r = genv["c"].post(f"/admin/api/git-servers/mirrors/{mid}/sync", headers=H)
    assert any(m == "POST" and p.endswith("/push_mirrors-sync") for m, p, _b in genv["fake"].calls)
    assert r.status_code == 200, r.text
    assert c.post("/control/api/newgame/sonsgame/mirror/999/draft", headers=h).status_code == 404


def test_put_into_draft_writes_a_deployed_games_draft(genv, monkeypatch):
    c, h = _user(genv)
    assert c.post("/control/api/newgame", json=game("sonsgame"), headers=h).status_code == 200
    st = genv["svc"].automation
    real = st._latest
    deployed = {"rev": 3, "ts": 1.0, "actor": "victor", "doc": {"settings": {"workspace": {"git_hosting": "lan"}}}}
    monkeypatch.setattr(st, "_latest", lambda p: deployed if p == "sonsgame" else real(p))
    _token(genv, "sonsgame")
    r = c.post("/control/api/newgame/sonsgame/mirror", json={
        "remote_url": "https://github.com/son/S.git", "token_secret": "GITHUB_MIRROR_TOKEN"},
        headers=h)
    assert r.status_code == 200 and r.json()["mirror"]["settings_written"] is False, r.text
    mid = r.json()["mirror"]["id"]
    r = c.post(f"/control/api/newgame/sonsgame/mirror/{mid}/draft", headers=h)
    assert r.status_code == 200 and r.json()["changed"] is True, r.text
    ws = st.draft("sonsgame")["doc"]["settings"]["workspace"]
    assert ws["git_hosting"] == "both" and ws["mirror_url"] == "https://github.com/son/S.git"
    assert deployed["doc"]["settings"]["workspace"] == {"git_hosting": "lan"}   # untouched
    # an admin may click it too (owner or admin)
    uc, uh = _user(genv, "victor")
    r = uc.post(f"/control/api/newgame/sonsgame/mirror/{mid}/draft", headers=uh)
    assert r.status_code == 200 and r.json()["changed"] is False


# ------------------------------------------------------------------------------ item 30

def test_rate_limit_allows_a_few_a_minute():
    RL.reset()
    t = [100.0]
    clock = lambda: t[0]                                          # noqa: E731
    assert all(RL.allow("x", "son", 3, clock) for _ in range(3))
    assert not RL.allow("x", "son", 3, clock)
    assert RL.allow("x", "victor", 3, clock) and RL.allow("y", "son", 3, clock)
    t[0] += 61
    assert RL.allow("x", "son", 3, clock)
    RL.reset()


def test_agent_assignment_saves_refuse_a_changed_list(genv):
    c = genv["c"]
    v = c.get("/admin/api/agent-assignments", headers=H).json()
    body = {"groups": [{"name": "local", "backends": []}],
            "assignments": [{"user": "son", "group": "local", "count": 2}], "rev": v["rev"]}
    r = c.post("/admin/api/config/agent_leases", json=body, headers=H)
    assert r.status_code == 403 and r.json()["code"] == "sign_in_needed"     # a key gives nothing
    from tests.as_owner import as_owner
    with as_owner():
        r = c.post("/admin/api/config/agent_leases", json=body, headers=H)
    assert r.status_code == 200, r.text
    # a second page still holding the old rev is refused
    r = c.post("/admin/api/config/agent_leases", json={**body, "assignments": []}, headers=H)
    assert r.status_code == 409 and r.json()["code"] == "changed"
    assert len(genv["svc"].config_store.config.agent_leases.assignments) == 1
    # without rev (older pages, scripts): as before
    r = c.post("/admin/api/config/agent_leases", json={**body, "rev": None,
                                                        "assignments": []}, headers=H)
    assert r.status_code == 200


def test_my_slots_moves_and_shares_are_rate_limited(genv, monkeypatch):
    from foundry_router import my_slots as MS
    RL.reset()
    monkeypatch.setattr(MS, "SHARES_PER_MINUTE", 2)
    c, h = _user(genv)
    codes = [c.post("/auth/me/agents", json={"project": "sonsgame", "group": "local",
                                              "count": None}, headers=h).status_code
             for _ in range(3)]
    assert codes[-1] == 429 and 429 not in codes[:2]
    RL.reset()


def test_the_logs_carry_project_and_owner(genv):
    from foundry_router.request_context import project_owner
    svc = genv["svc"]
    assert project_owner() == ("", "")                    # outside a request
    svc.db.log_event("info", "t339", "a line")
    row = svc.db.query_one("SELECT * FROM event_log WHERE source='t339'")
    assert row["project_id"] == "" and row["owner"] == ""
    for table in ("claude_usage_log", "mcp_call_log", "media_jobs"):
        cols = {r["name"] for r in svc.db.query(f"PRAGMA table_info({table})")}
        assert "owner" in cols, table
    from foundry_router import client_auth
    tok = client_auth._client.set({"client_id": "sons-key", "owner_user": "son",
                                   "project_id": "sonsgame"})
    try:
        assert project_owner() == ("sonsgame", "son")
        svc.db.log_event("info", "t339b", "a user's line")
    finally:
        client_auth._client.reset(tok)
    row = svc.db.query_one("SELECT * FROM event_log WHERE source='t339b'")
    assert (row["project_id"], row["owner"]) == ("sonsgame", "son")


# ------------------------------------------------------------------------------ deleted key names

def test_a_deleted_keys_name_is_never_given_out_again(genv):
    c = genv["c"]
    r = c.post("/admin/api/setup/clients", json={"name": "t339-tool", "owner": "son"}, headers=H)
    assert r.status_code == 200, r.text
    assert c.delete("/admin/api/setup/clients/t339-tool", headers=H).status_code == 200
    r = c.post("/admin/api/setup/clients", json={"name": "t339-tool", "owner": "son"}, headers=H)
    assert r.status_code == 409 and "deleted key had this name" in r.text, r.text
    # a user's own key on My account: the same
    uc, uh = _user(genv)
    r = uc.post("/auth/me/keys", json={"name": "pc"}, headers=uh)
    assert r.status_code == 200, r.text
    name = r.json()["client"]["name"]
    assert uc.post(f"/auth/me/keys/{name}/delete", json={}, headers=uh).status_code == 200
    r = uc.post("/auth/me/keys", json={"name": "pc"}, headers=uh)
    assert r.status_code == 409 and r.json()["error"]["code"] == "name_retired", r.text
    from foundry_router import client_keys as CK
    assert CK.name_retired(genv["svc"].db, name) and not CK.name_retired(genv["svc"].db, "x")
    # listed on the Clients card; an admin can give it back
    d = c.get("/admin/api/setup/clients", headers=H).json()
    assert {"t339-tool", name} <= {r["name"] for r in d["retired_names"]}
    assert c.delete("/admin/api/setup/retired-names/t339-tool", headers=H).status_code == 200
    assert c.post("/admin/api/setup/clients", json={"name": "t339-tool", "owner": "son"},
                  headers=H).status_code == 200
    assert c.delete("/admin/api/setup/retired-names/nope", headers=H).status_code == 404


# ------------------------------------------------------------------------------ mirror intervals

def test_mirror_intervals_are_settings_and_reach_the_pull_mirrors(genv, monkeypatch):
    from tests.test_git_repos_v333 import _known
    svc, c = genv["svc"], genv["c"]
    assert GR.intervals(svc) == ("8h0m0s", "10m0s")
    _known(genv, "au")
    m = GR.add_mirror(svc, "git-lan", "au", "pull", "victor", "AU",
                      "https://github.com/Vipast82/AnimalUprising.git", "", "test")
    assert m["id"]
    r = c.post("/admin/api/config/git_servers", json={"pull_mirror_minutes": 5}, headers=H)
    assert r.status_code == 400                                   # under Forgejo's 10 minutes
    genv["fake"].calls.clear()
    r = c.post("/admin/api/config/git_servers",
               json={"pull_mirror_minutes": 30, "push_mirror_hours": 2}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["intervals"]["updated"] == [m["id"]]
    assert ("PATCH", "/api/v1/repos/victor/AU", {"mirror_interval": "30m0s"}) in \
        genv["fake"].calls
    assert GR.intervals(svc) == ("2h0m0s", "30m0s")
    svc.config_store.config.git_servers.pull_mirror_minutes = 90
    assert GR.intervals(svc)[1] == "1h30m0s"                  # Go's text, as Forgejo shows it
    svc.config_store.config.git_servers.pull_mirror_minutes = 30
    s = c.get("/admin/api/git-servers", headers=H).json()["settings"]
    assert (s["push_mirror_hours"], s["pull_mirror_minutes"]) == (2, 30)
    # the same interval again changes nothing on the server
    genv["fake"].calls.clear()
    r = c.post("/admin/api/config/git_servers", json={"push_mirror_hours": 3}, headers=H)
    assert "intervals" not in r.json() and not genv["fake"].calls


def test_the_ui_has_the_new_buttons():
    import pathlib
    ui = pathlib.Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
    ng = (ui / "newgame.html").read_text(encoding="utf-8")
    assert 'class="mirdraft"' in ng and "/draft\"" in ng
    ix = (ui / "index.html").read_text(encoding="utf-8")
    for needle in ('id="gs-push-hours"', 'id="gs-pull-min"', "data-gs-rotate", "data-gs-sync",
                   "rev: d.rev", "data-rn-release"):
        assert needle in ix, needle


# ------------------------------------------------------------------------------ user names

def test_a_new_user_name_never_overlaps_another_users(genv):
    c = genv["c"]
    for bad in ("son-pc", "son.x", "victor-2"):
        r = c.post("/admin/api/users", json={"name": bad, "role": "user",
                                              "password": "a long password 1"}, headers=H)
        assert r.status_code == 409 and r.json()["error"]["code"] == "name_overlap", (bad, r.text)
    r = c.post("/admin/api/users", json={"name": "sonny", "role": "user",
                                          "password": "a long password 1"}, headers=H)
    assert r.status_code == 200, r.text
    # an existing user is still saved under their own name
    assert c.post("/admin/api/users", json={"name": "son", "enabled": True},
                  headers=H).status_code == 200


# ------------------------------------------------------------------------------ public suffixes

@pytest.mark.parametrize("host,ok", [("github.com", True), ("git.example.co.uk", True),
                                     ("co.uk", False), ("com.au", False), ("github.io", False),
                                     ("pages.dev", False), ("me.github.io", True),
                                     ("example.home", False), ("example.corp", False)])
def test_a_mirror_host_is_never_a_public_suffix(host, ok):
    from foundry_router.config import GitServersConfig
    # left out, never an error, so a config saved before still loads
    assert GitServersConfig(mirror_hosts=[host]).mirror_hosts == ([host] if ok else [])
    with pytest.raises(ValueError):
        GitServersConfig(mirror_hosts=["192.168.0.5"])          # the old rule still refuses


def test_the_settings_save_refuses_a_public_suffix(genv):
    r = genv["c"].post("/admin/api/config/git_servers",
                       json={"mirror_hosts": ["github.com", "co.uk"]}, headers=H)
    assert r.status_code == 400 and "co.uk" in r.text
    assert genv["svc"].config_store.config.git_servers.mirror_hosts == [
        "github.com", "codeberg.org", "gitlab.com"]


def test_the_installer_refuses_public_suffixes_too():
    import pathlib
    s = (pathlib.Path(__file__).resolve().parents[1] / "install" / "git-server.sh").read_text(
        encoding="utf-8")
    body = s[s.index("md_ok() {"):s.index("\n}\n", s.index("md_ok() {"))]
    from foundry_router.config import SHARED_SUFFIXES
    for suf in SHARED_SUFFIXES:
        assert suf in body, suf
    assert "(co|com|net|org|gov|edu|ac|" in body


def test_check_again_on_a_slot_is_rate_limited(genv, monkeypatch):
    from foundry_router import slot_pool as SP
    RL.reset()
    svc = genv["svc"]
    monkeypatch.setattr(svc.machines, "get", lambda n: {"kind": "slot", "project": "animaluprising"}
                        if n == "slot-9" else None)
    ran = []
    monkeypatch.setattr(SP, "reseed_again", lambda s, n, actor, accept=False: ran.append(n) or {"ok": True})
    c, h = _key(genv)
    codes = [c.post("/control/api/slots/slot-9/check", json={}, headers=h).status_code
             for _ in range(SP.CHECKS_PER_MINUTE + 1)]
    assert codes[:-1] == [200] * SP.CHECKS_PER_MINUTE and codes[-1] == 429
    assert len(ran) == SP.CHECKS_PER_MINUTE
    RL.reset()
