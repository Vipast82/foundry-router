"""v0.181.357 (phase 8 R1, contracts C1 and C2): the release source setting, router side.

- config.releases (ReleasesConfig): only values that differ from the defaults are kept; saving
  the defaults removes the `releases:` table; a later release's config (both, local fields)
  loads, and a saved `both` is in effect from v0.181.363 on (R5b; its save: the r5b tests).
- GET /admin/api/releases, POST /admin/api/config/releases (strict admin; validation; D67
  not_ready; another repository 409 not_ready until REPO_READY (monkeypatched where a test
  needs it); D68 typed confirm; non-default values only with admin protection on; the event
  release_source_changed and a warning alert on a change,
  nothing on a no-op), POST /admin/api/releases/check (strict admin; injected fetchers and the
  real pinned fetcher against a local TLS server: pin_mismatch never folded into unreachable,
  the SPKI pin), GET /v1/foundry/release-source (open, no-store).
- The operator chat never sets it (admin_call deny list, set_router_config); a config version
  restore keeps the current releases: section (releases_kept, no event).
"""

import base64
import datetime
import hashlib
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from foundry_router import __version__
from foundry_router import chat_router_tools as CRT
from foundry_router import client_auth
from foundry_router import release_source as RS
from foundry_router import releases as R
from foundry_router import route_classes as RC
from foundry_router.chat_engine import ChatError
from foundry_router.client_keys import hash_key
from tests.test_isolation_v317 import H as USERS_ADMIN  # noqa: F401
from tests.test_isolation_v317 import _signed_in, env  # noqa: F401

CFG = "/admin/api/config/releases"
GET = "/admin/api/releases"
CHECK = "/admin/api/releases/check"
OPEN = "/v1/foundry/release-source"
ADMIN_KEY = "fnd_admin357_key_1234567890"
ADMIN = {"Authorization": "Bearer " + ADMIN_KEY}
OP_KEY = "fnd_op357_key_12345678901"
OP = {"Authorization": "Bearer " + OP_KEY}
CHAT = {client_auth.INTERNAL_ADMIN_HEADER: client_auth.INTERNAL_ADMIN_TOKEN}
REPO = "Vipast82/foundry-router"
FP_A = "ab" * 32
FP_B = "cd" * 32
LOCAL = {"release_local_url": "https://git.lan:3000", "release_local_repo": "victor/foundry",
         "release_local_fingerprint": ":".join(["AB"] * 32)}


def _svc(app):
    return app.state.services


def _keys(app):
    def add(raw):
        raw["clients"] = (raw.get("clients") or []) + [
            {"name": "adm357", "key_hash": hash_key(ADMIN_KEY), "scopes": ["admin"],
             "enabled": True},
            {"name": "op357", "key_hash": hash_key(OP_KEY), "scopes": ["operator"],
             "enabled": True}]
    _svc(app).config_store.save(add)


def _protect(app):
    """v0.181.357 (fix round): saving any non-default value needs admin protection on (or users);
    with it off the save is 409 protection_off. After this every /admin call carries a key."""
    def on(raw):
        raw.setdefault("client_auth", {})["protect_admin"] = True
    _svc(app).config_store.save(on)


def _events(app):
    rows = _svc(app).db.query("SELECT * FROM event_log WHERE source=? ORDER BY id", (R.EVENT,))
    return [{**r, "d": json.loads(r["detail"])} for r in rows]


def _alerts(app):
    return _svc(app).db.query("SELECT * FROM cc_alerts WHERE kind='release_source' "
                              "ORDER BY created_ts")


def _default_answer(release=__version__, repo=REPO):
    return {"contract": "foundry.release-source.v1", "release": release,
            "selected": "github", "mode": "github", "compare_sums": False,
            "sources": [{
                "id": "github", "kind": "github", "repo": repo,
                "git_url": f"https://github.com/{repo}.git",
                "raw_base": f"https://raw.githubusercontent.com/{repo}/v{release}/",
                "sums_url": f"https://github.com/{repo}/releases/download/v{release}/SHA256SUMS",
                "latest_api": f"https://api.github.com/repos/{repo}/releases/latest",
                "releases_page": f"https://github.com/{repo}/releases",
                "cert_sha256": "", "spki_sha256": ""}]}


def _enrolled_git_server(app, name="git-lan", url="https://git.lan:3000", fp=FP_A.upper()):
    from foundry_router.git_servers import store_svc
    g = store_svc(_svc(app))
    g.add(name, "", "test")
    _svc(app).db.execute("UPDATE git_servers SET url=?, tls_fingerprint=? WHERE name=?",
                         (url, fp, name))


# ------------------------------------------------------------------------- C1: the model

def test_the_model_defaults_and_a_later_releases_config_loads():
    from foundry_router.config import AppConfig
    cfg = AppConfig.model_validate({})
    assert RS.selected(cfg) == {"release_source": "github", "release_order": "github",
                                "release_github_repo": REPO, "release_local_url": "",
                                "release_local_repo": "", "release_local_fingerprint": ""}
    later = AppConfig.model_validate({"releases": {"release_source": "both",
                                                   "release_order": "local", **LOCAL}})
    assert RS.mode(later) == "both" and [s.id for s in RS.sources(later)] == ["local", "github"]
    local = AppConfig.model_validate({"releases": {"release_source": "local", **LOCAL}})
    assert RS.mode(local) == "github" and [s.id for s in RS.sources(local)] == ["github"]


# ------------------------------------------------------------------------- item 2: open route

def test_the_open_route_needs_no_key_and_says_github(app, client):
    # with the admin pages protected and keys required, the route still answers without a key
    def lock(raw):
        raw.setdefault("client_auth", {}).update(mode="required", protect_admin=True)
    _keys(app)
    _svc(app).config_store.save(lock)
    assert client.get(GET).status_code in (401, 403)          # the admin route is not open
    r = client.get(OPEN)
    assert r.status_code == 200, r.text
    assert r.headers.get("cache-control") == "no-store"
    assert r.json() == _default_answer()
    # a wrong key does not matter either; the answer is the same for everyone
    r = client.get(OPEN, headers={"Authorization": "Bearer nope-not-a-key-123456"})
    assert r.status_code == 200 and r.json() == _default_answer()
    assert client.get(OPEN, headers=ADMIN).json() == _default_answer()


# ------------------------------------------------------------------------- the admin view

def test_the_admin_view_shows_values_defaults_and_effect(app, client):
    d = client.get(GET).json()
    # v0.181.359 (R3): the values and defaults also carry release_copy_auto (not a source key)
    assert d["values"] == d["defaults"] == {**RS.selected(_svc(app).config_store.config),
                                            "release_copy_auto": False}
    assert d["effective"] == _default_answer() and d["selected_note"] == ""
    assert d["save_allowed"] == ["github", "both"] and set(d["not_ready"]) == {"local"}
    assert d["not_ready"]["local"] == RS.NOT_READY["local"] and d["check"] is None
    assert d["git_servers"] == []
    reads = {x["reads"] for x in d["readers"]}
    assert reads == {"setting", "github"}
    # from v0.181.361 the Foundry Client reads the list too, from v0.181.363 the installers
    assert any("update check" in x["name"] and x["reads"] == "setting" for x in d["readers"])
    assert any("installers" in x["name"] and x["reads"] == "setting" for x in d["readers"])
    for x in ("git server's installer", "router.sh", "install commands the router shows"):
        assert any(x in y["name"] and y["reads"] == "github" for y in d["readers"]), x


# ------------------------------------------------------------------------- item 3: validation

@pytest.mark.parametrize("body,key", [
    ({"release_github_repo": "noslash"}, "release_github_repo"),
    ({"release_github_repo": "a/b.git"}, "release_github_repo"),
    ({"release_github_repo": "a/.."}, "release_github_repo"),
    ({"release_github_repo": "-a/b"}, "release_github_repo"),
    ({"release_github_repo": "a/b c"}, "release_github_repo"),
    ({"release_source": "mirror"}, "release_source"),
    ({"release_order": "random"}, "release_order"),
    ({**LOCAL, "release_local_url": "http://git.lan:3000"}, "release_local_url"),
    ({**LOCAL, "release_local_url": "https://git.lan/foundry"}, "release_local_url"),
    ({**LOCAL, "release_local_url": "https://user@git.lan"}, "release_local_url"),
    ({**LOCAL, "release_local_url": "https://git.lan?x=1"}, "release_local_url"),
    ({**LOCAL, "release_local_url": "https://git.lan:70000"}, "release_local_url"),
    ({**LOCAL, "release_local_repo": "victor/foundry.git"}, "release_local_repo"),
    ({**LOCAL, "release_local_fingerprint": "abcd"}, "release_local_fingerprint"),
    ({"release_local_url": LOCAL["release_local_url"],
      "release_local_repo": LOCAL["release_local_repo"]}, "all three or none"),
])
def test_bad_values_are_400_naming_the_key(app, client, body, key):
    _keys(app)
    r = client.post(CFG, headers=ADMIN, json=body)
    assert r.status_code == 400, r.text
    d = r.json()
    assert d["code"] == "invalid" and key in d["error"]
    assert isinstance(d["errors"], list) and any(key in e for e in d["errors"])
    assert d["error"] == "; ".join(d["errors"])
    assert "releases" not in _svc(app).config_store.raw and not _events(app)


@pytest.mark.parametrize("body,word", [
    ({"release_mirror": "x"}, "release_mirror"),
    ({"release_order": 1}, "release_order"),
    ({"release_github_repo": None}, "release_github_repo"),
    ({"confirm_github_repo": ["x"]}, "confirm_github_repo"),
])
def test_unknown_keys_and_non_strings_are_400(app, client, body, word):
    _keys(app)
    r = client.post(CFG, headers=ADMIN, json=body)
    assert r.status_code == 400 and r.json()["code"] == "invalid" and word in r.json()["error"]
    r = client.post(CFG, headers=ADMIN, json=["release_source"])
    assert r.status_code == 400 and r.json()["code"] == "invalid"


@pytest.mark.parametrize("mode_", ["local"])        # both: test_releases_r5b_v363.py
def test_local_is_409_not_ready_d67(app, client, mode_):
    _keys(app)
    # validation wins: without the three local fields it is a 400 naming them
    r = client.post(CFG, headers=ADMIN, json={"release_source": mode_})
    assert r.status_code == 400 and "needs the three local fields" in r.json()["error"]
    r = client.post(CFG, headers=ADMIN, json={"release_source": mode_, **LOCAL})
    assert r.status_code == 409, r.text
    d = r.json()
    assert d["code"] == "not_ready" and RS.NOT_READY[mode_] in d["error"] and d["mode"] == mode_
    assert "releases" not in _svc(app).config_store.raw and not _events(app)
    if mode_ == "local":
        assert "D67" in d["error"] and "local publishing" in d["error"]


# ------------------------------------------------------------------------- saving, D68, the event

def test_github_saves_only_changes_and_the_defaults_remove_the_table(app, client):
    _keys(app)
    svc = _svc(app)
    r = client.post(CFG, headers=ADMIN, json={"release_source": "github"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert "releases" not in svc.config_store.raw and not _events(app) and not _alerts(app)
    _protect(app)                     # non-default values need admin protection on
    # the local fields are saved (normalised) even while github is in effect
    r = client.post(CFG, headers=ADMIN,
                    json={**LOCAL, "release_local_url": "https://git.lan:3000/"})
    assert r.status_code == 200, r.text
    assert svc.config_store.raw["releases"] == {
        "release_local_url": "https://git.lan:3000", "release_local_repo": "victor/foundry",
        "release_local_fingerprint": FP_A}
    assert r.json()["values"]["release_local_fingerprint"] == FP_A
    assert r.json()["effective"] == _default_answer()            # still github only
    ev = _events(app)
    assert len(ev) == 1 and set(ev[0]["d"]["new"]) == set(LOCAL)
    assert ev[0]["d"]["old"] == {k: "" for k in LOCAL}
    assert ev[0]["d"]["actor"] == "adm357 from testclient"      # the caller's address named
    # the order alone
    r = client.post(CFG, headers=ADMIN, json={"release_order": "local"})
    assert r.status_code == 200 and svc.config_store.raw["releases"]["release_order"] == "local"
    # back to every default: the table leaves config.yaml
    defaults = client.get(GET, headers=ADMIN).json()["defaults"]
    r = client.post(CFG, headers=ADMIN, json=defaults)
    assert r.status_code == 200, r.text
    assert "releases" not in svc.config_store.raw
    # v0.181.359 (R3): the defaults also carry release_copy_auto (not a source key)
    assert {**RS.selected(svc.config_store.config), "release_copy_auto": False} == defaults
    assert "releases:" not in svc.config_store.path.read_text(encoding="utf-8")


def test_a_new_github_repo_needs_the_typed_confirm_d68(app, client, monkeypatch):
    # D68 applies once another repository can be saved (REPO_READY, a later release)
    monkeypatch.setattr(RS, "REPO_READY", True)
    _keys(app)
    _protect(app)
    svc = _svc(app)
    new = "someone/foundry-fork"
    for body in ({"release_github_repo": new},
                 {"release_github_repo": new, "confirm_github_repo": "someone/foundry-forK"},
                 {"release_github_repo": new, "confirm_github_repo": " " + new},
                 {"release_github_repo": new, "confirm_github_repo": REPO}):
        r = client.post(CFG, headers=ADMIN, json=body)
        assert r.status_code == 400, r.text
        assert r.json()["code"] == "confirm_required"
        assert r.json()["error"] == R.CONFIRM_TEXT
    assert "releases" not in svc.config_store.raw and not _events(app) and not _alerts(app)
    r = client.post(CFG, headers=ADMIN, json={"release_github_repo": new,
                                              "confirm_github_repo": new})
    assert r.status_code == 200, r.text
    assert svc.config_store.raw["releases"] == {"release_github_repo": new}
    assert r.json()["effective"] == _default_answer(repo=new)
    assert client.get(OPEN).json() == _default_answer(repo=new)
    assert RS.github_source(svc.config_store.config).raw_url(__version__, "install") == \
        f"https://raw.githubusercontent.com/{new}/v{__version__}/install"
    ev = _events(app)
    assert len(ev) == 1 and ev[0]["level"] == "info"
    assert ev[0]["d"] == {"event": R.EVENT, "old": {"release_github_repo": REPO},
                          "new": {"release_github_repo": new},
                          "actor": "adm357 from testclient",
                          "via": "Fleet → Setup → Releases"}
    al = _alerts(app)
    assert len(al) == 1 and al[0]["severity"] == "warning"
    assert al[0]["title"].startswith("release source changed:") and new in al[0]["title"]
    # the repo unchanged: no confirm needed; a save that changes nothing logs nothing
    r = client.post(CFG, headers=ADMIN, json={"release_github_repo": new})
    assert r.status_code == 200 and len(_events(app)) == 1 and len(_alerts(app)) == 1
    r = client.post(CFG, headers=ADMIN, json={})
    assert r.status_code == 200 and len(_events(app)) == 1 and len(_alerts(app)) == 1
    # back to the default repository: no confirm (D68 is about leaving the default; also the way
    # back from a hand edit), logged again, the table gone
    r = client.post(CFG, headers=ADMIN, json={"release_github_repo": REPO})
    assert r.status_code == 200 and "releases" not in svc.config_store.raw
    assert len(_events(app)) == 2 and len(_alerts(app)) == 2


# ------------------------------------------------------------------------- item 4: strict admin

def test_strict_admin_refusals(app, client):
    _keys(app)
    good = {"release_order": "local"}
    # protect_admin off and no credential: the GET answers (plain admin), the writes refuse
    assert client.get(GET).status_code == 200
    for path, body in ((CFG, good), (CHECK, None)):
        r = client.post(path, json=body)
        assert r.status_code == 403 and r.json()["code"] == "forbidden", r.text
        assert "admin's sign-in or an admin-scoped key" in r.json()["error"]
        # the operator chat's in-process admin
        r = client.post(path, headers=CHAT, json=body)
        assert r.status_code == 403, r.text
        # an operator key
        r = client.post(path, headers=OP, json=body)
        assert r.status_code == 403, r.text
    assert "releases" not in _svc(app).config_store.raw and not _events(app)
    assert R.last_check(_svc(app)) is None
    # an admin key with protection off: a non-default value is refused (protection_off)
    r = client.post(CFG, headers=ADMIN, json=good)
    assert r.status_code == 409 and r.json()["code"] == "protection_off", r.text
    _protect(app)
    assert client.post(CFG, headers=ADMIN, json=good).status_code == 200


def test_a_non_admin_users_session_is_refused_and_an_admins_session_saves(env):  # noqa: F811
    son, son_h = _signed_in(env, "son")
    assert son.get(GET).status_code == 403
    assert son.post(CFG, headers=son_h, json={"release_order": "local"}).status_code == 403
    assert son.post(CHECK, headers=son_h).status_code == 403
    assert son.get(OPEN).status_code == 200                       # open for everyone
    vic, vic_h = _signed_in(env, "victor")
    r = vic.post(CFG, headers=vic_h, json={"release_order": "local"})
    assert r.status_code == 200, r.text
    ev = [e for e in env["svc"].db.query("SELECT * FROM event_log WHERE source=?", (R.EVENT,))]
    assert ev and json.loads(ev[-1]["detail"])["actor"] == "user:victor from 192.168.0.20"


def test_the_operator_chat_never_sets_it():
    for path in (CFG, CHECK, "/admin/api/releases/anything"):
        why = CRT._admin_path_problem(path, "POST")
        assert "not available from the chat" in why and "Fleet → Setup → Releases" in why
    assert CRT._admin_path_problem(GET, "GET") == ""              # reading it is fine


def test_set_router_config_refuses_the_releases_table(app):
    for path in ("releases.release_github_repo", "releases"):
        with pytest.raises(ChatError) as e:
            CRT.plan_config(_svc(app), {path: "evil/repo"})
        assert "Fleet → Setup → Releases" in str(e.value)


# ------------------------------------------------------------------------- item 5: git servers

def test_a_local_url_of_an_enrolled_git_server_needs_its_fingerprint(app, client):
    _keys(app)
    _enrolled_git_server(app)
    d = client.get(GET).json()
    assert d["git_servers"] == [{"name": "git-lan", "url": "https://git.lan:3000",
                                 "tls_fingerprint": ":".join(["AB"] * 32)}]
    _protect(app)
    r = client.post(CFG, headers=ADMIN, json={**LOCAL, "release_local_fingerprint": FP_B})
    assert r.status_code == 400, r.text
    assert "git-lan" in r.json()["error"] and "release_local_fingerprint" in r.json()["error"]
    # the URL compared without case or a trailing slash; the record's fingerprint saves
    r = client.post(CFG, headers=ADMIN, json={**LOCAL, "release_local_url": "https://GIT.lan:3000/",
                                              "release_local_fingerprint": d["git_servers"][0]
                                              ["tls_fingerprint"]})
    assert r.status_code == 200, r.text
    # a server not yet enrolled (no URL) is not offered
    from foundry_router.git_servers import store_svc
    store_svc(_svc(app)).add("git-new", "", "test")
    assert [g["name"] for g in client.get(GET, headers=ADMIN).json()["git_servers"]] == \
        ["git-lan"]


# ------------------------------------------------------------------------- item 6: rollback

def test_a_rolled_back_config_with_local_loads_with_github_in_effect(tmp_path):
    from tests.conftest import TEST_CONFIG
    from foundry_router.main import create_app
    p = tmp_path / "config.yaml"
    p.write_text(TEST_CONFIG + "\nreleases:\n  release_source: local\n  release_order: local\n"
                 "  release_local_url: https://git.lan:3000\n  release_local_repo: victor/foundry\n"
                 f"  release_local_fingerprint: {FP_A}\n", encoding="utf-8")
    app = create_app(config_path=p, database_path=tmp_path / "t.sqlite")
    with TestClient(app) as c:
        _keys(app)
        _protect(app)
        assert c.get(OPEN).json() == {**_default_answer(), "selected": "local"}
        d = c.get(GET, headers=ADMIN).json()
        assert d["values"]["release_source"] == "local"
        assert d["selected_note"] == "selected local, in effect github in this release"
        assert d["effective"]["mode"] == "github" and len(d["effective"]["sources"]) == 1
        # any save while local is saved is refused until the source is set to github
        r = c.post(CFG, headers=ADMIN, json={"release_order": "github"})
        assert r.status_code == 409 and r.json()["code"] == "not_ready"
        r = c.post(CFG, headers=ADMIN, json={"release_source": "github"})
        assert r.status_code == 200, r.text
        assert app.state.services.config_store.raw["releases"] == {
            "release_order": "local", "release_local_url": "https://git.lan:3000",
            "release_local_repo": "victor/foundry", "release_local_fingerprint": FP_A}
        assert c.get(GET, headers=ADMIN).json()["selected_note"] == ""


# ------------------------------------------------------------------------- item 7: the check

SUMS_A = (f"{'1' * 64}  install/slot.ps1\n{'2' * 64}  install/pins.env\n"
          f"{'3' * 64}  foundry_router-0.whl\n")
SUMS_B = SUMS_A.replace("2" * 64, "4" * 64)
LATEST = json.dumps({"tag_name": f"v{__version__}", "name": "x"})


def _fake(routes, calls):
    async def fetch(url):
        calls.append(url)
        r = routes.get(url)
        if r is None:
            return {"status": 404, "text": "not found"}
        return r
    return fetch


def _github_urls(repo=REPO):
    g = RS.Source("github", "github", repo)
    return g.sums_url(__version__), g.tag_api(f"v{__version__}"), g.latest_api()


def _local_urls():
    lo = RS.Source("local", "forgejo", LOCAL["release_local_repo"],
                   host=LOCAL["release_local_url"])
    return lo.sums_url(__version__), lo.tag_api(f"v{__version__}"), lo.latest_api()


def _inject(monkeypatch, gh_routes, lo_routes, spki=""):
    calls = {"github": [], "local": [], "fps": []}
    gfetch = _fake(gh_routes, calls["github"])
    lfetch = _fake(lo_routes, calls["local"])

    async def pinned(url, fp):
        calls["fps"].append(fp)
        r = await lfetch(url)
        return {**r, "spki_sha256": spki} if spki and "error" not in r else r
    monkeypatch.setattr(R, "fetchers", lambda: (gfetch, pinned))
    return calls


def _save_local(app, client):
    _protect(app)
    r = client.post(CFG, headers=ADMIN, json=LOCAL)
    assert r.status_code == 200, r.text


def test_the_check_github_only_when_no_local_source(app, client, monkeypatch):
    _keys(app)
    gs, gt, gl = _github_urls()
    calls = _inject(monkeypatch, {gs: {"status": 200, "text": SUMS_A},
                                  gl: {"status": 200, "text": LATEST}}, {})
    r = client.post(CHECK, headers=ADMIN)
    assert r.status_code == 200, r.text
    d = r.json()
    assert [s["id"] for s in d["sources"]] == ["github"] and calls["local"] == []
    s = d["sources"][0]
    assert s["result"] == "ok" and s["paths"] == 3 and s["latest"] == f"v{__version__}"
    assert d["release"] == __version__ and isinstance(d["ts"], float)
    assert "sums_equal" not in d and "local_cert_sha256" not in d
    assert calls["github"] == [gs, gs + ".sig", gl]      # v0.181.358 (R2a): SHA256SUMS.sig too
    stored = R.last_check(_svc(app))
    assert stored == d and client.get(GET).json()["check"] == d
    assert "1" * 64 not in _svc(app).db.kv_get(R.LAST_CHECK_KV)  # the sums text is never kept


def test_the_check_equal_and_differing_sums(app, client, monkeypatch):
    _keys(app)
    _save_local(app, client)
    gs, gt, gl = _github_urls()
    ls, lt, ll = _local_urls()
    gh = {gs: {"status": 200, "text": SUMS_A}, gl: {"status": 200, "text": LATEST}}
    # the same sums with CRLF and the binary-mode star: equal
    lo = {ls: {"status": 200, "text": SUMS_A.replace("  ", " *").replace("\n", "\r\n")},
          ll: {"status": 200, "text": LATEST}}
    calls = _inject(monkeypatch, gh, lo)
    d = client.post(CHECK, headers=ADMIN).json()
    assert [s["id"] for s in d["sources"]] == ["github", "local"]
    assert [s["result"] for s in d["sources"]] == ["ok", "ok"]
    assert d["sums_equal"] is True and d["differing"] == [] and d["latest_equal"] is True
    assert d["local_cert_sha256"] == FP_A and set(calls["fps"]) == {FP_A}
    # differing sums: the paths named
    lo[ls] = {"status": 200, "text": SUMS_B}
    lo[ll] = {"status": 200, "text": json.dumps({"tag_name": "v0.181.1"})}
    d = client.post(CHECK, headers=ADMIN).json()
    assert d["sums_equal"] is False and d["differing"] == ["install/pins.env"]
    assert d["latest_equal"] is False and d["sources"][1]["latest"] == "v0.181.1"
    assert all("sums_text" not in s for s in d["sources"])


def test_the_check_local_unreachable_and_pin_mismatch(app, client, monkeypatch):
    _keys(app)
    _save_local(app, client)
    gs, gt, gl = _github_urls()
    ls, lt, ll = _local_urls()
    gh = {gs: {"status": 200, "text": SUMS_A}, gl: {"status": 200, "text": LATEST}}
    _inject(monkeypatch, gh, {ls: {"error": "unreachable", "detail": "ConnectError: refused"}})
    d = client.post(CHECK, headers=ADMIN).json()
    lo = d["sources"][1]
    assert lo["result"] == "unreachable" and "refused" in lo["detail"]
    # an unreachable source names no latest tag: nothing to compare (fix round)
    assert "sums_equal" not in d and "latest_equal" not in d
    _inject(monkeypatch, gh, {ls: {"error": "pin_mismatch", "detail": "the certificate differs"}})
    d = client.post(CHECK, headers=ADMIN).json()
    lo = d["sources"][1]
    assert lo["result"] == "pin_mismatch" and lo["detail"] == "the certificate differs"
    assert "spki_sha256" not in d and "spki_sha256" not in lo
    # a mismatch on the latest call (after the sums) is still a pin mismatch
    _inject(monkeypatch, gh, {ls: {"status": 200, "text": SUMS_A},
                              ll: {"error": "pin_mismatch", "detail": "changed mid-check"}})
    d = client.post(CHECK, headers=ADMIN).json()
    assert d["sources"][1]["result"] == "pin_mismatch" and "sums_equal" not in d
    assert R.last_check(_svc(app))["sources"][1]["result"] == "pin_mismatch"


def test_the_check_no_sums_and_no_release(app, client, monkeypatch):
    _keys(app)
    gs, gt, gl = _github_urls()
    # the release exists but publishes no SHA256SUMS
    _inject(monkeypatch, {gs: {"status": 404, "text": "Not Found"},
                          gt: {"status": 200, "text": "{}"}, gl: {"status": 200, "text": LATEST}},
            {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert s["result"] == "no_sums" and s["latest"] == f"v{__version__}"
    # no release at all
    _inject(monkeypatch, {gs: {"status": 404, "text": "Not Found"},
                          gt: {"status": 404, "text": "{}"}}, {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert s["result"] == "no_release" and s["latest"] == ""
    # GitHub down: unreachable, with the status
    _inject(monkeypatch, {gs: {"status": 502, "text": "bad gateway"}}, {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert s["result"] == "unreachable" and s["detail"] == "HTTP 502"


# ---- the real pinned fetcher against a local TLS server, and the SPKI pin

def _cert(cn="git.lan"):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30)).sign(key, hashes.SHA256()))
    der = cert.public_bytes(serialization.Encoding.DER)
    pem = cert.public_bytes(serialization.Encoding.PEM)
    kpem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())
    spki = key.public_key().public_bytes(serialization.Encoding.DER,
                                         serialization.PublicFormat.SubjectPublicKeyInfo)
    return {"der": der, "pem": pem, "key": kpem,
            "fp": hashlib.sha256(der).hexdigest(),
            "spki": base64.b64encode(hashlib.sha256(spki).digest()).decode()}


@pytest.fixture()
def tls_server(tmp_path):
    c = _cert()
    (tmp_path / "c.pem").write_bytes(c["pem"])
    (tmp_path / "k.pem").write_bytes(c["key"])
    pages = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            p = pages.get(self.path)
            if isinstance(p, tuple):                      # a redirect
                self.send_response(p[0])
                self.send_header("Location", p[1])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = (p if p is not None else "not found").encode()
            self.send_response(200 if p is not None else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(tmp_path / "c.pem"), str(tmp_path / "k.pem"))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield {"url": f"https://127.0.0.1:{srv.server_address[1]}", "pages": pages, **c}
    finally:
        srv.shutdown()
        srv.server_close()


def test_spki_of_a_test_certificate():
    c = _cert()
    assert R.spki_sha256(c["der"]) == c["spki"]
    assert R.spki_sha256(b"not a certificate") == ""


def test_the_real_pinned_fetcher_matches_redirects_and_mismatches(tls_server):
    s = tls_server
    s["pages"]["/o/r/raw/x"] = "hello"
    s["pages"]["/moved"] = (302, "/o/r/raw/x")
    s["pages"]["/away"] = (302, "https://example.invalid/x")
    r = R.pinned_get(s["url"] + "/o/r/raw/x", s["fp"])
    assert r == {"status": 200, "text": "hello", "spki_sha256": s["spki"]}
    r = R.pinned_get(s["url"] + "/moved", ":".join(s["fp"][i:i + 2].upper()
                                                   for i in range(0, 64, 2)))
    assert r["status"] == 200 and r["text"] == "hello"
    r = R.pinned_get(s["url"] + "/away", s["fp"])
    assert r["error"] == "unreachable" and "another host" in r["detail"]
    # Forgejo's sign-in redirect (REQUIRE_SIGNIN_VIEW) is a 401, not its login page's HTML
    s["pages"]["/user/login"] = "<html>sign in</html>"
    s["pages"]["/private"] = (303, "/user/login?redirect_to=%2fprivate")
    assert R.pinned_get(s["url"] + "/private", s["fp"]) == {
        "status": 401, "text": "", "spki_sha256": s["spki"]}
    r = R.pinned_get(s["url"] + "/o/r/raw/x", FP_B)
    assert r["error"] == "pin_mismatch" and s["fp"] in r["detail"]
    assert "spki_sha256" not in r
    r = R.pinned_get("https://127.0.0.1:9/x", s["fp"])
    assert r["error"] == "unreachable"


def test_the_check_through_the_real_pinned_fetcher(app, client, monkeypatch, tls_server):
    _keys(app)
    s = tls_server
    repo = "victor/foundry"
    s["pages"][f"/{repo}/releases/download/v{__version__}/SHA256SUMS"] = SUMS_A
    s["pages"][f"/api/v1/repos/{repo}/releases/latest"] = LATEST
    gs, gt, gl = _github_urls()
    calls = []
    monkeypatch.setattr(R, "github_get", _fake({gs: {"status": 200, "text": SUMS_A},
                                                gl: {"status": 200, "text": LATEST}}, calls))
    _protect(app)
    r = client.post(CFG, headers=ADMIN, json={"release_local_url": s["url"],
                                              "release_local_repo": repo,
                                              "release_local_fingerprint": s["fp"]})
    assert r.status_code == 200, r.text
    d = client.post(CHECK, headers=ADMIN).json()
    assert [x["result"] for x in d["sources"]] == ["ok", "ok"], d
    assert d["sums_equal"] is True and d["latest_equal"] is True
    assert d["spki_sha256"] == s["spki"] and d["sources"][1]["spki_sha256"] == s["spki"]
    # a certificate other than the saved one: pin_mismatch, never unreachable, no pin kept
    r = client.post(CFG, headers=ADMIN, json={"release_local_fingerprint": FP_B})
    assert r.status_code == 200
    d = client.post(CHECK, headers=ADMIN).json()
    assert d["sources"][1]["result"] == "pin_mismatch" and "spki_sha256" not in d
    assert d["sources"][0]["result"] == "ok"


def test_the_spki_reaches_the_open_answer_once_readers_are_ready(app, client, monkeypatch):
    # both in local order lists the local source with its pin, and
    # only while the last check saw the certificate the saved fingerprint names
    _keys(app)
    _protect(app)
    _svc(app).config_store.save(lambda raw: raw.__setitem__("releases", {
        "release_source": "both", "release_order": "local", **LOCAL}))
    ls, lt, ll = _local_urls()
    gs, gt, gl = _github_urls()
    _inject(monkeypatch, {gs: {"status": 200, "text": SUMS_A}},
            {ls: {"status": 200, "text": SUMS_A}}, spki="c3BraQ==")
    assert client.post(CHECK, headers=ADMIN).json()["spki_sha256"] == "c3BraQ=="
    o = client.get(OPEN).json()
    assert o["mode"] == "both" and o["compare_sums"] is True
    assert [x["id"] for x in o["sources"]] == ["local", "github"]
    assert o["sources"][0]["spki_sha256"] == "c3BraQ==" and o["sources"][0]["cert_sha256"] == FP_A
    assert o["sources"][0]["raw_base"] == \
        f"https://git.lan:3000/victor/foundry/raw/tag/v{__version__}/"
    # a new fingerprint: the old check's pin is not this certificate's
    _svc(app).config_store.save(
        lambda raw: raw["releases"].__setitem__("release_local_fingerprint", FP_B))
    assert client.get(OPEN).json()["sources"][0]["spki_sha256"] == ""


# ------------------------------------------------------------------------- restore, route classes

def test_a_config_restore_keeps_the_release_source(app, client, monkeypatch):
    """v0.181.357 (fix round): a restore never changes releases: (it decides what code every
    machine runs); the answer says so and no release_source_changed event is logged."""
    monkeypatch.setattr(RS, "REPO_READY", True)
    _keys(app)
    _protect(app)
    svc = _svc(app)
    vid = svc.config_history.versions()[0]["id"]                   # with the keys, default releases
    new = "someone/fork"
    assert client.post(CFG, headers=ADMIN, json={"release_github_repo": new,
                                                 "confirm_github_repo": new}).status_code == 200
    assert len(_events(app)) == 1 and len(_alerts(app)) == 1
    r = client.post(f"/admin/api/config/versions/{vid}/restore", headers=ADMIN)
    assert r.status_code == 200, r.text
    assert svc.config_store.raw["releases"] == {"release_github_repo": new}
    assert RS.selected(svc.config_store.config)["release_github_repo"] == new
    assert "releases" in r.json()["releases_kept"] and "Fleet → Setup → Releases" in \
        r.json()["releases_kept"]
    assert "releases" not in r.json()["sections"]
    assert len(_events(app)) == 1 and len(_alerts(app)) == 1
    # a restore whose version holds the same releases: no releases_kept, nothing logged
    vid2 = svc.config_history.versions()[0]["id"]
    r = client.post(f"/admin/api/config/versions/{vid2}/restore", headers=ADMIN)
    assert r.status_code == 200 and "releases_kept" not in r.json()
    assert len(_events(app)) == 1


def test_every_new_route_is_classified(app):
    assert RC.classify(GET) == RC.classify(CFG) == RC.classify(CHECK) == "admin"
    assert RC.classify(OPEN) == "open" and OPEN in RC.OPEN
    assert client_auth.scope_for(OPEN) is None
    table = {p: c for p, _, c in RC.table(app)}
    for p in (GET, CFG, CHECK, OPEN):
        assert table.get(p), p
