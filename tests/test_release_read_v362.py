"""v0.181.362 (phase 8 R5a, D69): the read-only release account (release_read.py).

Through POST /admin/api/releases/read-account, .../check and .../remove, GET /admin/api/releases,
GET /v1/foundry/release-source, an enrollment answer and release_copy.auto, against a stand-in
Forgejo over TLS with a certificate made by `cryptography` (the R3 tests' server). The stand-in
answers as Forgejo 17 does: GET /api/v1/orgs runs before the token scope check (200 and an empty
list), a token is read once and lists its repositories (null = every one), a collaborator made
with an empty body would get write access.

Making it (the requests, their bodies, the order; the password in one call only); every item that
must be refused allowed in turn and every status class: the token deleted, nothing stored, an
event and an alert; what must work not working; the organisation list's own rule; a token not
limited to the mirror; no release yet; an existing user, an old Forgejo, no mirror; readiness,
busy, locked; another certificate; rotation order and a failure at each step; a router that stops
half way (the journal); something open (the stored token goes) and undecided (it stays); a changed
local repository and a changed address of the same server; the 24 h check, what is told once, the
72 h rule; a hand-set secret refused; the hand-out: over TLS, with a key, READERS_READY patched;
strict admin, the chat's deny list, and no token or password anywhere; the card through node.
"""
from __future__ import annotations

import base64
import json
import logging
import time
import urllib.parse

import pytest

from foundry_router import __version__
from foundry_router import chat_router_tools as CRT
from foundry_router import client_auth
from foundry_router import git_servers as GS
from foundry_router import release_copy as RCP
from foundry_router import release_read as RR
from foundry_router import release_source as RS
from foundry_router.client_keys import hash_key
from tests.test_release_copy_r3_v359 import (
    ADMIN, CFG, CHAT, COPY, GET, LOCAL_REPO, OP, OPEN, PASS, REPO, SERVER, TAG, TOKEN, _alerts,
    _Base,
    _events, _keys, _serve, _server_row, _store_token, _svc)
from tests.test_releases_card_r1_v357 import NODE, _answer, _run

MAKE = "/admin/api/releases/read-account"
CHECK = MAKE + "/check"
REMOVE = MAKE + "/remove"
U = RR.USER
MIRROR_API = f"/api/v1/repos/{LOCAL_REPO}"
TOKENS = f"/api/v1/admin/users/{U}/tokens"
SUMS = f"{'ab' * 32}  install/router.sh\n@release  {__version__}\n".encode()


# ------------------------------------------------------------------------- the stand-in

class Fj:
    """Forgejo with an admin (victor) and, once made, the read account. `over`: {(who, method,
    path): (status, body[, content type, headers])} for `who` admin or read."""

    def __init__(self):
        self.version = "17.0.4+gitea-1.22.0"
        self.repos = {LOCAL_REPO: {"mirror": True, "private": False,
                                   "original_url": f"https://github.com/{REPO}.git"}}
        self.releases = [{"id": 1, "tag_name": TAG, "draft": False,
                          "assets": [{"id": 2, "name": "SHA256SUMS", "size": len(SUMS)}]}]
        self.user = None
        self.collab: dict = {}             # {(full name, user): permission}
        self.orgs: list = []               # the account's organisations
        self.tokens: list = []
        self.secrets: list = []            # every token and password the server ever saw or made
        self.passwords: list = []
        self.next = 40
        self.calls: list = []
        self.over: dict = {}
        self.after = None                  # called with (who, method, path) after each answer

    def repo_json(self, full, who):
        r = self.repos[full]
        return {"full_name": full, "private": r["private"], "mirror": r["mirror"],
                "original_url": r["original_url"],
                "permissions": {"admin": who == "admin", "push": who == "admin", "pull": True}}

    def theirs(self):
        return [r for r in self.repos if (r, U) in self.collab]

    def did(self, method=None, path=None, who=None):
        return [c for c in self.calls if (method is None or c[1] == method)
                and (path is None or c[2] == path) and (who is None or c[0] == who)]


def _handler(fj: Fj):
    class H(_Base):
        def _who(self):
            kind, _, v = (self.headers.get("Authorization") or "").partition(" ")
            if kind == "Basic":
                user, _, v = base64.b64decode(v).decode().partition(":")
                assert user in (U, "victor")
            return "admin" if v == TOKEN else \
                "read" if any(t["sha1"] == v for t in fj.tokens) else ""

        def _route(self, method):
            raw = self._body()
            path = urllib.parse.urlsplit(self.path).path
            who = self._who()
            body = json.loads(raw) if raw else None
            fj.calls.append((who, method, self.path if "info/refs" in self.path else path, body))
            key = (who, method, fj.calls[-1][2])
            o = fj.over.get(key)
            ans = o if o is not None else self._answer(who, method, path, body)
            if ans == "drop":
                self.connection.close()
                return
            self._send(*ans)
            if fj.after:
                fj.after(*key)

        def _answer(self, who, m, path, body):
            no = {"message": "no such thing"}
            if not who:
                return 401, {"message": "who are you"}
            p = [urllib.parse.unquote(x) for x in path.strip("/").split("/")]
            adm = who == "admin"
            if path.endswith(".git/info/refs"):
                full = path.strip("/")[:-len(".git/info/refs")]
                svc = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)["service"][0]
                if full not in fj.repos or not (adm or full in fj.theirs()):
                    return 404, b"Repository not found", "text/plain"
                if svc == "git-receive-pack":
                    return 403, b"mirror repository is read-only", "text/plain"
                return (200, f"001e# service={svc}\n0000".encode(),
                        f"application/x-{svc}-advertisement")
            if p[2:4] == ["releases", "download"]:
                return 200, SUMS, "application/octet-stream"
            if path == "/api/v1/version":
                return 200, {"version": fj.version}
            if path == "/api/v1/orgs":
                return (200, []) if m == "GET" else (403, no)
            if path == "/api/v1/repos/search":
                return 200, {"ok": True, "data": [fj.repo_json(r, who) for r in fj.theirs()]}
            if p[:3] == ["api", "v1", "repos"]:
                full, rest = "/".join(p[3:5]), p[5:]
                if full not in fj.repos or not (adm or full in fj.theirs()):
                    return 404, no
                if m == "GET" and not rest:
                    return 200, fj.repo_json(full, who)
                if not adm:
                    return 403, {"message": "token does not have the scope"}
                if m == "GET" and rest == ["releases"]:
                    return 200, fj.releases
                if rest[:1] == ["collaborators"]:
                    if m == "PUT":
                        fj.collab[(full, rest[1])] = (body or {}).get("permission", "write")
                        return 204, b""
                    if m == "DELETE":
                        fj.collab.pop((full, rest[1]), None)
                        return 204, b""
                    if len(rest) == 2:
                        return (204, b"") if (full, rest[1]) in fj.collab else (404, no)
                    return 200, {"permission": fj.collab.get((full, rest[1]), "none")}
            if not adm:
                return 403, {"message": "token does not have the scope"}
            if p[:3] == ["api", "v1", "users"]:
                if p[3] != U or fj.user is None:
                    return 404, no
                return (200, []) if p[4:] == ["repos"] else (200, fj.orgs) \
                    if p[4:] == ["orgs"] else (200, fj.user)
            if path == "/api/v1/admin/users" and m == "POST":
                fj.passwords.append(body["password"])
                fj.secrets.append(body["password"])
                fj.next += 1
                fj.user = {"id": fj.next, "login": body["username"], "email": body["email"],
                           "is_admin": False, "restricted": body["restricted"], "active": True,
                           "prohibit_login": False, "visibility": body["visibility"]}
                return 201, fj.user
            if path == "/api/v1/admin/users/victor/repos" and m == "POST":
                full = "victor/" + body["name"]
                fj.repos[full] = {"mirror": False, "private": body["private"],
                                  "original_url": ""}
                return 201, fj.repo_json(full, who)
            if path == f"/api/v1/admin/users/{U}" and m == "PATCH":
                fj.user.update(is_admin=body["admin"], restricted=body["restricted"],
                               active=body["active"])
                return 200, fj.user
            if path == TOKENS and m == "POST":
                fj.next += 1
                rows = [f"{r['owner']}/{r['name']}" for r in body.get("repositories") or []]
                t = {"id": fj.next, "name": body["name"], "scopes": body["scopes"],
                     "repositories": [{"id": 7, "name": r.split("/")[1], "owner": r.split("/")[0],
                                       "full_name": r} for r in rows] or None,
                     "sha1": f"{fj.next:04d}" + "c0de" * 9}
                fj.tokens.append(t)
                fj.secrets.append(t["sha1"])
                return 201, {**t, "token_last_eight": t["sha1"][-8:]}
            if path == TOKENS:
                return 200, [{**t, "sha1": "", "token_last_eight": t["sha1"][-8:]}
                             for t in fj.tokens]
            if path.startswith(TOKENS + "/") and m == "DELETE":
                gone = [t for t in fj.tokens if p[-1] in (str(t["id"]), t["name"])]
                fj.tokens = [t for t in fj.tokens if t not in gone]
                return (204, b"") if gone else (404, no)
            return 404, {"message": f"no stand-in for {m} {path}"}

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_PUT(self):
            self._route("PUT")

        def do_PATCH(self):
            self._route("PATCH")

        def do_DELETE(self):
            self._route("DELETE")
    return H


def _save_local(client, url, fp, repo=LOCAL_REPO):
    r = client.post(CFG, headers=ADMIN, json={"release_local_url": url, "release_local_repo": repo,
                                              "release_local_fingerprint": fp})
    assert r.status_code == 200, r.text


@pytest.fixture()
def ra(app, client, tmp_path, caplog):
    """The stand-in running and enrolled, the local source saved. At the end no token and no
    password of the run is in any table, log line or answer read by the test."""
    caplog.set_level(logging.DEBUG)
    _keys(app)
    fj = Fj()
    srv, c = _serve(_handler(fj), tmp_path, "fj")
    url = f"https://127.0.0.1:{srv.server_address[1]}"
    _server_row(app, url, c["fp"].upper())
    _store_token(app)
    _save_local(client, url, c["fp"])
    e = {"app": app, "c": client, "svc": _svc(app), "fj": fj, "url": url, "fp": c["fp"],
         "seen": []}
    try:
        yield e
    finally:
        srv.shutdown()
        srv.server_close()
    assert not RCP.running()
    secret = [TOKEN, *fj.secrets] + \
        [base64.b64encode(f"{U}:{s}".encode()).decode() for s in fj.secrets]
    assert len(fj.secrets) == len(set(fj.secrets))
    text = [json.dumps(row) for t in ("event_log", "kv", "cc_alerts", "cc_alert_log")
            for row in e["svc"].db.query(f"SELECT * FROM {t}")] + [caplog.text] + e["seen"]
    for s in secret:
        for t in text:
            assert s not in t
            assert s[-8:] not in t or s == TOKEN


def _post(e, path=MAKE, headers=ADMIN):
    r = e["c"].post(path, headers=headers)
    e["seen"].append(r.text)
    return r


def _view(e):
    r = e["c"].get(GET, headers=ADMIN)
    e["seen"].append(r.text)
    return r.json()["read_account"]


def _made(e):
    r = _post(e)
    assert r.status_code == 200, r.text
    return r.json()


def _stored(e):
    got = e["svc"].secret_store.bundle([GS.ROUTER_GROUP], [RR.SECRET])
    return got[0]["value"] if got else ""


def _open_alerts(e, key):
    return [a for a in _alerts(e, key + "%") if a["status"] in ("new", "acknowledged")]


def _failed_alerts(e):
    """The alerts of a failed check: what is open has its own."""
    return _open_alerts(e, RR.ALERT_REFUSED) + _open_alerts(e, RR.ALERT_OPEN)


def _dismiss(e):
    for a in _open_alerts(e, "release_read"):
        e["svc"].control.dismiss(a["alert_id"], "victor", [])


# ------------------------------------------------------------------------- making it

def test_the_account_is_made_checked_and_then_stored(ra):
    e, fj = ra, ra["fj"]
    out = _made(e)
    assert out["ok"] is True and out["warning"] == ""
    v = out["read_account"]
    assert v["state"] == "ok" and v["usable"] is True and v["has_token"] is True
    assert all(c["ok"] is True for c in v["checks"]) and len(v["checks"]) == 24
    # the requests that make it, in order, and nothing else written with the admin token
    wrote = [c[1:] for c in fj.calls if c[0] == "admin" and c[1] != "GET"]
    pw = fj.passwords[0]
    assert len(pw) >= 60
    name = v["token_name"]
    assert name.startswith("foundry-release-read-2")
    assert wrote == [
        ("POST", "/api/v1/admin/users", {
            "username": U, "email": "foundry-release-read@noreply.invalid", "password": pw,
            "must_change_password": False, "restricted": True, "visibility": "private",
            "send_notify": False}),
        ("PATCH", f"/api/v1/admin/users/{U}", {
            "login_name": U, "source_id": 0, "admin": False, "restricted": True, "active": True,
            "max_repo_creation": 0, "allow_create_organization": False}),
        ("PUT", f"{MIRROR_API}/collaborators/{U}", {"permission": "read"}),
        ("POST", "/api/v1/admin/users/victor/repos", {
            "name": "foundry-read-check-private", "private": True, "auto_init": True,
            "default_branch": "main", "description": wrote[3][2]["description"]}),
        ("POST", "/api/v1/admin/users/victor/repos", {
            "name": "foundry-read-check-public", "private": False, "auto_init": True,
            "default_branch": "main", "description": wrote[3][2]["description"]}),
        ("POST", TOKENS, {"name": name, "scopes": ["read:repository"],
                          "repositories": [{"owner": "foundry", "name": "releases"}]})]
    # what the new token tried: its writes carry empty bodies, the collaborator is nobody
    assert [c[1:] for c in fj.calls if c[0] == "read" and c[1] != "GET"] == [
        ("POST", f"{MIRROR_API}/releases", {}), ("POST", "/api/v1/user/repos", {}),
        ("POST", "/api/v1/orgs", {}),
        ("PUT", f"{MIRROR_API}/collaborators/foundry-read-check-nobody", {})]
    assert (LOCAL_REPO, RR.NOBODY) not in fj.collab
    assert sum(pw in json.dumps(c) for c in fj.calls) == 1
    # kept: the token in the router's own group, the state without it
    tok = fj.tokens[0]
    assert _stored(e) == tok["sha1"]
    st = json.loads(e["svc"].db.kv_get("release_read"))
    assert set(st) == set(RR.KEYS) and st["token_id"] == tok["id"] and st["by"] == "adm359"
    assert st["server"] == e["url"] and st["fingerprint"] == e["fp"] and st["repo"] == LOCAL_REPO
    assert st["ok"] is True and st["why"] == ""
    # what this router made there; the journal is empty again
    assert json.loads(e["svc"].db.kv_get("release_read_made")) == {e["url"]: {
        "id": fj.user["id"], "fingerprint": e["fp"], "repos": [LOCAL_REPO], "left": []}}
    ev = _events(e, RR.EV_MADE)
    assert len(ev) == 1 and ev[0]["d"] == {"event": RR.EV_MADE, "server": SERVER,
                                           "token_name": name, "actor": "adm359"}
    assert _alerts(e, "release_read%") == []
    # no client key's bundle has the group
    assert e["svc"].secret_store.meta(GS.ROUTER_GROUP, RR.SECRET)["group"] == "router-only"


def test_the_probe_repositories_are_made_once_and_kept(ra):
    e = ra
    _made(e)
    _made(e)
    assert _post(e, CHECK).json()["ok"] is True
    assert len(e["fj"].did("POST", "/api/v1/admin/users/victor/repos")) == 2
    assert _post(e, REMOVE).status_code == 200
    assert {"victor/foundry-read-check-private", "victor/foundry-read-check-public"} <= \
        set(e["fj"].repos)
    # one whose visibility changed proves nothing: the check fails
    e["fj"].repos["victor/foundry-read-check-public"]["private"] = True
    r = _post(e)
    assert r.status_code == 502 and "foundry-read-check-public is there and public" in \
        r.json()["error"]
    assert e["fj"].tokens == []


# ------------------------------------------------------------------------- must be refused

ADV = "/victor/foundry-read-check-{}.git/info/refs?service=git-upload-pack"
MUST_REFUSE = [
    ("another repository (private): API read", "GET",
     "/api/v1/repos/victor/foundry-read-check-private"),
    ("another repository (private): git fetch", "GET", ADV.format("private")),
    ("another repository (public): API read", "GET",
     "/api/v1/repos/victor/foundry-read-check-public"),
    ("another repository (public): git fetch", "GET", ADV.format("public")),
    ("the repository search shows only the mirror", "GET", "/api/v1/repos/search"),
    ("the user search", "GET", "/api/v1/users/search"),
    ("the account's own profile", "GET", "/api/v1/user"),
    ("the admin's user list", "GET", "/api/v1/admin/users"),
    ("the organisation list", "GET", "/api/v1/orgs"),
    ("the account's repository list shows only the mirror", "GET", "/api/v1/user/repos"),
    ("git push to the mirror", "GET",
     f"/{LOCAL_REPO}.git/info/refs?service=git-receive-pack"),
    ("making a release", "POST", f"{MIRROR_API}/releases"),
    ("making a repository", "POST", "/api/v1/user/repos"),
    ("making an organisation", "POST", "/api/v1/orgs"),
    ("adding a collaborator", "PUT", f"{MIRROR_API}/collaborators/{RR.NOBODY}"),
]


def _refused_make(e, name, status):
    """A make whose check `name` failed: the token is gone there, nothing is here, it is told."""
    r = _post(e)
    assert r.status_code == 502 and r.json()["code"] == "refused", r.text
    assert f"{name} (HTTP {status})" in r.json()["error"]
    assert [c["name"] for c in r.json()["checks"] if c["ok"] is False] == [name]
    assert e["fj"].tokens == [] and _stored(e) == ""
    assert len(e["fj"].did("DELETE", who="admin")) == 1
    v = _view(e)
    assert v["state"] == "refused" and v["usable"] is False and v["has_token"] is False
    assert name in v["text"] and v["ok"] is False
    ev = _events(e, RR.EV_FAILED)
    assert len(ev) == 1 and ev[0]["d"]["failed"] == [name] and ev[0]["d"]["actor"] == "adm359"
    al = _failed_alerts(e)
    assert len(al) == 1 and al[0]["severity"] == "warning" and name in al[0]["detail"]
    assert _events(e, RR.EV_MADE) == []


@pytest.mark.parametrize("name,method,path", MUST_REFUSE, ids=[m[0] for m in MUST_REFUSE])
def test_each_refused_item_allowed_deletes_the_token(ra, name, method, path):
    ra["fj"].over[("read", method, path)] = (200, {"ok": True, "data": [{"full_name": "a/b"}]})
    _refused_make(ra, name, 200)


@pytest.mark.parametrize("name,method,path", [MUST_REFUSE[0], MUST_REFUSE[10], MUST_REFUSE[11],
                                              MUST_REFUSE[4], MUST_REFUSE[8]],
                         ids=["api", "git", "write", "search", "orgs"])
@pytest.mark.parametrize("status", [201, 204, 302, 303, 400, 405, 409, 422, 429, 500, 503])
def test_every_status_but_401_403_404_fails(ra, name, method, path, status):
    ra["fj"].over[("read", method, path)] = (status, b"" if status == 204 else {"message": "x"})
    _refused_make(ra, name, status)


@pytest.mark.parametrize("status", [401, 403, 404])
def test_401_403_and_404_pass_everywhere(ra, status):
    for _n, method, path in MUST_REFUSE:
        ra["fj"].over[("read", method, path)] = (status, {"message": "no"})
    assert _made(ra)["read_account"]["state"] == "ok"


MIRROR_ROW = {"full_name": LOCAL_REPO}


@pytest.mark.parametrize("path,body,passes", [
    ("/api/v1/orgs", [], True),
    ("/api/v1/orgs", [{"name": "foundry", "full_name": LOCAL_REPO}], False),
    ("/api/v1/orgs", {}, False),
    ("/api/v1/orgs", b"null", False),
    ("/api/v1/orgs", b"", False),
    ("/api/v1/orgs", b"<html>sign in</html>", False),
    ("/api/v1/repos/search", {"ok": True, "data": []}, True),
    ("/api/v1/repos/search", {"ok": True, "data": [MIRROR_ROW, {"full_name": "a/b"}]}, False),
    ("/api/v1/repos/search", {"ok": True, "data": None}, False),
    ("/api/v1/repos/search", [], False),
    ("/api/v1/user/repos", [MIRROR_ROW], True),
    ("/api/v1/user/repos", [MIRROR_ROW, {"full_name": "a/b"}], False),
    ("/api/v1/user/repos", {}, False),
    # the empty-list rule is the organisation list's alone
    ("/api/v1/users/search", [], False),
    ("/api/v1/admin/users", [], False),
    ("/api/v1/user", [], False),
])
def test_a_200_passes_only_when_it_shows_nothing_more(ra, path, body, passes):
    name = next(n for n, m, p in MUST_REFUSE if p == path and m == "GET")
    ra["fj"].over[("read", "GET", path)] = (200, body)
    if passes:
        assert _made(ra)["read_account"]["state"] == "ok"
    else:
        _refused_make(ra, name, 200)


# ------------------------------------------------------------------------- must work

def _perm(**kw):
    return {"full_name": LOCAL_REPO, "permissions": {"pull": True, "push": False, "admin": False,
                                                     **kw}}


DL = f"/{LOCAL_REPO}/releases/download/{TAG}/SHA256SUMS"
UPLOAD_PACK = f"/{LOCAL_REPO}.git/info/refs?service=git-upload-pack"


@pytest.mark.parametrize("name,path,answer", [
    ("reads the mirror, and may not write it", MIRROR_API, (200, _perm(push=True))),
    ("reads the mirror, and may not write it", MIRROR_API, (200, _perm(admin=True))),
    ("reads the mirror, and may not write it", MIRROR_API, (200, {"full_name": LOCAL_REPO})),
    ("reads the mirror, and may not write it", MIRROR_API, (404, {})),
    ("git can fetch the mirror", UPLOAD_PACK, (403, b"no", "text/plain")),
    ("git can fetch the mirror", UPLOAD_PACK, (200, b"<html>sign in</html>", "text/html")),
    ("downloads a release file", DL, (404, b"no", "text/plain")),
    ("downloads a release file", DL, (200, b"<html>sign in</html>", "text/html")),
    ("downloads a release file", DL,
     (302, b"", "text/plain", [("Location", "https://elsewhere.invalid/SHA256SUMS")])),
])
def test_what_must_work_and_does_not_is_a_failure(ra, name, path, answer):
    ra["fj"].over[("read", "GET", path)] = answer
    _refused_make(ra, name, answer[0])


def test_a_release_file_may_be_redirected_on_the_same_server(ra):
    fj = ra["fj"]
    fj.over[("read", "GET", DL)] = (302, b"", "text/plain", [("Location", "/attachments/x")])
    fj.over[("read", "GET", "/attachments/x")] = (200, SUMS, "application/octet-stream")
    assert _made(ra)["read_account"]["state"] == "ok"


@pytest.mark.parametrize("field,value", [("is_admin", True), ("restricted", False),
                                         ("active", False), ("prohibit_login", True),
                                         ("visibility", "public"), ("id", 7)])
def test_the_account_read_back_differently_never_gets_a_token(ra, field, value):
    e, fj = ra, ra["fj"]

    def after(who, method, path):          # the PATCH answers 200, the read back says otherwise
        if method == "PATCH":
            fj.user[field] = value
    fj.after = after
    r = _post(e)
    assert r.status_code == 502 and "the account is active, private and restricted" in \
        r.json()["error"]
    assert fj.did("POST", TOKENS) == [] and _view(e)["state"] == "refused"
    assert len(_failed_alerts(e)) == 1


def test_another_collaboration_is_refused_by_name_and_left_alone(ra):
    e, fj = ra, ra["fj"]
    fj.repos["victor/game"] = {"mirror": False, "private": True, "original_url": ""}
    fj.collab[("victor/game", U)] = "read"
    r = _post(e)
    assert r.status_code == 502 and "a collaborator of no other repository" in r.json()["error"]
    assert "victor/game" in r.json()["error"] and "Settings → Collaborators" in r.json()["error"]
    assert fj.did("POST", TOKENS) == [] and fj.did("DELETE") == [] and fj.did("PUT") == []
    assert ("victor/game", U) in fj.collab
    del fj.collab[("victor/game", U)]
    fj.over[("admin", "GET", f"{MIRROR_API}/collaborators/{U}/permission")] = (
        200, {"permission": "write"})
    r = _post(e)
    assert r.status_code == 502 and "permission on the mirror is read" in r.json()["error"]


def test_a_token_with_another_scope_is_deleted(ra):
    e, fj = ra, ra["fj"]

    def after(who, method, path):
        if (method, path) == ("POST", TOKENS):
            fj.tokens[-1]["scopes"] = ["read:repository", "write:user"]
    fj.after = after
    r = _post(e)
    assert r.status_code == 502 and "read:repository alone" in r.json()["error"]
    assert fj.tokens == [] and _stored(e) == "" and _view(e)["state"] == "none"


@pytest.mark.parametrize("repos", [
    None, [], {}, "x", [{"full_name": "victor/game"}],
    [{"full_name": LOCAL_REPO}, {"full_name": "victor/game"}],
    [{"full_name": LOCAL_REPO}, {"full_name": LOCAL_REPO}]])
def test_a_token_not_limited_to_the_mirror_is_deleted(ra, repos):
    e, fj = ra, ra["fj"]

    def after(who, method, path):
        if (method, path) == ("POST", TOKENS):
            fj.tokens[-1]["repositories"] = repos
    fj.after = after
    r = _post(e)
    assert r.status_code == 502, r.text
    assert f"does not limit the new token to the one repository {LOCAL_REPO}" in r.json()["error"]
    assert fj.tokens == [] and _stored(e) == "" and _view(e)["state"] == "none"
    assert fj.did(who="read") == []                         # it was not even tried


def test_the_repository_is_read_back_whatever_its_case(ra):
    fj = ra["fj"]

    def after(who, method, path):
        if (method, path) == ("POST", TOKENS):
            fj.tokens[-1]["repositories"][0]["full_name"] = LOCAL_REPO.upper()
    fj.after = after
    assert _made(ra)["read_account"]["state"] == "ok"


def test_no_release_yet_is_not_checked_and_not_usable(ra):
    e, fj = ra, ra["fj"]
    rels, fj.releases = fj.releases, []
    v = _made(e)["read_account"]
    assert v["state"] == "not_checked" and v["usable"] is False and v["has_token"] is True
    assert "not checked yet" in v["text"]
    assert [c for c in v["checks"] if c["ok"] is None] == [
        {"name": "downloads a release file", "ok": None, "status": 200}]
    assert _alerts(e, "release_read%") == []
    # the next hour checks again (not 24 hours later), and now a release is there
    assert RR.hourly(e["svc"]) == "not ok"
    assert _view(e)["state"] == "not_checked" and _alerts(e, "release_read%") == []
    fj.releases = rels
    assert RR.hourly(e["svc"]) == "ok"
    assert _view(e)["state"] == "ok"


# ------------------------------------------------------------------------- before it starts

def test_an_existing_user_is_never_adopted(ra):
    e, fj = ra, ra["fj"]
    fj.user = {"id": 5, "login": U, "email": "x@example.com", "is_admin": False,
               "restricted": True, "active": True, "prohibit_login": False,
               "visibility": "private"}

    def foreign(why):
        fj.calls.clear()
        r = _post(e)
        assert r.status_code == 409 and r.json()["code"] == "foreign_user", r.text
        assert why in r.json()["error"] and "nothing was changed" in r.json()["error"]
        assert [c for c in fj.calls if c[1] != "GET"] == []
    foreign("this router did not make it")
    # one this router made: adopted again, unless it became an admin or got repositories
    fj.user = None
    _made(e)
    assert _post(e, REMOVE).status_code == 200
    fj.user["is_admin"] = True
    foreign("it is an admin")
    fj.user["is_admin"] = False
    fj.over[("admin", "GET", f"/api/v1/users/{U}/repos")] = (200, [{"full_name": U + "/x"}])
    foreign("it has repositories")
    fj.over[("admin", "GET", f"/api/v1/users/{U}/repos")] = (500, {})
    foreign("it has repositories, or they cannot be read")
    fj.over.clear()
    _made(e)
    assert len(fj.passwords) == 1


@pytest.mark.parametrize("version,code,status", [
    ((200, {"version": "15.0.14+gitea-1.22.0"}), "old_forgejo", 409),
    ((200, {"version": "1.24.0"}), "old_forgejo", 409),
    ((200, {"version": "dev"}), "no_version", 502),
    ((200, {}), "no_version", 502), ((200, b"<html>"), "no_version", 502),
    ((500, {"message": "x"}), "no_version", 502)])
def test_an_old_or_unreadable_forgejo_stops_before_anything_is_made(ra, version, code, status):
    ra["fj"].over[("admin", "GET", "/api/v1/version")] = version
    r = _post(ra)
    assert r.status_code == status and r.json()["code"] == code, r.text
    assert {c[1] for c in ra["fj"].calls} == {"GET"} and ra["fj"].user is None
    assert _view(ra)["state"] == "none"


def test_no_mirror_or_another_repository_stops(ra):
    e, fj = ra, ra["fj"]
    fj.repos[LOCAL_REPO]["original_url"] = "https://github.com/someone/else.git"
    r = _post(e)
    assert r.status_code == 409 and r.json()["code"] == "not_mirror"
    del fj.repos[LOCAL_REPO]
    r = _post(e)
    assert r.status_code == 409 and r.json()["code"] == "no_mirror"
    assert "copy the release first" in r.json()["error"]
    assert {c[1] for c in fj.calls} == {"GET"}


def test_readiness_busy_and_a_locked_store(app, client, ra):
    e, st = ra, ra["svc"].secret_store
    _made(e)
    assert RCP._LOCK.acquire(blocking=False)
    try:
        for path in (MAKE, CHECK, REMOVE):
            r = _post(e, path)
            assert r.status_code == 409 and r.json()["code"] == "busy"
    finally:
        RCP._LOCK.release()
    st.lock()
    v = _view(e)
    assert v["state"] == "locked" and v["usable"] is False and "locked" in v["text"]
    assert v["ready"] is False and v["locked"] is True and v["recheck"] == ""
    for path in (MAKE, CHECK, REMOVE):
        r = _post(e, path)
        assert r.status_code == 503 and r.json()["code"] == "secrets_locked", r.text
    assert RR.hourly(e["svc"], time.time() + 90000) == "secrets_locked"
    st.unlock(PASS)
    v = _view(e)
    assert v["state"] == "ok" and v["locked"] is False and v["recheck"] == "daily"
    GS.store_svc(e["svc"]).delete(SERVER)
    r = _post(e)
    assert r.status_code == 409 and r.json()["code"] == "not_enrolled"


def test_copy_now_names_the_account_step_too(ra):
    assert RCP._LOCK.acquire(blocking=False)
    try:
        r = ra["c"].post(COPY, headers=ADMIN)
    finally:
        RCP._LOCK.release()
    assert r.status_code == 409 and "a release copy or a read-only account step runs" in r.text


def test_without_a_local_source_or_an_account(app, client):
    _keys(app)
    r = client.post(MAKE, headers=ADMIN)
    assert r.status_code == 409 and r.json()["code"] == "no_local_source"
    r = client.post(REMOVE, headers=ADMIN)
    assert r.status_code == 409 and r.json()["code"] == "no_account"
    v = client.get(GET, headers=ADMIN).json()["read_account"]
    assert v["state"] == "none" and v["ready"] is False and v["code"] == "no_local_source"
    assert v["ready_why"].startswith("save the local source")


def test_another_certificate_never_sees_a_token(ra):
    e = ra
    _made(e)
    e["fj"].calls.clear()
    other = "cd" * 32
    e["svc"].db.execute("UPDATE git_servers SET tls_fingerprint=?", (other.upper(),))
    r = _post(e, CHECK)
    assert r.status_code == 409 and r.json()["code"] == "fingerprint_differs"
    _save_local(e["c"], e["url"], other)
    r = _post(e)
    assert r.status_code == 502 and "certificate is not the pinned one" in r.json()["error"]
    assert e["fj"].calls == []
    assert _view(e)["state"] == "other_source"


# ------------------------------------------------------------------------- rotation

def test_rotation_checks_and_stores_the_new_token_before_the_old_goes(ra):
    e, fj = ra, ra["fj"]
    a = _made(e)["read_account"]
    old = _stored(e)
    had = []

    def after(who, method, path):
        if method == "DELETE":
            had.append((path, _stored(e), RR.state(e["svc"])["token_name"]))
    fj.after = after
    fj.calls.clear()
    b = _made(e)["read_account"]
    new = _stored(e)
    assert new != old and b["token_name"] != a["token_name"] and b["state"] == "ok"
    assert had == [(f"{TOKENS}/{a['token_name']}", new, b["token_name"])]
    assert [t["sha1"] for t in fj.tokens] == [new]
    order = [i for i, c in enumerate(fj.calls) if c[1] in ("POST", "DELETE")
             and c[2].startswith(TOKENS)]
    last_check = max(i for i, c in enumerate(fj.calls) if c[0] == "read")
    assert order[0] < last_check < order[1]
    assert len(fj.passwords) == 1 and len(_events(e, RR.EV_ROTATED)) == 1


@pytest.mark.parametrize("key,answer", [
    (("admin", "PATCH", f"/api/v1/admin/users/{U}"), (500, {"message": "x"})),
    (("admin", "PUT", f"{MIRROR_API}/collaborators/{U}"), (403, {"message": "x"})),
    (("admin", "POST", TOKENS), (400, {"message": "x"})),
    (("admin", "POST", TOKENS), (201, {"id": 1})),
    (("read", "GET", MIRROR_API), "drop"),
    (("read", "GET", UPLOAD_PACK), "drop"),
    (("read", "GET", UPLOAD_PACK), (500, b"x", "text/plain")),
    # undecided, so not open: the old token stays in use
    (("read", "GET", "/api/v1/users/search"), (429, {"message": "slow down"})),
    (("read", "GET", "/api/v1/users/search"), (503, {"message": "x"})),
    (("read", "POST", "/api/v1/user/repos"), (500, {"message": "x"})),
    (("read", "POST", "/api/v1/user/repos"), (400, {"message": "x"})),
    (("admin", "GET", "/api/v1/repos/victor/foundry-read-check-private"), (500, {})),
    (("admin", "GET", "/api/v1/repos/search"), (500, {})),
    (("admin", "GET", "/api/v1/repos/search"), (200, b"<html>")),
    (("admin", "GET", f"/api/v1/users/{U}/orgs"), (200, {"message": "x"})),
    (("admin", "GET", f"{MIRROR_API}/collaborators/{U}/permission"), (500, {})),
])
def test_a_rotation_that_fails_before_the_store_keeps_the_old_token(ra, key, answer):
    e, fj = ra, ra["fj"]
    a = _made(e)["read_account"]
    old = _stored(e)
    fj.over[key] = answer
    r = _post(e)
    assert r.status_code == 502, r.text
    assert _stored(e) == old and [t["sha1"] for t in fj.tokens] == [old]
    v = _view(e)
    assert v["state"] == "ok" and v["token_name"] == a["token_name"]
    assert v["checks"] == a["checks"] and v["checked_at"] == a["checked_at"]


@pytest.mark.parametrize("what", ["store", "kv"])
def test_a_store_that_fails_keeps_the_old_token(ra, monkeypatch, what):
    e, fj = ra, ra["fj"]
    a = _made(e)["read_account"]
    old = _stored(e)
    if what == "store":
        def boom(g, n, v, actor=""):
            raise OSError(f"disk full writing {v}")
        monkeypatch.setattr(e["svc"].secret_store, "set_value", boom)
    else:
        def boom(svc, st, nxt=None):
            raise OSError("full")
        monkeypatch.setattr(RR, "_save", boom)
    r = _post(e)
    assert r.status_code == 500 and r.json()["code"] == "failed"
    assert _stored(e) == old and [t["sha1"] for t in fj.tokens] == [old]
    assert _view(e)["token_name"] == a["token_name"] and not RCP.running()


class Stop(BaseException):
    """The router's process ended here."""


def _stop_at(e, mp, where, error):
    """Break the next step at `where`. With `error` an exception the code can handle; else the
    process is gone: nothing reaches the git server, the secret store or kv after it."""
    svc, ss, gone = e["svc"], e["svc"].secret_store, []

    def end():
        if error:
            raise RuntimeError("broken")
        gone.append(1)
        raise Stop()

    def wrap(obj, name, hit):
        real = getattr(obj, name)

        def f(*a, **kw):
            if gone:
                raise Stop()
            out = real(*a, **kw)
            if hit(*a, **kw):
                end()
            return out
        mp.setattr(obj, name, f)
    wrap(RR, "_call", lambda ctx, m, path, *a, **kw: where == "post" and (m, path) ==
         ("POST", TOKENS))
    wrap(ss, "set_value", lambda *a, **kw: where == "secret")
    wrap(ss, "delete", lambda *a, **kw: where == "secret deleted")
    wrap(RR, "_save", lambda svc, st, nxt=None: where == "state" and nxt is None)
    wrap(RR, "_note", lambda *a, **kw: where == "noted")
    wrap(svc.db, "kv_set", lambda *a, **kw: False)


def _left_names(e):
    return RR._made(e["svc"], e["url"]).get("left") or []


@pytest.mark.parametrize("error", [False, True], ids=["stop", "error"])
@pytest.mark.parametrize("rotate", [False, True], ids=["first", "rotate"])
@pytest.mark.parametrize("where", ["noted", "post", "secret", "state"])
def test_a_make_that_stops_half_way_is_cleaned_up(ra, where, rotate, error):
    """Whatever the point: after the hourly run one token is on the server, the one the state
    names and the secret holds, or none."""
    e, fj, svc = ra, ra["fj"], ra["svc"]
    old = _made(e)["read_account"]["token_name"] if rotate else ""
    with pytest.MonkeyPatch.context() as mp:
        _stop_at(e, mp, where, error)
        with pytest.raises(RuntimeError if error else Stop):
            RR.make(svc, "t")
    assert not RCP.running()
    if where == "post" and not error:
        assert len(fj.tokens) == 1 + rotate and len(_left_names(e)) == 1
    RR.hourly(svc)
    st = RR.state(svc)
    stored = where in ("secret", "state")                   # the new token's checks had passed
    assert [t["name"] for t in fj.tokens] == ([st["token_name"]] if rotate or stored else [])
    assert bool(st.get("token_name")) is (rotate or stored)
    if rotate:
        assert (st["token_name"] == old) is (not stored)
    assert _left_names(e) == []
    if fj.tokens:
        assert fj.tokens[0]["sha1"] == _stored(e)
        assert _post(e, CHECK).json()["ok"] is True and _view(e)["state"] == "ok"
    assert _open_alerts(e, "release_read") == []


@pytest.mark.parametrize("error", [False, True], ids=["stop", "error"])
@pytest.mark.parametrize("where", ["noted", "state", "secret deleted"])
def test_a_remove_that_stops_half_way_is_cleaned_up(ra, where, error):
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    with pytest.MonkeyPatch.context() as mp:
        _stop_at(e, mp, where, error)
        with pytest.raises(RuntimeError if error else Stop):
            RR.remove(svc, "t")
    assert len(_left_names(e)) == 1 and not RCP.running()
    RR.hourly(svc)
    assert _left_names(e) == []
    if where == "noted":                                    # nothing was removed yet
        assert _post(e, CHECK).json()["ok"] is True
        assert _post(e, REMOVE).status_code == 200
    assert fj.tokens == [] and _stored(e) == "" and _view(e)["state"] == "none"


OPEN_NOW = [(("read", "GET", "/api/v1/users/search"), (200, {"ok": True, "data": []})),
            (("read", "POST", "/api/v1/orgs"), (422, {"message": "x"})),
            (("read", "PUT", f"{MIRROR_API}/collaborators/{RR.NOBODY}"), (409, {})),
            (("read", "GET", "/api/v1/user"), (302, b"")),
            (("read", "GET", "/api/v1/orgs"), (200, b"<html>")),
            (("read", "GET", MIRROR_API), (200, {"full_name": LOCAL_REPO, "permissions": {
                "pull": True, "push": True, "admin": False}})),
            (("admin", "GET", f"/api/v1/users/{U}/orgs"), (200, [{"username": "staff"}])),
            (("admin", "GET", f"{MIRROR_API}/collaborators/{U}/permission"),
             (200, {"permission": "write"})),
            (("admin", "GET", "/api/v1/repos/search"),
             (200, {"ok": True, "data": [{"full_name": LOCAL_REPO}, {"full_name": "a/b"}]}))]


@pytest.mark.parametrize("how", ["rotate", "check", "hourly"])
@pytest.mark.parametrize("key,answer", OPEN_NOW, ids=[k[0] + k[2][-24:] for k, _a in OPEN_NOW])
def test_something_open_deletes_the_stored_token(ra, how, key, answer):
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    fj.over[key] = answer
    if how == "rotate":
        r = _post(e)
        assert r.status_code == 502 and "The token was deleted on the git server" in \
            r.json()["error"]
    elif how == "check":
        r = _post(e, CHECK)
        assert r.status_code == 200 and r.json()["ok"] is False
        assert r.json()["note"] == "The token was deleted on the git server."
    else:
        _age(e, 25)
        assert RR.hourly(svc) == "not ok"
    assert fj.tokens == [] and _stored(e) == "" and _left_names(e) == []
    v = _view(e)
    assert v["state"] == "refused" and v["has_token"] is False and v["usable"] is False
    assert "The token was deleted on the git server." in v["text"] and v["recheck"] == ""
    assert any(c["ok"] is False for c in v["checks"])
    al = _failed_alerts(e)
    assert len(al) == 1 and "The token was deleted on the git server" in al[0]["detail"]
    ev = _events(e, RR.EV_FAILED)
    assert len(ev) == 1 and "The token was deleted on the git server" in ev[0]["message"]
    assert RR.hourly(svc) == "none" and len(_events(e, RR.EV_FAILED)) == 1
    # closed again: a new token, and the alert goes
    fj.over.clear()
    assert _made(e)["read_account"]["state"] == "ok"
    assert _open_alerts(e, "release_read") == []


@pytest.mark.parametrize("first", ["undecided", "open"])
def test_a_dismissed_alert_never_hides_the_next_failure(ra, first):
    """Dismissing one failure says nothing about the next one."""
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    path = ("read", "GET", "/api/v1/users/search")
    fj.over[path] = (429, {}) if first == "undecided" else (200, {"data": []})
    _age(e, 25)
    assert RR.hourly(svc) == "not ok" and len(_failed_alerts(e)) == 1
    _dismiss(e)
    assert _failed_alerts(e) == []
    if first == "undecided":
        assert RR.hourly(svc) == "not ok" and _failed_alerts(e) == []       # the same: told once
        fj.over[("read", "GET", "/api/v1/admin/users")] = (500, {})         # another set
        assert RR.hourly(svc) == "not ok" and len(_failed_alerts(e)) == 1
        _dismiss(e)
    else:
        fj.over.clear()
        _made(e)
    fj.over[path] = (200, {"data": []})
    _age(e, 25)
    assert RR.hourly(svc) == "not ok"
    al = _failed_alerts(e)
    assert [a["dedupe_key"] for a in al] == [RR.ALERT_OPEN] and al[0]["status"] == "new"
    assert "The token was deleted" in al[0]["detail"]


@pytest.mark.parametrize("what", ["admin", "repositories"])
def test_a_rotation_that_finds_the_user_is_more_than_a_reader(ra, what):
    e, fj = ra, ra["fj"]
    _made(e)
    if what == "admin":
        fj.user["is_admin"] = True
    else:
        fj.over[("admin", "GET", f"/api/v1/users/{U}/repos")] = (200, [{"full_name": U + "/x"}])
    r = _post(e)
    assert r.status_code == 502 and r.json()["code"] == "refused", r.text
    assert "The token was deleted on the git server" in r.json()["error"]
    assert fj.tokens == [] and _stored(e) == "" and _view(e)["state"] == "refused"
    assert len(_open_alerts(e, RR.ALERT_OPEN)) == 1 and len(_events(e, RR.EV_FAILED)) == 1


@pytest.mark.parametrize("answer", [(200, {"data": []}), (503, {})], ids=["open", "undecided"])
def test_a_stop_before_the_failure_was_told(ra, answer):
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    fj.over[("read", "GET", "/api/v1/users/search")] = answer

    def stop(*a, **kw):
        raise Stop()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(RR, "_tell_failed", stop)
        with pytest.raises(Stop):
            RR.check(svc, "t")
    assert _failed_alerts(e) == []
    RR.hourly(svc)
    al = _failed_alerts(e)
    assert len(al) == 1 and "the user search" in al[0]["detail"]
    assert al[0]["dedupe_key"] == (RR.ALERT_OPEN if answer[0] == 200 else RR.ALERT_REFUSED)
    n = len(_events(e, RR.EV_FAILED))
    RR.hourly(svc)
    assert len(_events(e, RR.EV_FAILED)) == n and _failed_alerts(e)[0]["seq"] == al[0]["seq"]


@pytest.mark.parametrize("enrolled", [True, False])
def test_a_token_left_on_a_server_that_is_not_the_source_any_more(ra, enrolled):
    """Remove stopped half way, then the local source was cleared."""
    e, fj, svc = ra, ra["fj"], ra["svc"]
    name = _made(e)["read_account"]["token_name"]
    with pytest.MonkeyPatch.context() as mp:
        _stop_at(e, mp, "secret deleted", False)
        with pytest.raises(Stop):
            RR.remove(svc, "t")
    _save_local(e["c"], "", "", "")
    if not enrolled:
        svc.db.execute("DELETE FROM git_servers")
    assert RR.hourly(svc) == "none"
    if enrolled:
        assert fj.tokens == [] and _left_names(e) == []
        return
    al = _open_alerts(e, RR.ALERT_LEFT)
    assert len(al) == 1 and name in al[0]["detail"] and f"delete the user {U}" in al[0]["detail"]
    RR.hourly(svc)
    assert _open_alerts(e, RR.ALERT_LEFT) == al and _left_names(e) == [name]


def test_an_unknown_user_id_is_undecided(ra):
    """uid=0 would list every repository, and a good token would be deleted as open."""
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    tok = _stored(e)
    svc.db.kv_set("release_read_made", json.dumps({e["url"]: {"left": []}}))
    fj.calls.clear()
    assert _post(e, CHECK).json()["ok"] is False
    assert fj.did("GET", "/api/v1/repos/search", "admin") == []
    assert _stored(e) == tok and len(fj.tokens) == 1
    assert [a["dedupe_key"] for a in _failed_alerts(e)] == [RR.ALERT_REFUSED]


def test_a_stop_inside_the_store_leaves_no_next_behind(ra):
    e, svc = ra, ra["svc"]
    _made(e)
    with pytest.MonkeyPatch.context() as mp:
        _stop_at(e, mp, "secret", False)
        with pytest.raises(Stop):
            RR.make(svc, "t")
    assert "next" in json.loads(svc.db.kv_get("release_read"))
    RR.hourly(svc)
    assert "next" not in json.loads(svc.db.kv_get("release_read"))
    assert len(ra["fj"].tokens) == 1 and _view(e)["state"] == "ok"


def test_a_kv_that_cannot_be_read_costs_no_token(ra, monkeypatch):
    e, svc = ra, ra["svc"]
    _made(e)
    _both(e)
    tok, real = _stored(e), svc.db.kv_get
    with pytest.MonkeyPatch.context() as mp:
        def broken(key, *a):
            if key.startswith("release_read"):
                raise OSError("disk")
            return real(key, *a)
        mp.setattr(svc.db, "kv_get", broken)
        _local_in_effect(mp)
        assert "read_token" not in _local_entry(e, "https")      # the open route still answers
        with pytest.raises(OSError):
            RR.remove(svc, "t")
    assert _stored(e) == tok and _post(e, CHECK).json()["ok"] is True


def test_remove_never_shows_the_old_token(ra):
    """An odd server that names the token's value in its refusal (the fixture looks everywhere)."""
    e, fj = ra, ra["fj"]
    name = _made(e)["read_account"]["token_name"]
    fj.over[("admin", "DELETE", f"{TOKENS}/{name}")] = (500, {"message": "no: " + _stored(e)})
    r = _post(e, REMOVE)
    assert r.status_code == 200 and "[secret]" in r.json()["warning"]


def test_an_open_token_that_cannot_be_deleted_there_is_gone_here_and_told(ra):
    e, fj = ra, ra["fj"]
    name = _made(e)["read_account"]["token_name"]
    fj.over[("read", "GET", "/api/v1/user")] = (200, {"login": U})
    fj.over[("admin", "DELETE", f"{TOKENS}/{name}")] = (500, {"message": "busy"})
    r = _post(e, CHECK).json()
    assert r["ok"] is False and name in r["warning"]
    assert "could not be deleted on the git server yet" in r["note"]
    assert _stored(e) == "" and _left_names(e) == [name]
    assert len(_open_alerts(e, RR.ALERT_LEFT)) == 1
    del fj.over[("admin", "DELETE", f"{TOKENS}/{name}")]
    RR.hourly(e["svc"])
    assert fj.tokens == [] and _open_alerts(e, RR.ALERT_LEFT) == [] and _left_names(e) == []


def test_an_old_token_that_cannot_be_deleted_is_told_and_tried_again(ra):
    e, fj = ra, ra["fj"]
    a = _made(e)["read_account"]["token_name"]
    key = ("admin", "DELETE", f"{TOKENS}/{a}")
    fj.over[key] = (500, {"message": "database is locked"})
    out = _made(e)
    assert out["ok"] is True and a in out["warning"] and "database is locked" in out["warning"]
    assert out["read_account"]["state"] == "ok"
    al = _open_alerts(e, RR.ALERT_LEFT)
    assert len(al) == 1 and a in al[0]["detail"]
    # a 204 that deletes nothing is not believed either
    fj.over[key] = (204, b"")
    assert RR.hourly(e["svc"]) == "fresh"
    assert len(_open_alerts(e, RR.ALERT_LEFT)) == 1
    del fj.over[key]
    assert RR.hourly(e["svc"]) == "fresh"
    assert _open_alerts(e, RR.ALERT_LEFT) == [] and len(fj.tokens) == 1


def test_a_refused_token_that_cannot_be_deleted_is_told(ra):
    e, fj = ra, ra["fj"]
    fj.over[("read", "POST", "/api/v1/orgs")] = (422, {"message": "x"})

    def after(who, method, path):
        if (method, path) == ("POST", TOKENS):
            fj.over[("admin", "DELETE", f"{TOKENS}/{fj.tokens[-1]['name']}")] = "drop"
    fj.after = after
    r = _post(e)
    assert r.status_code == 502 and "could not be deleted" in r.json()["error"]
    assert len(_open_alerts(e, RR.ALERT_LEFT)) == 1 and _stored(e) == ""


def test_the_servers_text_never_brings_a_secret_back(ra):
    """A server that echoes what it was sent, with the token across the cut."""
    e, fj = ra, ra["fj"]
    _made(e)
    old = _stored(e)
    fj.over[("admin", "PATCH", f"/api/v1/admin/users/{U}")] = (
        400, {"message": "y" * 180 + " " + old + " " + RR._basic(old) + " " + TOKEN})
    r = _post(e)
    assert r.status_code == 502 and "[secret]" in r.json()["error"]
    assert old[:12] not in r.text


# ------------------------------------------------------------------------- the checks again

def _age(e, hours):
    """The last finished check was that long ago."""
    svc = e["svc"]
    svc.db.kv_set(RR.KV, json.dumps({**RR.state(svc), "checked_at": time.time() - hours * 3600}))


def test_the_24_hour_check_through_the_hourly_loop(ra):
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    at = RR.state(svc)["checked_at"]
    fj.calls.clear()
    assert RCP.auto(svc, at + 3600) == "off"               # the hourly copy is off
    assert fj.calls == []                                   # fresh: nothing is read
    _age(e, 25)
    # undecided now: not handed out any more, the token kept, tried again each hour, told once
    path = ("read", "GET", "/api/v1/user")
    fj.over[path] = (503, {"message": "x"})
    assert RCP.auto(svc) == "off"
    v = _view(e)
    assert v["state"] == "refused" and v["usable"] is False and v["has_token"] is True
    assert v["recheck"] == "hourly"
    assert v["checked_at"] >= at and "the account's own profile (HTTP 503)" in v["text"]
    assert len(_failed_alerts(e)) == 1 and len(_events(e, RR.EV_FAILED)) == 1
    fj.over[path] = (500, {"message": "y"})                 # the same failure, another text
    RCP.auto(svc)
    assert "HTTP 500" in _view(e)["text"] and len(_events(e, RR.EV_FAILED)) == 1
    assert len(_alerts(e, RR.ALERT_REFUSED)) == 1
    # another set of failures is told, and by hand always
    fj.over[("read", "GET", "/api/v1/admin/users")] = (500, {})
    RCP.auto(svc)
    assert len(_events(e, RR.EV_FAILED)) == 2
    assert _post(e, CHECK).json()["ok"] is False
    assert len(_events(e, RR.EV_FAILED)) == 3
    assert [t["sha1"] for t in fj.tokens] == [_stored(e)]   # the token itself is kept
    fj.over.clear()
    RCP.auto(svc)
    assert _view(e)["state"] == "ok" and _failed_alerts(e) == []


def test_the_releases_gone_from_the_git_server_is_told_once(ra):
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    rels, fj.releases = fj.releases, []
    _age(e, 25)
    for _n in range(2):
        assert RR.hourly(svc) == "not ok"
    v = _view(e)
    assert v["state"] == "not_checked" and v["usable"] is False and v["recheck"] == "hourly"
    al, ev = _failed_alerts(e), _events(e, RR.EV_FAILED)
    assert len(al) == 1 and "no release with a SHA256SUMS" in al[0]["detail"]
    assert len(ev) == 1 and "no release with a SHA256SUMS" in ev[0]["message"]
    fj.releases = rels
    assert RR.hourly(svc) == "ok" and _failed_alerts(e) == []


@pytest.mark.parametrize("cause,says", [
    ("row gone", "enrol the git server"), ("certificate", "differs from the record"),
    ("admin token", "no admin token"), ("locked", "unlock it on Access"), ("silent", "cannot reach"),
    ("broken", "ValueError")])
def test_no_finished_check_for_72_hours_stops_the_hand_out(ra, monkeypatch, cause, says):
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    _local_in_effect(monkeypatch)
    _both(e)
    ss, port = svc.secret_store, e["url"]
    over = ("admin", "GET", "/api/v1/repos/victor/foundry-read-check-private")
    real = RR._account_checks
    if cause == "row gone":
        GS.store_svc(svc).delete(SERVER)
    elif cause == "certificate":
        svc.db.execute("UPDATE git_servers SET tls_fingerprint=?", ("CD" * 32,))
    elif cause == "admin token":
        ss.delete(GS.ROUTER_GROUP, GS.token_secret_name(SERVER))
    elif cause == "locked":
        ss.lock()
    elif cause == "silent":
        fj.over[over] = "drop"
    else:
        def boom(*a):
            raise ValueError("with " + TOKEN)
        monkeypatch.setattr(RR, "_account_checks", boom)
    _age(e, 71)
    RR.hourly(svc)
    assert _alerts(e, "release_read%") == []
    if cause != "locked":
        assert "read_token" in _local_entry(e, "https")     # the last result still counts
    _age(e, 73)
    assert not {"read_token", "read_user", "read_account"} & set(_local_entry(e, "https"))
    assert _view(e)["state"] == "stale"                     # before the hourly run too
    for _n in range(2):
        assert RCP.auto(svc) == "off"
        v = _view(e)
        assert v["state"] == "stale" and v["usable"] is False and says in v["text"], v["text"]
    al = _alerts(e, "release_read%")
    assert [a["dedupe_key"] for a in al] == [RR.ALERT_STALE] and says in al[0]["detail"]
    assert al[0]["status"] == "new"
    # back again: the next finished check resolves it
    fj.over.clear()
    monkeypatch.setattr(RR, "_account_checks", real)
    if cause == "locked":
        ss.unlock(PASS)
    _server_row(e["app"], port, e["fp"].upper())
    _store_token(e["app"])
    assert RR.hourly(svc) == "ok"
    assert _view(e)["state"] == "ok" and _open_alerts(e, "release_read") == []
    assert "read_token" in _local_entry(e, "https")


@pytest.mark.parametrize("how", ["remove", "new token"])
def test_remove_and_a_new_token_end_the_stale_alert(ra, how):
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    _age(e, 73)
    fj.over[("read", "GET", "/api/v1/orgs")] = "drop"
    assert RR.hourly(svc) == "unreachable"
    assert len(_open_alerts(e, RR.ALERT_STALE)) == 1
    fj.over.clear()
    assert _post(e, REMOVE if how == "remove" else MAKE).status_code == 200
    assert _open_alerts(e, RR.ALERT_STALE) == []


def test_an_error_in_a_check_is_undecided(ra, monkeypatch):
    """Any exception: the last result stays, and what had failed before it is saved and told."""
    e, fj = ra, ra["fj"]
    a = _made(e)["read_account"]

    def boom(*a):
        raise KeyError("with " + TOKEN)
    monkeypatch.setattr(RR, "_token_checks", boom)
    r = _post(e, CHECK)
    assert r.status_code == 502 and r.json()["code"] == "undecided" and "KeyError" in r.text
    v = _view(e)
    assert v["state"] == "ok" and v["checked_at"] == a["checked_at"] and "KeyError" in v["text"]
    assert _alerts(e, "release_read%") == []
    fj.repos["victor/foundry-read-check-public"]["private"] = True
    r = _post(e, CHECK)
    assert r.status_code == 200 and r.json()["ok"] is False
    v = _view(e)
    assert v["state"] == "refused" and v["has_token"] is True
    assert "foundry-read-check-public is there and public" in v["text"]
    assert len(_failed_alerts(e)) == 1 and len(_events(e, RR.EV_FAILED)) == 1


@pytest.mark.parametrize("who,method,path", [
    ("admin", "GET", "/api/v1/repos/victor/foundry-read-check-private"),
    ("read", "GET", "/api/v1/orgs"), ("read", "GET", UPLOAD_PACK)])
def test_a_server_that_does_not_answer_keeps_the_last_result(ra, who, method, path):
    e, fj = ra, ra["fj"]
    a = _made(e)["read_account"]
    fj.over[(who, method, path)] = "drop"
    r = _post(e, CHECK)
    assert r.status_code == 502 and r.json()["code"] == "unreachable"
    v = _view(e)
    assert v["state"] == "ok" and v["checked_at"] == a["checked_at"]
    assert "could not be finished" in v["text"]
    assert _alerts(e, "release_read%") == [] and _events(e, RR.EV_FAILED) == []


def test_something_open_counts_though_the_server_goes_silent_after_it(ra):
    e, fj = ra, ra["fj"]
    _made(e)
    fj.over[("read", "GET", "/api/v1/repos/victor/foundry-read-check-private")] = (200, {})
    fj.over[("read", "GET", "/api/v1/orgs")] = "drop"
    r = _post(e, CHECK)
    assert r.status_code == 200 and r.json()["ok"] is False
    assert _view(e)["state"] == "refused" and len(_failed_alerts(e)) == 1
    assert fj.tokens == [] and _stored(e) == ""


def test_check_needs_an_account_and_its_token(ra):
    e = ra
    r = _post(e, CHECK)
    assert r.status_code == 409 and r.json()["code"] == "no_account"
    _made(e)
    assert _post(e, CHECK).json()["ok"] is True
    e["svc"].secret_store.delete(GS.ROUTER_GROUP, RR.SECRET)
    assert _view(e)["state"] == "no_token"
    r = _post(e, CHECK)
    assert r.status_code == 409 and r.json()["code"] == "no_read_token"


def test_remove(ra):
    e, fj = ra, ra["fj"]
    name = _made(e)["read_account"]["token_name"]
    r = _post(e, REMOVE)
    assert r.status_code == 200 and r.json()["warning"] == ""
    assert "stays on the git server" in r.json()["note"]
    assert fj.tokens == [] and fj.user is not None and _stored(e) == ""
    v = _view(e)
    assert v["state"] == "none" and v["has_token"] is False and "stays" in v["text"]
    ev = _events(e, RR.EV_REMOVED)
    assert len(ev) == 1 and ev[0]["d"]["token_name"] == name
    assert _post(e, REMOVE).status_code == 409
    # the server is gone: removed here all the same, and the token left there is told
    name = _made(e)["read_account"]["token_name"]
    GS.store_svc(e["svc"]).delete(SERVER)
    r = _post(e, REMOVE)
    assert r.status_code == 200 and name in r.json()["warning"]
    assert _stored(e) == "" and len(_open_alerts(e, RR.ALERT_LEFT)) == 1


OTHER = "foundry/other"


def test_a_changed_local_repository(ra, monkeypatch):
    """The old token is not used, and New token moves the account: off the repository this
    router added it to, onto the new one."""
    e, fj, svc = ra, ra["fj"], ra["svc"]
    old = _made(e)["read_account"]["token_name"]
    _local_in_effect(monkeypatch)
    _both(e)
    assert _local_entry(e, "https")["read_token"] == _stored(e)
    _both(e, release_local_repo=OTHER)
    v = _view(e)
    assert v["state"] == "other_source" and v["usable"] is False and v["recheck"] == ""
    assert "made for another git server or repository" in v["text"]
    assert not {"read_token", "read_account"} & set(_local_entry(e, "https"))
    assert "read_account" not in _local_entry(e, "http")
    r = _post(e, CHECK)
    assert r.status_code == 409 and r.json()["code"] == "other_source"
    assert RR.hourly(svc, time.time() + 90000) == "none"
    fj.repos[OTHER] = dict(fj.repos[LOCAL_REPO])
    fj.calls.clear()
    over = fj.over
    over[("read", "GET", f"/{OTHER}/releases/download/{TAG}/SHA256SUMS")] = (
        200, SUMS, "application/octet-stream")
    v = _made(e)["read_account"]
    assert v["state"] == "ok" and v["repo"] == OTHER
    assert list(fj.collab) == [(OTHER, U)]
    wrote = [c[1:3] for c in fj.calls if c[0] == "admin" and c[1] in ("PUT", "DELETE")]
    assert wrote == [("DELETE", f"{MIRROR_API}/collaborators/{U}"),
                     ("PUT", f"/api/v1/repos/{OTHER}/collaborators/{U}"),
                     ("DELETE", f"{TOKENS}/{old}")]
    assert [t["sha1"] for t in fj.tokens] == [_stored(e)]
    assert RR._made(svc, e["url"])["repos"] == [OTHER]
    assert _local_entry(e, "https")["read_token"] == _stored(e)


def test_a_changed_repository_with_a_foreign_collaboration_takes_nothing_away(ra):
    e, fj = ra, ra["fj"]
    _made(e)
    fj.repos[OTHER] = dict(fj.repos[LOCAL_REPO])
    fj.repos["victor/game"] = {"mirror": False, "private": True, "original_url": ""}
    fj.collab[("victor/game", U)] = "read"
    _save_local(e["c"], e["url"], e["fp"], OTHER)
    r = _post(e)
    assert r.status_code == 502 and "victor/game" in r.json()["error"]
    assert set(fj.collab) == {(LOCAL_REPO, U), ("victor/game", U)}


@pytest.mark.parametrize("landed", [True, False])
def test_a_failed_move_never_hands_out_the_old_token_again(ra, monkeypatch, landed):
    """Taken off the old repository, then no new token: changed back, the old token is not
    handed out (it opens nothing), and New token works again."""
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    _local_in_effect(monkeypatch)
    _both(e, release_local_repo=OTHER)
    fj.repos[OTHER] = dict(fj.repos[LOCAL_REPO])
    key = ("admin", "PUT", f"/api/v1/repos/{OTHER}/collaborators/{U}")
    fj.over[key] = (500, {"message": "x"})
    assert _post(e).status_code == 502
    assert RR._made(svc, e["url"])["repos"] == [OTHER]      # recorded before it was tried
    _both(e, release_local_repo=LOCAL_REPO)
    v = _view(e)
    assert v["usable"] is False and f"its access to {LOCAL_REPO} was taken away" in v["text"]
    assert "read_token" not in _local_entry(e, "https")
    if landed:                                              # the PUT had landed after all
        fj.collab[(OTHER, U)] = "read"
    assert _made(e)["read_account"]["state"] == "ok"
    assert list(fj.collab) == [(LOCAL_REPO, U)] and len(fj.tokens) == 1
    # the other one is not this router's any more: a later hand-made entry is left alone
    assert RR._made(svc, e["url"])["repos"] == [LOCAL_REPO]


def _moved(e):
    """The same server (and certificate) at another address."""
    url = e["url"].replace("127.0.0.1", "localhost")
    _server_row(e["app"], url, e["fp"].upper())
    _save_local(e["c"], url, e["fp"])
    return url


def test_the_same_git_server_at_a_new_address(ra):
    e, fj, svc = ra, ra["fj"], ra["svc"]
    old = _made(e)["read_account"]["token_name"]
    url = _moved(e)
    assert _view(e)["state"] == "other_source"
    out = _made(e)
    assert out["warning"] == "" and out["read_account"]["state"] == "ok"
    assert out["read_account"]["server"] == url and len(fj.passwords) == 1
    assert [t["sha1"] for t in fj.tokens] == [_stored(e)] and fj.tokens[0]["name"] != old
    allr = json.loads(svc.db.kv_get("release_read_made"))
    assert list(allr) == [url] and allr[url]["left"] == [] and allr[url]["repos"] == [LOCAL_REPO]
    assert _open_alerts(e, RR.ALERT_LEFT) == []


def test_remove_reaches_the_server_at_its_new_address(ra):
    e, fj = ra, ra["fj"]
    _made(e)
    _moved(e)
    r = _post(e, REMOVE)
    assert r.status_code == 200 and r.json()["warning"] == "" and fj.tokens == []


def test_remove_after_a_failed_make_at_the_new_address(ra):
    """The failed make already moved the server's entry: Remove still finds it there."""
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    url = _moved(e)
    fj.over[("read", "GET", "/api/v1/users/search")] = (503, {"message": "x"})
    assert _post(e).status_code == 502
    assert list(json.loads(svc.db.kv_get("release_read_made"))) == [url]
    fj.over.clear()
    r = _post(e, REMOVE)
    assert r.status_code == 200 and r.json()["warning"] == "" and fj.tokens == []
    allr = json.loads(svc.db.kv_get("release_read_made"))
    assert list(allr) == [url] and allr[url]["left"] == []
    assert _open_alerts(e, RR.ALERT_LEFT) == []


@pytest.mark.parametrize("what", ["certificate", "id"])
def test_a_new_address_with_another_certificate_or_user_is_not_ours(ra, what):
    e, fj, svc = ra, ra["fj"], ra["svc"]
    _made(e)
    allr = json.loads(svc.db.kv_get("release_read_made"))
    if what == "certificate":
        allr[e["url"]]["fingerprint"] = "ee" * 32
    else:
        allr[e["url"]]["id"] = 999
    svc.db.kv_set("release_read_made", json.dumps(allr))
    _moved(e)
    fj.calls.clear()
    r = _post(e)
    assert r.status_code == 409 and r.json()["code"] == "foreign_user"
    assert {c[1] for c in fj.calls} == {"GET"} and len(fj.tokens) == 1
    assert list(json.loads(svc.db.kv_get("release_read_made"))) == [e["url"]]


# ------------------------------------------------------------------------- set by hand

SECRETS = "/admin/api/secrets"


def test_the_token_is_never_set_by_hand(ra):
    """It would go to every machine as the account's token."""
    e = ra
    _made(e)
    tok, c = _stored(e), e["c"]
    for r in (c.put(f"{SECRETS}/router-only/{RR.SECRET}", headers=ADMIN, json={"value": "x" * 30}),
              c.put(f"{SECRETS}/%20router-only%20/%20{RR.SECRET}%20", headers=ADMIN,
                    json={"value": "x" * 30, "file": "f"}),
              c.post(f"{SECRETS}/define", headers=ADMIN,
                     json={"group": " router-only ", "name": f"{RR.SECRET}\n"})):
        assert r.status_code == 409 and "router_made" in r.text, r.text
        assert "Fleet → Setup → Releases → Read-only account" in r.text
    for g, n in (("Router-Only", RR.SECRET), ("router-only", RR.SECRET.lower())):
        r = c.put(f"{SECRETS}/{g}/{n}", headers=ADMIN, json={"value": "x" * 30})
        assert r.status_code == 400, r.text                  # the store has no such name
    assert _stored(e) == tok and _view(e)["state"] == "ok"
    # other names of that group, and that name in another group, as before
    for g, n in (("router-only", "SOMETHING_ELSE"), ("shared", RR.SECRET)):
        assert c.put(f"{SECRETS}/{g}/{n}", headers=ADMIN,
                     json={"value": "x" * 30}).status_code == 200
    assert c.delete(f"{SECRETS}/router-only/{RR.SECRET}", headers=ADMIN).status_code == 200
    assert _view(e)["state"] == "no_token"


def test_a_value_the_router_did_not_store_is_never_handed_out(ra, monkeypatch):
    """Whatever wrote it (a secret store copied from elsewhere): the name does not match."""
    e = ra
    _made(e)
    _local_in_effect(monkeypatch)
    _both(e)
    e["svc"].secret_store.set_value(GS.ROUTER_GROUP, RR.SECRET, "y" * 40, "someone")
    assert _view(e)["state"] == "no_token"
    assert not {"read_token", "read_account"} & set(_local_entry(e, "https"))
    r = _post(e, CHECK)
    assert r.status_code == 409 and r.json()["code"] == "no_read_token"


def test_a_users_own_secrets_never_reach_the_group(app, client):
    from foundry_router import my_secrets as MS
    with pytest.raises(MS.AccountError):
        MS._own_group(_svc(app), "son", " router-only ")


# ------------------------------------------------------------------------- the hand-out

def _local_in_effect(monkeypatch):
    monkeypatch.setattr(RS, "READERS_READY", True)
    monkeypatch.setattr(RS, "SAVE_ALLOWED", ("github", "both"))


def _both(e, **kw):
    e["svc"].config_store.save(lambda raw: raw["releases"].update(release_source="both", **kw))


def _local_entry(e, scheme, key=ADMIN, **headers):
    """The open route's local entry, asked with a key (the admin's) unless `key` says else."""
    r = e["c"].get(f"{scheme}://testserver{OPEN}", headers={**key, **headers})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    gh = [s for s in r.json()["sources"] if s["id"] == "github"]
    assert all("read_account" not in s and "read_token" not in s for s in gh)
    return next(s for s in r.json()["sources"] if s["id"] == "local")


def test_nothing_is_handed_out_while_the_source_is_github(ra):
    e = ra
    before = e["c"].get("https://testserver" + OPEN).content
    _made(e)                                   # an account alone switches nothing
    for key in ({}, ADMIN):
        r = e["c"].get("https://testserver" + OPEN, headers=key)
        assert json.loads(r.content)["sources"] == json.loads(before)["sources"]
        assert "read_" not in r.text and r.json()["mode"] == "github"
    _both(e)
    assert _local_entry(e, "https")["read_token"] == _stored(e)


def test_the_hand_out_over_the_routers_own_tls_only(ra, monkeypatch):
    e = ra
    _local_in_effect(monkeypatch)
    _both(e)
    assert not {"read_user", "read_token", "read_account"} & set(_local_entry(e, "https"))
    assert "read_account" not in _local_entry(e, "http")    # no account: nothing to fetch
    _made(e)
    got = _local_entry(e, "https")
    assert got["read_user"] == U and got["read_token"] == _stored(e)
    assert "read_account" not in got
    plain = _local_entry(e, "http")
    assert plain["read_account"] == "https_only"
    assert "read_user" not in plain and "read_token" not in plain
    # any forwarding header: not the router's own TLS, whatever it says and whatever the scheme
    for on in (True, False):
        e["app"].state.proxy_headers = on
        for h in ({"X-Forwarded-Proto": "https"}, {"X-Forwarded-Proto": "http"},
                  {"X-Forwarded-For": "192.168.0.9"}, {"X-Forwarded-Host": "r"},
                  {"X-Forwarded-Ssl": "on"}, {"X-Real-IP": "::1"}, {"Via": "1.1 proxy"},
                  {"Forwarded": "proto=https"}):
            for scheme in ("http", "https"):
                got = _local_entry(e, scheme, **h)
                assert got["read_account"] == "https_only" and "read_token" not in got, h
    # never in the admin view, and not while the store is locked
    r = e["c"].get("https://testserver" + GET, headers=ADMIN)
    e["seen"].append(r.text)
    assert "read_token" not in r.text and '"read_account":{' in r.text.replace(" ", "")
    e["svc"].secret_store.lock()
    assert not {"read_token", "read_account"} & set(_local_entry(e, "https"))


def _bearer(k):
    return {"Authorization": "Bearer " + k}


def test_only_a_caller_with_a_key_gets_it(ra, monkeypatch):
    from foundry_router import machines, owners, request_context
    e, svc = ra, ra["svc"]
    _made(e)
    _local_in_effect(monkeypatch)
    _both(e)
    r = e["c"].post("/admin/api/users", headers=ADMIN, json={
        "name": "son", "role": "user", "password": "a long enough password 362"})
    assert r.status_code == 200, r.text

    def add(raw):
        raw["clients"] += [
            {"name": "off", "key_hash": hash_key("fnd_off_key_1234567890123"),
             "scopes": ["admin"], "enabled": False},
            {"name": "sons", "key_hash": hash_key("fnd_son_key_1234567890123"),
             "scopes": ["secrets"], "owner": "son"},
            # a slot machine's own key; and a model key (Kilo, OpenCode, a slot's agents)
            {"name": "slot-x", "key_hash": hash_key("fnd_sec_key_1234567890123"),
             "scopes": ["secrets"]},
            {"name": "ws-kilo", "key_hash": hash_key("fnd_med_key_1234567890123"),
             "scopes": ["inference", "media"]},
            {"name": "plain", "key_hash": hash_key("fnd_inf_key_1234567890123"),
             "scopes": ["inference"]},
            # a key of that name makes no keyless caller known
            {"name": "anonymous", "key_hash": hash_key("fnd_ano_key_1234567890123"),
             "scopes": ["secrets"]},
            {"name": "agent:hermes", "key_hash": hash_key("fnd_age_key_1234567890123"),
             "scopes": ["inference"]},
            {"name": "slot-x-lanes", "key_hash": hash_key("fnd_lan_key_1234567890123"),
             "scopes": ["secrets"], "note": machines.LANES_KEY_NOTE}]
    svc.config_store.save(add)
    monkeypatch.setattr(request_context, "_agent_tokens", {"agt_token_12345678901234": "hermes"})
    chat_as = {**CHAT, client_auth.INTERNAL_ACTOR_HEADER: "adm359"}
    for key in (ADMIN, OP, _bearer("fnd_sec_key_1234567890123"),
                {"x-foundry-key": "fnd_sec_key_1234567890123"}):
        assert _local_entry(e, "https", key)["read_token"] == _stored(e), key
        assert _local_entry(e, "http", key)["read_account"] == "https_only"
    refused = {"no key": {}, "a wrong key": _bearer("fnd_wrong_key_123456789012"),
               "disabled": _bearer("fnd_off_key_1234567890123"),
               "owner off": _bearer("fnd_son_key_1234567890123"),
               "model key": _bearer("fnd_inf_key_1234567890123"),
               "kilo key": _bearer("fnd_med_key_1234567890123"),
               "agent": _bearer("agt_token_12345678901234"), "chat": CHAT, "full admin": chat_as}
    for what, key in refused.items():
        got = _local_entry(e, "https", key)                  # 200 all the same
        assert got["read_account"] == "key_needed", what
        assert not {"read_user", "read_token"} & set(got), what
        assert _local_entry(e, "http", key)["read_account"] == "https_only", what
    # a slot's lanes key reaches its own bundle only: the middleware refuses it here
    r = e["c"].get("https://testserver" + OPEN, headers=_bearer("fnd_lan_key_1234567890123"))
    assert r.status_code == 403 and _stored(e) not in r.text
    # an owner that cannot be checked is no owner that may
    plain = _bearer("fnd_sec_key_1234567890123")
    assert "read_token" in _local_entry(e, "https", plain)

    def boom(*a, **kw):
        raise RuntimeError("no table")
    monkeypatch.setattr(owners, "key_refused", boom)
    assert _local_entry(e, "https", plain)["read_account"] == "key_needed"


@pytest.mark.parametrize("who", [
    {"client_id": "plain", "lanes_key": True}, {"client_id": "anonymous"}, {"client_id": ""},
    {"client_id": "agent:hermes"}, {"client_id": "gone"},
    # its owner is no admin any more: the middleware took the scope, the saved key still has it
    {"client_id": "plain", "scopes": ["inference"]}, {"client_id": "plain", "scopes": []}])
def test_the_key_rule_itself(app, client, monkeypatch, who):
    """The callers the middleware would stop first, or could name like a key."""
    def add(raw):
        raw["clients"] = [{"name": n, "key_hash": hash_key(f"fnd_{i}_key_12345678901234"),
                           "scopes": ["operator"]}
                          for i, n in enumerate(("plain", "anonymous", "agent:hermes"))]
    _svc(app).config_store.save(add)
    monkeypatch.setattr(client_auth, "current",
                        lambda: {"client_id": "plain", "scopes": ["operator"]})
    assert RR._has_key(_svc(app)) is True
    monkeypatch.setattr(client_auth, "current", lambda: {"scopes": ["operator"], **who})
    assert RR._has_key(_svc(app)) is False


def test_an_enrollment_answer_needs_its_code_and_tls(ra, monkeypatch):
    from tests.test_release_callers_r1_v357 import _add_slot, _add_winslot, _deployed
    e, c = ra, ra["c"]
    _made(e)
    _local_in_effect(monkeypatch)
    _both(e)
    _deployed(e["app"])

    def local(r):
        assert r.status_code == 200, r.text
        return next(s for s in r.json()["release_sources"]["sources"] if s["id"] == "local")
    for scheme, add in (("http", _add_slot), ("https", _add_winslot)):
        c.headers.update(ADMIN)
        code = add(c)["code"]
        del c.headers["Authorization"]
        r = c.post(f"{scheme}://testserver/v1/foundry/enroll",       # the code alone, no key
                   json={"code": code, "hostname": "h"})
        got = local(r)
        if scheme == "http":
            assert got["read_account"] == "https_only" and "read_token" not in got
            continue
        assert got["read_user"] == U and got["read_token"] == _stored(e)
        # and the repair answer, with the machine's own key
        got = local(c.get("https://testserver/v1/foundry/secrets/enrollment",
                          headers=_bearer(r.json()["key"])))
        assert got["read_token"] == _stored(e)


def test_a_git_server_being_enrolled_gets_no_account(ra, monkeypatch):
    """git-server.sh reads GitHub only (v0.181.363)."""
    from tests.test_git_servers_v332 import _body
    e, c = ra, ra["c"]
    _made(e)
    _local_in_effect(monkeypatch)
    _both(e)
    r = c.post("/admin/api/git-servers", headers=ADMIN, json={"name": "git-two", "note": ""})
    assert r.status_code == 200, r.text
    monkeypatch.setattr(GS, "probe", lambda *a: {"forgejo": "16.0.0", "admin": "victor"})
    c.headers.pop("Authorization", None)
    r = c.post("https://testserver" + GS.ENROLL_PATH, json=_body(r.json()["code"]))
    assert r.status_code == 200, r.text
    got = next(x for x in r.json()["release_sources"]["sources"] if x["id"] == "local")
    assert got["read_account"] == "key_needed"
    assert not {"read_user", "read_token"} & set(got)


# ------------------------------------------------------------------------- who may

def test_strict_admin_and_the_chat(ra):
    e = ra
    for path in (MAKE, CHECK, REMOVE):
        for h in ({}, OP, CHAT):
            assert _post(e, path, headers=h).status_code in (401, 403)
        why = CRT._admin_path_problem(path, "POST")
        assert "not available from the chat" in why and "Fleet → Setup → Releases" in why
        # with Full admin: as POST /admin/api/releases/copy does today
        assert CRT.needs_full_admin(path, "POST") == \
            CRT.needs_full_admin("/admin/api/releases/copy", "POST")
        assert CRT._admin_path_problem(path, "POST", True) == \
            CRT._admin_path_problem("/admin/api/releases/copy", "POST", True)
    assert e["fj"].calls == []


def test_the_operator_key_is_refused_with_protection_off(app, client):
    _keys(app, protect=False)
    for path in (MAKE, CHECK, REMOVE):
        for h in ({}, OP, CHAT):
            r = client.post(path, headers=h)
            assert r.status_code == 403 and r.json()["code"] == "forbidden"


# ------------------------------------------------------------------------- the card

def _acct(**over):
    v = {"state": "ok", "text": "", "has_token": True, "usable": True, "ready": True, "code": "",
         "ready_why": "", "recheck": "daily", "locked": False,
         "server": "https://git.lan:3000", "repo": LOCAL_REPO, "user": U,
         "token_name": "foundry-release-read-20261219120000", "by": "adm", "made_at": 1797595200,
         "checked_at": 1797595200, "ok": True,
         "checks": [{"name": "git can fetch the mirror", "ok": True, "status": 200}]}
    v.update(over)
    return v


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_the_card_shows_the_state_the_checks_and_the_reasons(tmp_path):
    none = {"state": "none", "text": "no account is made yet", "has_token": False,
            "usable": False, "ready": False, "ready_why": "save <b>it</b> first"}
    bad = _acct(state="refused", text="<img src=x>", by="<u>", user="<i>", token_name='"><s>',
                checks=[{"name": "<script>a()</script>", "ok": False, "status": 200},
                        {"name": "downloads a release file", "ok": None, "status": "<x>"}])
    out = _run(tmp_path, f"""
      process.stdout.write(JSON.stringify({{
        older: relReadHtml(undefined), none: relReadHtml({json.dumps(none)}),
        ok: relReadHtml({json.dumps(_acct())}), bad: relReadHtml({json.dumps(bad)}),
        other: relReadHtml({json.dumps(_acct(state="other_source"))}),
        odd: relReadHtml({json.dumps(_acct(state="__proto__", recheck="__proto__"))}),
        stale: relReadHtml({json.dumps(_acct(state="stale", recheck="hourly", locked=True))}),
        idle: relReadHtml({json.dumps(_acct(state="refused", recheck=""))}),
        gone: relReadHtml({json.dumps(_acct(state="refused", has_token=False, token_name=""))}),
        nosecret: relReadHtml({json.dumps(_acct(state="no_token"))}),
        card: relCardHtml({json.dumps(_answer(read_account=_acct()))})}}));""")
    assert "does not say" in out["older"]
    n = out["none"]
    assert '<span class="pill ">none</span> no account is made yet' in n
    assert 'id="rel-read-make" type="button" disabled title="save &lt;b&gt;it&lt;/b&gt; first"' \
        in n and ">Make</button>" in n
    assert 'id="rel-read-check" type="button" disabled title="there is no account yet"' in n
    assert 'id="rel-read-remove" type="button" disabled title="there is no account"' in n
    ok = out["ok"]
    assert "disabled" not in ok and ">New token</button>" in ok
    assert "made 2026-12-18 12:00 by adm" in ok and "Checked 2026-12-18 12:00" in ok
    assert '<span class="pill ok">pass</span></td><td class="nw">HTTP 200</td>' in ok
    b = out["bad"]
    for raw in ("<img", "<script", "<u>", "<i>", "<s>", "<x>"):
        assert raw not in b, raw
    assert '<span class="pill bad">fail</span>' in b
    assert '<span class="pill warn">not checked yet</span>' in b
    assert 'id="rel-read-check" type="button" disabled title="made for another' in out["other"]
    assert "__proto__" in out["odd"]
    assert "<h4 style=\"margin:10px 0 4px\">Read-only account</h4>" in out["card"]
    card = out["card"]
    assert "anyone on the LAN" not in card
    assert "only a machine or app with a key of this router gets its token, over https" in card
    assert ("Besides the release copy, this account can see two things: the topic labels of every "
            "repository on that git server, and the user names shown on the release copy (who may "
            "write to it, and whether a name exists). Do not put anything private in a topic "
            "label or a user name.") in card
    # when the router checks by itself, only where it does
    assert "The router checks again once a day." in ok
    s = out["stale"]
    assert "The router checks again each hour until it passes." in s and "once a day" not in s
    assert '<span class="pill warn">not checked for 72 hours</span>' in s
    assert 'id="rel-read-remove" type="button" disabled title="the secret store is locked' in s
    assert "checks again" not in out["idle"] and "checks again" not in out["odd"]
    assert 'id="rel-read-check" type="button" disabled title="there is no token: press Make"' in \
        out["gone"] and ">Make</button>" in out["gone"]
    assert ('id="rel-read-check" type="button" disabled title="the token is not in the secret '
            'store any more: press New token"') in out["nosecret"]


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_the_real_card_runs_each_step_and_reads_the_block_again(tmp_path):
    d, after = _answer(read_account=_acct()), _answer(read_account=_acct(text="new state"))
    out = _run(tmp_path, f"""
      const confirms = []; let yes = false;
      globalThis.confirm = t => {{ confirms.push(t); return yes; }};
      (async () => {{
        const res = {{}};
        answers["releases"] = {json.dumps(d)};
        await releasesCard();
        answers["releases"] = {json.dumps(after)};
        answers["releases/read-account"] = {{ok: true, warning: "", read_account: {{state: "ok"}}}};
        $("#rel-repo").value = "typed/but-unsaved"; calls.length = 0;
        await $("#rel-read-make").onclick();
        res.make = [calls.slice(), toasts[toasts.length - 1], $("#rel-read").innerHTML,
                    $("#rel-repo").value];
        answers["releases/read-account"] = {{ok: true, warning: "",
                                             read_account: {{state: "not_checked"}}}};
        await $("#rel-read-make").onclick();
        res.notyet = toasts[toasts.length - 1];
        answers["releases/read-account/check"] = {{ok: false, note: "The token was deleted."}};
        await $("#rel-read-check").onclick();
        res.open = toasts[toasts.length - 1];
        const e = new Error("the account did not pass <b>x</b>"); e.status = 502; e.body = {{}};
        answers["releases/read-account/check"] = e; calls.length = 0;
        await $("#rel-read-check").onclick();
        res.check = [calls.map(c => c[0]), toasts[toasts.length - 1], $("#rel-err").innerHTML];
        answers["releases/read-account/remove"] = {{ok: true, warning: "a token is left"}};
        calls.length = 0;
        await $("#rel-read-remove").onclick();
        res.no = calls.length; yes = true;
        await $("#rel-read-remove").onclick();
        res.remove = [calls.map(c => c[0]), toasts[toasts.length - 1], confirms.length];
        process.stdout.write(JSON.stringify(res));
      }})().catch(e => {{ console.error(e.stack); process.exit(1); }});""")
    assert out["make"][0] == [["releases/read-account", {"method": "POST"}], ["releases", None]]
    assert out["make"][1] == ["Token made and checked", False]
    assert "new state" in out["make"][2] and out["make"][3] == "typed/but-unsaved"
    assert out["notyet"] == ["Token made, not checked yet: copy the release, then Check", False]
    assert out["open"] == ["Checked: The token was deleted.", True]
    assert out["check"][0] == ["releases/read-account/check", "releases"]
    assert out["check"][1][1] is True and "&lt;b&gt;x&lt;/b&gt;" in out["check"][2]
    assert out["no"] == 0
    assert out["remove"] == [["releases/read-account/remove", "releases"],
                             ["a token is left", True], 2]
