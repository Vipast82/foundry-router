"""v0.181.359 (phase 8 R3, D38): the release copy job (release_copy.py).

Through POST /admin/api/releases/copy, GET /admin/api/releases, POST /admin/api/config/releases
and release_copy.auto, with two local TLS servers made with `cryptography`:
- a Forgejo stand-in (the enrolled git server, reached by the real git_servers.call and the
  job's own pinned streaming upload and read-back): repos, users, orgs, migrate, mirror-sync,
  tags, releases and assets with a raw-body upload, every call checked for the admin token;
- a GitHub stand-in (api.github.com, github.com and the download hosts) behind
  release_copy._gh_connect, so the job's real reader runs (its redirect host allow-list, its
  caps and size checks) and no test reaches the network (tests/conftest.py's guard).

ready() refusals and codes; strict admin (no credential, an operator key, the chat, a user's
session); 409 running and a stale running; a full copy (the mirror and its owner org made, the
release made, the assets uploaded in order with SHA256SUMS last, sizes and bytes checked); a
second copy skipping everything; a changed asset deleted and uploaded again; a mirror of another
URL refused; a tag that never arrives and a commit that differs; a hash that differs from
ASSETS.SHA256SUMS (nothing after it uploaded); a 413 naming git-server.sh update; a .sig that
does not verify (SHA256SUMS never uploaded); a redirect to another host refused; the size caps;
an asset name refused; the disk check; the temp folder removed; the token never in events, kv,
alerts, answers or logs; auto (off, on, a failed tag waits 6 hours, the behind alert raised and
resolved); the save of release_copy_auto (a bool only, protection, config.yaml, the R1 event).
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import re
import ssl
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from foundry_router import __version__
from foundry_router import chat_router_tools as CRT
from foundry_router import client_auth
from foundry_router import git_servers as GS
from foundry_router import release_copy as RCP
from foundry_router import releases as R
from foundry_router.client_keys import hash_key
from tests.test_isolation_v317 import _signed_in, env as users_env  # noqa: F401
from tests.test_releases_r1_v357 import _cert, _default_answer
from tests.test_sshsig_r2a_v358 import py_key, py_sign
from tests.release_key import no_release_key  # noqa: F401  (a fixture)

# what came before v0.181.365: no release key pinned
pytestmark = pytest.mark.usefixtures("no_release_key")

COPY = "/admin/api/releases/copy"
GET = "/admin/api/releases"
CFG = "/admin/api/config/releases"
OPEN = "/v1/foundry/release-source"
ADMIN_KEY = "fnd_admin359_key_1234567890"
ADMIN = {"Authorization": "Bearer " + ADMIN_KEY}
OP_KEY = "fnd_op359_key_12345678901"
OP = {"Authorization": "Bearer " + OP_KEY}
CHAT = {client_auth.INTERNAL_ADMIN_HEADER: client_auth.INTERNAL_ADMIN_TOKEN}
PASS = "correct horse battery staple"
TOKEN = "fjtok_" + "Q7x" * 12                     # the git server's admin token (never shown)
REPO = "Vipast82/foundry-router"
LOCAL_REPO = "foundry/releases"
TAG = f"v{__version__}"
COMMIT = "a1" * 20
KEY = py_key()
SERVER = "git-lan"


def _svc(app):
    return app.state.services


# ------------------------------------------------------------------------- TLS servers

def _serve(handler, tmp_path, name):
    c = _cert()
    (tmp_path / f"{name}-c.pem").write_bytes(c["pem"])
    (tmp_path / f"{name}-k.pem").write_bytes(c["key"])
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(tmp_path / f"{name}-c.pem"), str(tmp_path / f"{name}-k.pem"))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, c


class _Base(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, body=b"", ctype="application/json", headers=()):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""


# ---- GitHub

class GitHub:
    def __init__(self):
        self.releases: dict = {}
        self.files: dict = {}
        self.commits: dict = {}
        self.latest = TAG
        self.redirect_host = "release-assets.githubusercontent.com"
        self.extra_bytes: dict = {}
        self.hits: list = []

    def add(self, tag=TAG, files=None, sign=True, sig_key=None, assets_sums=None, published=None,
            bad_names=(), no_assets_sums=False, sums_commit=True):
        files = dict(files or {
            "FoundryClientSetup-1.exe": b"E" * 3000,
            "FoundryClient-1.AppImage": b"A" * 5000,
            "foundry_router-1-py3-none-any.whl": b"W" * 1200})
        other = sorted(files)
        sums = "".join(f"{hashlib.sha256(files[n]).hexdigest()}  {n}\n" for n in other)
        asums = assets_sums if assets_sums is not None else (
            "".join(f"{hashlib.sha256(files[n]).hexdigest()}  {n}\n" for n in other)
            + f"@release  {tag[1:]}\n@file  ASSETS.SHA256SUMS\n@commit  {COMMIT}\n")
        if not no_assets_sums:                 # GitHub's assets job publishes it last
            files["ASSETS.SHA256SUMS"] = asums.encode()
        sums_b = (sums + f"@release  {tag[1:]}\n@file  SHA256SUMS\n"
                  + (f"@commit  {COMMIT}\n" if sums_commit else "")).encode()
        files["SHA256SUMS"] = sums_b
        if sign:
            k = sig_key or KEY
            files["SHA256SUMS.sig"] = py_sign(k[0], k[1], sums_b).encode()
            if not no_assets_sums:
                files["ASSETS.SHA256SUMS.sig"] = py_sign(KEY[0], KEY[1],
                                                         files["ASSETS.SHA256SUMS"]).encode()
        for n in bad_names:
            files[n] = b"x"
        self.files[tag] = files
        self.commits[tag] = COMMIT
        self.releases[tag] = {
            "tag_name": tag, "name": f"Foundry-Router {tag}", "draft": False,
            "prerelease": False, "html_url": f"https://github.com/{REPO}/releases/tag/{tag}",
            "published_at": published or "2026-12-18T00:00:00Z"}
        return files

    def release_json(self, tag):
        r = dict(self.releases[tag])
        r["assets"] = [{"name": n, "size": len(b),
                        "browser_download_url":
                            f"https://github.com/{REPO}/releases/download/{tag}/{n}"}
                       for n, b in sorted(self.files[tag].items())]
        return r


def _gh_handler(gh: GitHub):
    class H(_Base):
        def do_GET(self):
            host = (self.headers.get("Host") or "").split(":")[0]
            path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
            gh.hits.append((host, path))
            api = f"/repos/{REPO}"
            if host == "api.github.com":
                if path == f"{api}/releases/latest":
                    return self._send(200, gh.release_json(gh.latest)) if gh.latest in \
                        gh.releases else self._send(404, {"message": "Not Found"})
                if path.startswith(f"{api}/releases/tags/"):
                    t = path.rsplit("/", 1)[1]
                    return self._send(200, gh.release_json(t)) if t in gh.releases else \
                        self._send(404, {"message": "Not Found"})
                if path.startswith(f"{api}/commits/"):
                    t = path.rsplit("/", 1)[1]
                    assert self.headers.get("Accept") == "application/vnd.github.sha"
                    return self._send(200, gh.commits[t].encode(), "text/plain") \
                        if t in gh.commits else self._send(404, {"message": "No commit"})
            if host == "github.com" and path.startswith(f"/{REPO}/releases/download/"):
                t, n = path.split("/")[-2:]
                return self._send(302, headers=[("Location",
                                                 f"https://{gh.redirect_host}/dl/{t}/{n}")])
            if host.endswith(".githubusercontent.com") and path.startswith("/dl/"):
                t, n = path.split("/")[-2:]
                b = gh.files.get(t, {}).get(n)
                if b is None:
                    return self._send(404, b"nope", "text/plain")
                return self._send(200, b + gh.extra_bytes.get(n, b""),
                                  "application/octet-stream")
            return self._send(404, {"message": f"no stand-in for {host}{path}"})
    return H


# ---- Forgejo

class Forgejo:
    def __init__(self):
        self.users = {"victor"}
        self.orgs: list = []
        self.repos: dict = {}
        self.upstream = {TAG: COMMIT}          # what a mirror-sync brings from GitHub
        self.releases: dict = {}               # tag -> release (with "files")
        self.next_id = 100
        self.calls: list = []
        self.bad_auth: list = []
        self.uploads: list = []
        self.deleted: list = []
        self.upload_status: dict = {}
        self.migrate_body = None

    def _id(self):
        self.next_id += 1
        return self.next_id

    def rel_json(self, rel):
        return {k: v for k, v in rel.items() if k != "files"}


def _fj_handler(fj: Forgejo):
    class H(_Base):
        def _route(self, method):
            u = urllib.parse.urlsplit(self.path)
            parts = [urllib.parse.unquote(p) for p in u.path.split("/")]
            fj.calls.append((method, u.path))
            if self.headers.get("Authorization") != "token " + TOKEN:
                fj.bad_auth.append((method, u.path))
                return self._send(401, {"message": "token needed"})
            body = self._body()
            if method == "GET" and parts[1:4] == ["api", "v1", "users"]:
                ok = parts[4] in fj.users or parts[4] in fj.orgs
                return self._send(200 if ok else 404, {"login": parts[4]} if ok else {})
            if method == "POST" and u.path == "/api/v1/orgs":
                b = json.loads(body)
                assert b == {"username": b["username"], "visibility": "public"}
                fj.orgs.append(b["username"])
                return self._send(201, {"username": b["username"]})
            if method == "POST" and u.path == "/api/v1/repos/migrate":
                b = json.loads(body)
                fj.migrate_body = b
                fj.repos[(b["repo_owner"], b["repo_name"])] = {
                    "mirror": True, "original_url": b["clone_addr"], "tags": {}}
                return self._send(201, {"full_name": f"{b['repo_owner']}/{b['repo_name']}"})
            if parts[1:4] == ["api", "v1", "repos"] and len(parts) >= 6:
                key = (parts[4], parts[5])
                rp = fj.repos.get(key)
                rest = parts[6:]
                if rp is None:
                    return self._send(404, {"message": "no repo"})
                if method == "GET" and not rest:
                    return self._send(200, {"mirror": rp["mirror"],
                                            "original_url": rp["original_url"]})
                if method == "POST" and rest == ["mirror-sync"]:
                    rp["tags"] = dict(fj.upstream)
                    return self._send(200, b"", "text/plain")
                if method == "GET" and rest[:1] == ["tags"]:
                    sha = rp["tags"].get(rest[1])
                    return self._send(200, {"name": rest[1], "id": "f" * 40,
                                            "commit": {"sha": sha}}) if sha else \
                        self._send(404, {"message": "no tag"})
                if rest[:1] == ["releases"]:
                    if method == "GET" and rest[1:2] == ["tags"]:
                        rel = fj.releases.get(rest[2])
                        return self._send(200, fj.rel_json(rel)) if rel else \
                            self._send(404, {"message": "no release"})
                    if method == "POST" and len(rest) == 1:
                        b = json.loads(body)
                        rel = {"id": fj._id(), "tag_name": b["tag_name"], "name": b["name"],
                               "body": b["body"], "draft": b["draft"],
                               "prerelease": b["prerelease"], "assets": [], "files": {}}
                        fj.releases[b["tag_name"]] = rel
                        return self._send(201, fj.rel_json(rel))
                    rel = next((r for r in fj.releases.values() if str(r["id"]) == rest[1]),
                               None)
                    if rel is None:
                        return self._send(404, {"message": "no release"})
                    if method == "GET" and len(rest) == 2:
                        return self._send(200, fj.rel_json(rel))
                    if method == "DELETE" and rest[2:3] == ["assets"]:
                        aid = int(rest[3])
                        gone = [a for a in rel["assets"] if a["id"] == aid]
                        rel["assets"] = [a for a in rel["assets"] if a["id"] != aid]
                        for a in gone:
                            rel["files"].pop(a["name"], None)
                            fj.deleted.append(a["name"])
                        return self._send(204 if gone else 404, b"", "text/plain")
                    if method == "POST" and rest[2:3] == ["assets"]:
                        name = urllib.parse.parse_qs(u.query)["name"][0]
                        assert self.headers.get("Content-Type") == "application/octet-stream"
                        assert int(self.headers["Content-Length"]) == len(body)
                        st = fj.upload_status.get(name)
                        if st:
                            return self._send(st, {"message": "too big"})
                        if any(a["name"] == name for a in rel["assets"]):
                            return self._send(400, {"message": "exists"})
                        a = {"id": fj._id(), "name": name, "size": len(body),
                             "browser_download_url": "https://elsewhere.invalid/x"}
                        rel["assets"].append(a)
                        rel["files"][name] = body
                        fj.uploads.append(name)
                        return self._send(201, a)
            if method == "GET" and len(parts) == 7 and parts[3:5] == ["releases", "download"]:
                rel = fj.releases.get(parts[5])
                b = (rel or {}).get("files", {}).get(parts[6])
                return self._send(200, b, "application/octet-stream") if b is not None else \
                    self._send(404, b"no file", "text/plain")
            return self._send(404, {"message": f"no stand-in for {method} {u.path}"})

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_DELETE(self):
            self._route("DELETE")
    return H


# ------------------------------------------------------------------------- set-up

def _keys(app, protect=True):
    def add(raw):
        raw["clients"] = (raw.get("clients") or []) + [
            {"name": "adm359", "key_hash": hash_key(ADMIN_KEY), "scopes": ["admin"],
             "enabled": True},
            {"name": "op359", "key_hash": hash_key(OP_KEY), "scopes": ["operator"],
             "enabled": True}]
        if protect:
            raw.setdefault("client_auth", {})["protect_admin"] = True
    _svc(app).config_store.save(add)


def _server_row(app, url, fp, name=SERVER, enrolled=True):
    g = GS.store_svc(_svc(app))
    if not g.get(name):
        g.add(name, "", "test")
    _svc(app).db.execute("UPDATE git_servers SET url=?, tls_fingerprint=?, admin_user='victor', "
                         "enrolled_ts=? WHERE name=?",
                         (url, fp, time.time() if enrolled else None, name))


def _store_token(app, name=SERVER):
    st = _svc(app).secret_store
    if st.state() == "uninitialized":
        st.initialize(PASS, "test")
    st.define(GS.ROUTER_GROUP, GS.token_secret_name(name), "", "git server admin token")
    st.set_value(GS.ROUTER_GROUP, GS.token_secret_name(name), TOKEN, "test")


@pytest.fixture()
def cp(app, client, tmp_path, monkeypatch):
    """Both stand-ins running, the git server enrolled with its token, the local source saved."""
    _keys(app)
    gh, fj = GitHub(), Forgejo()
    gsrv, _gc = _serve(_gh_handler(gh), tmp_path, "gh")
    fsrv, fc = _serve(_fj_handler(fj), tmp_path, "fj")
    url = f"https://127.0.0.1:{fsrv.server_address[1]}"
    _server_row(app, url, fc["fp"].upper())
    _store_token(app)
    connects = []

    def fake_connect(host, port, timeout):
        connects.append(host)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return http.client.HTTPSConnection("127.0.0.1", gsrv.server_address[1], timeout=timeout,
                                           context=ctx)
    monkeypatch.setattr(RCP, "_gh_connect", fake_connect)
    monkeypatch.setattr(RCP, "DISK_SPARE", 0)
    monkeypatch.setattr(RCP, "SYNC_POLL", 0.01)
    monkeypatch.setattr(RCP, "SYNC_WAIT", 0.3)
    r = client.post(CFG, headers=ADMIN, json={"release_local_url": url,
                                              "release_local_repo": LOCAL_REPO,
                                              "release_local_fingerprint": fc["fp"]})
    assert r.status_code == 200, r.text
    try:
        yield {"app": app, "c": client, "svc": _svc(app), "gh": gh, "fj": fj, "url": url,
               "fp": fc["fp"], "connects": connects, "tmp": tmp_path}
    finally:
        assert RCP.wait(30)
        gsrv.shutdown()
        fsrv.shutdown()
        gsrv.server_close()
        fsrv.server_close()


def _copy(e, headers=ADMIN):
    r = e["c"].post(COPY, headers=headers)
    assert r.status_code == 202, r.text
    assert r.json() == {"started": True}
    assert RCP.wait(30)
    return e["c"].get(GET, headers=ADMIN).json()["copy"]


def _events(e, source):
    return [{**r, "d": json.loads(r["detail"] or "{}")} for r in e["svc"].db.query(
        "SELECT * FROM event_log WHERE source=? ORDER BY id", (source,))]


def _alerts(e, like="release_copy%"):
    return e["svc"].db.query("SELECT * FROM cc_alerts WHERE dedupe_key LIKE ? ORDER BY "
                             "created_ts", (like,))


def _last(e, tag=TAG):
    return RCP.last(e["svc"])[tag]


def _tmp_left(e):
    root = e["tmp"] / "release-copy"
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


def _no_token_anywhere(e, *texts):
    db = e["svc"].db
    for table, cols in (("event_log", "message, detail"), ("kv", "key, value"),
                        ("cc_alerts", "title, detail")):
        for row in db.query(f"SELECT {cols} FROM {table}"):
            assert TOKEN not in json.dumps(row), (table, row)
    for t in texts:
        assert TOKEN not in t


ORDER = ["FoundryClient-1.AppImage", "FoundryClientSetup-1.exe",
         "foundry_router-1-py3-none-any.whl", "ASSETS.SHA256SUMS.sig", "ASSETS.SHA256SUMS",
         "SHA256SUMS.sig", "SHA256SUMS"]


# ------------------------------------------------------------------------- ready()

def test_ready_refusals_and_their_codes(app, client, tmp_path):
    _keys(app)
    c = client.get(GET, headers=ADMIN).json()["copy"]
    assert c["ready"] is False and c["code"] == "no_local_source"
    assert c["text"] == "save the local source (URL, repository, fingerprint) first"
    assert c["state"] == {"state": "idle"} and c["last"] == [] and c["auto"] is False
    r = client.post(COPY, headers=ADMIN)
    assert r.status_code == 409 and r.json()["code"] == "no_local_source", r.text
    # saved, but no git server is enrolled at that URL
    fp = "ab" * 32
    url = "https://git.lan:3000"
    assert client.post(CFG, headers=ADMIN, json={"release_local_url": url,
                                                 "release_local_repo": LOCAL_REPO,
                                                 "release_local_fingerprint": fp}
                       ).status_code == 200
    r = client.post(COPY, headers=ADMIN)
    assert r.status_code == 409 and r.json()["code"] == "not_enrolled"
    assert "enrol the git server at https://git.lan:3000 on Access → Git servers first" in \
        r.json()["error"]
    # a row at that URL that is not enrolled yet does not count
    _server_row(app, url, fp.upper(), enrolled=False)
    assert client.post(COPY, headers=ADMIN).json()["code"] == "not_enrolled"
    # enrolled, with another certificate (the URL compared without case or a trailing slash)
    _server_row(app, "https://GIT.lan:3000/", "CD" * 32)
    r = client.post(COPY, headers=ADMIN)
    assert r.status_code == 409 and r.json()["code"] == "fingerprint_differs", r.text
    # the same certificate, but the secret store has no passphrase yet
    _server_row(app, "https://GIT.lan:3000/", "AB" * 32)
    r = client.post(COPY, headers=ADMIN)
    assert r.status_code == 503 and r.json()["code"] == "secrets_locked", r.text
    assert client.get(GET, headers=ADMIN).json()["copy"]["code"] == "secrets_locked"
    st = _svc(app).secret_store
    st.initialize(PASS, "test")
    r = client.post(COPY, headers=ADMIN)
    assert r.status_code == 503 and r.json()["code"] == "no_token", r.text
    assert client.get(GET, headers=ADMIN).json()["copy"]["code"] == "no_token"
    _store_token(app)
    c = client.get(GET, headers=ADMIN).json()["copy"]
    assert c["ready"] is True and c["code"] == "" and SERVER in c["text"]
    assert LOCAL_REPO in c["text"]
    st.lock()
    assert client.get(GET, headers=ADMIN).json()["copy"]["code"] == "secrets_locked"
    assert client.post(COPY, headers=ADMIN).json()["code"] == "secrets_locked"
    assert not RCP.running()


# ------------------------------------------------------------------------- strict admin

def test_strict_admin_refusals_and_the_chat_deny_list(app, client):
    _keys(app, protect=False)
    for h in ({}, CHAT, OP):
        r = client.post(COPY, headers=h)
        assert r.status_code == 403 and r.json()["code"] == "forbidden", r.text
        assert "admin's sign-in or an admin-scoped key" in r.json()["error"]
    assert _svc(app).db.kv_get(RCP.STATE_KV) is None
    why = CRT._admin_path_problem(COPY, "POST")
    assert "not available from the chat" in why and "Fleet → Setup → Releases" in why


def test_a_users_session_is_refused(users_env):  # noqa: F811
    son, son_h = _signed_in(users_env, "son")
    assert son.post(COPY, headers=son_h).status_code == 403
    vic, vic_h = _signed_in(users_env, "victor")
    r = vic.post(COPY, headers=vic_h)
    assert r.status_code == 409 and r.json()["code"] == "no_local_source", r.text


# ------------------------------------------------------------------------- a full copy

def test_a_full_copy_then_a_second_that_skips_everything(cp, caplog):
    caplog.set_level(logging.DEBUG)
    e = cp
    files = e["gh"].add()
    c = _copy(e)
    fj = e["fj"]
    assert fj.bad_auth == []                               # every call carried the token
    # the owner did not exist: an org, then the pull mirror of GitHub
    assert fj.orgs == ["foundry"]
    b = fj.migrate_body
    assert b["clone_addr"] == f"https://github.com/{REPO}.git" and b["mirror"] is True
    assert b["repo_owner"] == "foundry" and b["repo_name"] == "releases"
    assert b["private"] is False and b["service"] == "git" and b["mirror_interval"] == "10m0s"
    assert b["description"] == f"Foundry-Router releases, a mirror of GitHub {REPO}"
    assert ("POST", "/api/v1/repos/foundry/releases/mirror-sync") in fj.calls
    rel = fj.releases[TAG]
    assert rel["name"] == f"Foundry-Router {TAG}" and rel["prerelease"] is False
    assert rel["body"].startswith(f"Copied from GitHub https://github.com/{REPO}/releases/tag/"
                                  f"{TAG} by Foundry-Router v{__version__}.")
    assert "Do not edit or add files here" in rel["body"]
    assert fj.uploads == ORDER                             # SHA256SUMS last
    assert rel["files"] == files
    assert {a["name"]: a["size"] for a in rel["assets"]} == {n: len(b) for n, b in files.items()}
    res = _last(e)
    assert res["result"] == "ok" and res["copied"] == 7 and res["skipped"] == 0
    assert res["bytes"] == sum(len(b) for b in files.values())
    assert res["commit"] == COMMIT and res["sig"] == "unpinned" and res["by"] == "adm359"
    assert c["last"][0]["tag"] == TAG and c["last"][0]["result"] == "ok"
    assert c["state"]["state"] == "idle"
    st = _events(e, RCP.EV_STARTED)
    assert len(st) == 1 and st[0]["d"]["tags"] == [TAG] and st[0]["d"]["by"] == "adm359"
    done = _events(e, RCP.EV_DONE)
    assert len(done) == 1 and done[0]["d"] == {"event": RCP.EV_DONE, "tag": TAG, "copied": 7,
                                               "skipped": 0, "commit": COMMIT,
                                               "sig": "unpinned", "assets_sig": "unpinned"}
    assert res["assets_sig"] == "unpinned"
    assert _events(e, RCP.EV_FAILED) == [] and _alerts(e) == []
    # GitHub hosts only; the download went through the redirect to the asset host
    assert set(e["connects"]) <= {"api.github.com", "github.com",
                                  "release-assets.githubusercontent.com"}
    assert "release-assets.githubusercontent.com" in e["connects"]
    assert _tmp_left(e) == []
    # the second copy skips everything (the four sums files compared by their bytes)
    fj.uploads.clear()
    _copy(e)
    res = _last(e)
    assert res["result"] == "ok" and res["copied"] == 0 and res["skipped"] == 7
    assert fj.uploads == [] and fj.deleted == [] and fj.orgs == ["foundry"]
    assert len([x for x in fj.calls if x[1] == "/api/v1/repos/migrate"]) == 1
    # the tag already matched: no second mirror-sync
    assert len([x for x in fj.calls if x[1].endswith("/mirror-sync")]) == 1
    _no_token_anywhere(e, e["c"].get(GET, headers=ADMIN).text, caplog.text)
    assert _tmp_left(e) == []


def test_the_newest_release_is_copied_beside_the_routers_own(cp):
    e = cp
    e["gh"].add()
    e["gh"].add("v9.9.9", files={"FoundryClient-9.AppImage": b"N" * 700})
    e["gh"].latest = "v9.9.9"
    e["fj"].upstream["v9.9.9"] = COMMIT
    c = _copy(e)
    assert [r["tag"] for r in c["last"]] == ["v9.9.9", TAG]
    assert _events(e, RCP.EV_STARTED)[0]["d"]["tags"] == [TAG, "v9.9.9"]
    assert e["fj"].releases["v9.9.9"]["files"]["FoundryClient-9.AppImage"] == b"N" * 700
    # the newest release's commit was asked under its own tag; its sig names its own release
    assert _last(e, "v9.9.9")["sig"] == "unpinned"


def test_a_changed_asset_is_deleted_and_uploaded_again(cp):
    e = cp
    files = e["gh"].add()
    _copy(e)
    fj = e["fj"]
    rel = fj.releases[TAG]
    # one asset of another size, and SHA256SUMS of the same size with other bytes
    a = next(x for x in rel["assets"] if x["name"] == "FoundryClient-1.AppImage")
    a["size"] = 10
    rel["files"]["FoundryClient-1.AppImage"] = b"x" * 10
    rel["files"]["SHA256SUMS"] = b"0" * len(files["SHA256SUMS"])
    fj.uploads.clear()
    _copy(e)
    assert fj.deleted == ["FoundryClient-1.AppImage", "SHA256SUMS"]
    assert fj.uploads == ["FoundryClient-1.AppImage", "SHA256SUMS"]
    assert rel["files"] == files
    res = _last(e)
    assert res["result"] == "ok" and res["copied"] == 2 and res["skipped"] == 5


def test_an_existing_lan_release_is_used_as_it_is(cp):
    e = cp
    e["gh"].add()
    e["fj"].repos[("foundry", "releases")] = {"mirror": True, "tags": {TAG: COMMIT},
                                              "original_url": f"https://github.com/{REPO}"}
    e["fj"].releases[TAG] = {"id": 7, "tag_name": TAG, "name": "hand made", "body": "mine",
                             "draft": False, "prerelease": True, "assets": [], "files": {}}
    _copy(e)
    rel = e["fj"].releases[TAG]
    assert rel["name"] == "hand made" and rel["body"] == "mine" and rel["id"] == 7
    assert e["fj"].orgs == [] and e["fj"].migrate_body is None     # the mirror was there
    assert _last(e)["result"] == "ok" and e["fj"].uploads == ORDER


# ------------------------------------------------------------------------- refusals on the way

def _failed(e, step, *words):
    res = _last(e)
    assert res["result"] == "failed" and res["step"] == step, res
    for w in words:
        assert w in res["why"], (w, res["why"])
    ev = _events(e, RCP.EV_FAILED)
    assert ev and ev[-1]["d"]["tag"] == TAG and ev[-1]["d"]["step"] == step
    al = _alerts(e, RCP.ALERT_FAILED + TAG)
    assert len(al) == 1 and al[0]["severity"] == "warning" and al[0]["kind"] == "release_copy"
    assert res["why"] in al[0]["title"] and "Fleet → Setup → Releases" in al[0]["detail"]
    _no_token_anywhere(e)
    assert _tmp_left(e) == []
    return res


@pytest.mark.parametrize("original,mirror", [
    ("https://github.com/someone/else.git", True),
    (f"https://github.com/{REPO}.git", False)])
def test_a_repository_that_is_not_the_mirror_is_never_touched(cp, original, mirror):
    e = cp
    e["gh"].add()
    e["fj"].repos[("foundry", "releases")] = {"mirror": mirror, "original_url": original,
                                              "tags": {}}
    _copy(e)
    _failed(e, "mirror", "foundry/releases on git-lan exists and is not a mirror of "
                         f"https://github.com/{REPO}: choose another local repository")
    assert not [x for x in e["fj"].calls if x[0] != "GET"]
    assert e["fj"].releases == {}


def test_a_tag_that_never_arrives(cp):
    e = cp
    e["gh"].add()
    e["fj"].upstream = {}
    _copy(e)
    _failed(e, "sync", f"the LAN mirror has no tag {TAG} after 1 minute")
    assert e["fj"].releases == {}


def test_a_commit_that_differs(cp):
    e = cp
    e["gh"].add()
    e["fj"].upstream = {TAG: "b2" * 20}
    _copy(e)
    _failed(e, "sync", "b2" * 20, COMMIT, "they differ")


def test_a_hash_that_differs_from_assets_sha256sums_stops_there(cp):
    e = cp
    files = {"FoundryClientSetup-1.exe": b"E" * 3000, "FoundryClient-1.AppImage": b"A" * 5000,
             "foundry_router-1-py3-none-any.whl": b"W" * 1200}
    asums = (f"{hashlib.sha256(files['FoundryClient-1.AppImage']).hexdigest()}  "
             f"FoundryClient-1.AppImage\n{'9' * 64}  FoundryClientSetup-1.exe\n"
             f"{hashlib.sha256(files['foundry_router-1-py3-none-any.whl']).hexdigest()}  "
             f"foundry_router-1-py3-none-any.whl\n@release  {TAG[1:]}\n@file  ASSETS.SHA256SUMS\n")
    e["gh"].add(files=files, assets_sums=asums)
    _copy(e)
    _failed(e, "assets", "FoundryClientSetup-1.exe's SHA-256 is "
            + hashlib.sha256(files["FoundryClientSetup-1.exe"]).hexdigest(), "9" * 64)
    assert e["fj"].uploads == ["FoundryClient-1.AppImage"]        # nothing after it


def test_a_413_names_git_server_update(cp):
    e = cp
    e["gh"].add()
    e["fj"].upload_status["FoundryClientSetup-1.exe"] = 413
    _copy(e)
    res = _failed(e, "assets", "git-lan refused FoundryClientSetup-1.exe (1 MB): Forgejo's "
                               "[attachment] MAX_SIZE may be too low: run `git-server.sh update`"
                               " on the git server (twice if its git-server.sh is older than "
                               "v0.181.359: the first run updates the script)")
    assert e["fj"].uploads == ["FoundryClient-1.AppImage"] and res["copied"] == 1
    # the server's own text is quoted last, as the server's
    assert res["said"] == "too big"
    al = _alerts(e, RCP.ALERT_FAILED + TAG)
    assert al[0]["detail"].endswith(" The server said: too big")
    seq = al[0]["seq"]
    # another refusal of the same tag later: one alert, its text updated through the alert API
    # (a new seq, so the bell sees it)
    e["fj"].upload_status["FoundryClientSetup-1.exe"] = 422
    _copy(e)
    al = _alerts(e, RCP.ALERT_FAILED + TAG)
    assert len(al) == 1 and "refused FoundryClientSetup-1.exe (HTTP 422)" in al[0]["title"]
    assert "MAX_SIZE" not in al[0]["title"] and al[0]["status"] == "new"
    assert al[0]["detail"].endswith(" The server said: too big") and al[0]["seq"] > seq
    log = [r["event"] for r in e["svc"].db.query(
        "SELECT event FROM cc_alert_log WHERE alert_id=? ORDER BY rowid", (al[0]["alert_id"],))]
    assert log == ["raised", "resolved", "raised"]
    # the same reason again: nothing new
    seq = al[0]["seq"]
    _copy(e)
    assert _alerts(e, RCP.ALERT_FAILED + TAG)[0]["seq"] == seq
    # a later ok copy resolves it, a dismissed one too
    e["svc"].db.execute("UPDATE cc_alerts SET status='dismissed' WHERE dedupe_key=?",
                        (RCP.ALERT_FAILED + TAG,))
    e["fj"].upload_status.clear()
    _copy(e)
    assert _last(e)["result"] == "ok"
    assert _alerts(e, RCP.ALERT_FAILED + TAG)[0]["status"] == "resolved"


def test_a_500_or_a_broken_upload_of_a_big_asset_names_max_size(cp, monkeypatch):
    e = cp
    e["gh"].add()
    monkeypatch.setattr(RCP, "BIG_MB", 0)
    e["fj"].upload_status["FoundryClient-1.AppImage"] = 500
    _copy(e)
    _failed(e, "assets", "MAX_SIZE may be too low")
    monkeypatch.setattr(RCP, "BIG_MB", 100)
    _copy(e)
    res = _last(e)
    assert "MAX_SIZE" not in res["why"] and "HTTP 500" in res["why"]


@pytest.mark.parametrize("sig", ["other_bytes", "other_release", "garbage", "assets_other_bytes",
                                 "assets_other_file"])
def test_a_sig_that_does_not_verify_stops_before_anything(cp, sig):
    e = cp
    files = e["gh"].add()
    file, key = "SHA256SUMS", "sig"
    if sig == "other_bytes":
        files["SHA256SUMS.sig"] = py_sign(KEY[0], KEY[1], b"something else").encode()
        want = "is invalid"
    elif sig == "other_release":
        other = files["SHA256SUMS"].replace(f"@release  {TAG[1:]}".encode(), b"@release  0.0.1")
        files["SHA256SUMS"] = other
        files["SHA256SUMS.sig"] = py_sign(KEY[0], KEY[1], other).encode()
        want = "signed for another release or file"
    elif sig == "garbage":
        files["SHA256SUMS.sig"] = (b"-----BEGIN SSH SIGNATURE-----\nnope\n"
                                   b"-----END SSH SIGNATURE-----\n")
        want = "is bad_format"
    elif sig == "assets_other_bytes":
        file, key = "ASSETS.SHA256SUMS", "assets_sig"
        files["ASSETS.SHA256SUMS.sig"] = py_sign(KEY[0], KEY[1], b"something else").encode()
        want = "is invalid"
    else:
        # ASSETS.SHA256SUMS signed, but its @file names SHA256SUMS (another file's signed text)
        file, key = "ASSETS.SHA256SUMS", "assets_sig"
        other = files["ASSETS.SHA256SUMS"].replace(b"@file  ASSETS.SHA256SUMS",
                                                   b"@file  SHA256SUMS")
        files["ASSETS.SHA256SUMS"] = other
        files["ASSETS.SHA256SUMS.sig"] = py_sign(KEY[0], KEY[1], other).encode()
        want = "signed for another release or file"
    _copy(e)
    res = _failed(e, "verify", f"GitHub's {file}.sig for {TAG}", want, "nothing is copied")
    assert res[key] in ("invalid", "bad_format")
    # checked before the git server is touched
    assert e["fj"].calls == [] and e["fj"].releases == {}


def test_no_sig_is_recorded_as_none_and_the_copy_goes_on(cp):
    e = cp
    e["gh"].add(sign=False)
    _copy(e)
    res = _last(e)
    assert res["result"] == "ok" and res["sig"] == "none"
    assert e["fj"].uploads[-1] == "SHA256SUMS" and "SHA256SUMS.sig" not in e["fj"].uploads


def test_a_redirect_to_another_host_is_refused(cp):
    e = cp
    e["gh"].add()
    e["gh"].redirect_host = "evil.example.net"
    _copy(e)
    # the first download (a sums file, read before anything else) is refused
    _failed(e, "verify", "GitHub sent a redirect to evil.example.net, a host the copy does "
                         "not read")
    assert "evil.example.net" not in e["connects"]
    assert e["fj"].calls == []


def test_the_size_caps(cp, monkeypatch):
    e = cp
    e["gh"].add()
    monkeypatch.setattr(RCP, "ASSET_CAP", 4000)
    _copy(e)
    _failed(e, "assets", "FoundryClient-1.AppImage is 5000 bytes, over the 4000 bytes limit")
    assert e["fj"].uploads == []
    # more bytes served than GitHub's size: refused, nothing of it uploaded
    monkeypatch.setattr(RCP, "ASSET_CAP", 1 << 30)
    e["gh"].extra_bytes["FoundryClientSetup-1.exe"] = b"more"
    _copy(e)
    res = _failed(e, "assets", "FoundryClientSetup-1.exe")
    assert "FoundryClientSetup-1.exe" not in e["fj"].uploads
    assert res["copied"] == 1                              # the AppImage went before it


def test_the_disk_check(cp, monkeypatch):
    e = cp
    e["gh"].add()
    monkeypatch.setattr(RCP, "DISK_SPARE", 1 << 62)
    _copy(e)
    _failed(e, "assets", "the router's disk has", "1 GiB to spare")
    assert e["fj"].uploads == []


@pytest.mark.parametrize("bad", ["bad name.exe", "a/b.exe", "..%2Fx", "..", "...", "setup.exe.",
                                 "x."])
def test_an_asset_name_is_refused_before_anything_is_uploaded(cp, bad):
    e = cp
    e["gh"].add(bad_names=[bad])
    _copy(e)
    _failed(e, "github", "has an asset name the copy refuses")
    assert e["fj"].calls == []                             # refused before the git server


def test_a_release_github_does_not_have_is_not_on_github_yet(cp):
    e = cp
    c = _copy(e)
    res = _last(e)
    assert res["result"] == "missing" and res["step"] == "github"
    assert res["why"] == f"not on GitHub yet: GitHub has no release {TAG}"
    assert c["last"][0]["result"] == "missing"
    # as the hourly check: no alert, no failed event for the tag
    assert _alerts(e) == []
    ev = _events(e, RCP.EV_FAILED)
    assert [x["d"]["tag"] for x in ev] == [""]
    assert "newest release could not be read" in ev[0]["message"]
    assert e["fj"].calls == []


# ------------------------------------------------------------------------- running, stale

def test_409_while_a_copy_runs_and_a_stale_running(cp):
    e = cp
    assert RCP._LOCK.acquire(blocking=False)
    try:
        e["svc"].db.kv_set(RCP.STATE_KV, json.dumps({"state": "running", "since": 1797595200.0,
                                                     "tag": TAG, "step": "sync", "by": "x"}))
        r = e["c"].post(COPY, headers=ADMIN)
        assert r.status_code == 409, r.text
        d = r.json()
        assert d["code"] == "running" and d["since"] == 1797595200.0 and d["tag"] == TAG
        assert d["step"] == "sync"
        assert e["c"].get(GET, headers=ADMIN).json()["copy"]["state"]["state"] == "running"
    finally:
        RCP._LOCK.release()
    assert _events(e, RCP.EV_FAILED) == []
    # the router restarted mid-copy: the kept running reads as failed and blocks nothing; it
    # is recorded once (an event at step "restart" and a failed result for its tag)
    for _ in range(3):
        c = e["c"].get(GET, headers=ADMIN).json()["copy"]
        st = c["state"]
        assert st["state"] == "failed" and st["why"] == RCP.STOPPED and st["tag"] == TAG
    ev = _events(e, RCP.EV_FAILED)
    assert len(ev) == 1 and ev[0]["d"] == {"event": RCP.EV_FAILED, "tag": TAG,
                                           "why": RCP.STOPPED, "step": "restart"}
    res = _last(e)
    assert res["result"] == "failed" and res["step"] == "restart" and res["why"] == RCP.STOPPED
    assert res["by"] == "x" and c["last"][0]["result"] == "failed"
    assert _alerts(e) == []
    e["gh"].add()
    _copy(e)
    assert _last(e)["result"] == "ok"
    assert e["c"].get(GET, headers=ADMIN).json()["copy"]["state"]["state"] == "idle"


# ------------------------------------------------------------------------- auto

def _auto_on(e, on=True):
    r = e["c"].post(CFG, headers=ADMIN, json={"release_copy_auto": on})
    assert r.status_code == 200, r.text


def test_auto_off_does_nothing(cp):
    e = cp
    e["gh"].add()
    assert RCP.auto(e["svc"]) == "off"
    assert e["connects"] == [] and e["fj"].calls == []


def test_auto_copies_a_missing_tag_and_then_nothing(cp):
    e = cp
    e["gh"].add()
    _auto_on(e)
    assert RCP.auto(e["svc"]) == "started"
    assert RCP.wait(30)
    res = _last(e)
    assert res["result"] == "ok" and res["by"] == "auto"
    assert _events(e, RCP.EV_STARTED)[-1]["d"] == {"event": RCP.EV_STARTED, "tags": [TAG],
                                                   "by": "auto"}
    e["fj"].uploads.clear()
    assert RCP.auto(e["svc"]) == "nothing"                 # complete: SHA256SUMS bytes equal
    assert e["fj"].uploads == []


def test_auto_not_ready_does_nothing_and_raises_nothing(cp):
    e = cp
    e["gh"].add()
    _auto_on(e)
    e["svc"].secret_store.lock()
    assert RCP.auto(e["svc"]) == "not_ready"
    assert e["connects"] == [] and _alerts(e) == []


def test_auto_a_failed_tag_waits_six_hours_and_the_behind_alert(cp):
    e = cp
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2 * 86400))
    e["gh"].add(published=old)
    _auto_on(e)
    e["fj"].upload_status["FoundryClient-1.AppImage"] = 413
    now = time.time()
    assert RCP.auto(e["svc"], now) == "started"
    assert RCP.wait(30) and _last(e)["result"] == "failed"
    al = _alerts(e, RCP.ALERT_BEHIND)
    assert len(al) == 1 and al[0]["status"] == "new" and TAG in al[0]["title"]
    assert "more than 24 hours ago" in al[0]["detail"]
    # within 6 hours the failed tag waits
    e["fj"].upload_status.clear()
    assert RCP.auto(e["svc"], now + 3600) == "nothing"
    assert len(_events(e, RCP.EV_STARTED)) == 1
    # after 6 hours it is tried again; the ok copy resolves both alerts
    assert RCP.auto(e["svc"], now + 6 * 3600 + 60) == "started"
    assert RCP.wait(30) and _last(e)["result"] == "ok"
    assert _alerts(e, RCP.ALERT_BEHIND)[0]["status"] == "resolved"
    assert _alerts(e, RCP.ALERT_FAILED + TAG)[0]["status"] == "resolved"
    assert RCP.auto(e["svc"], now + 7 * 3600) == "nothing"
    assert len(_alerts(e)) == 2
    _no_token_anywhere(e)


def test_auto_no_behind_alert_for_a_recent_release(cp):
    e = cp
    e["gh"].add(published=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    _auto_on(e)
    e["fj"].upload_status["FoundryClient-1.AppImage"] = 413
    assert RCP.auto(e["svc"]) == "started"
    assert RCP.wait(30)
    assert _alerts(e, RCP.ALERT_BEHIND) == []


def test_the_card_never_holds_the_copy_lock_and_a_start_waits_a_moment(cp):
    """Code review (v0.181.359): the card's stale check took the copy lock even when idle, so a
    Copy now in that moment answered 409 "running"."""
    import threading
    e = cp
    held = []

    class Spy:
        def acquire(self, *a, **k):
            held.append((a, k))
            return RCP_LOCK.acquire(*a, **k)

        def release(self):
            RCP_LOCK.release()

        def locked(self):
            return RCP_LOCK.locked()

    RCP_LOCK = RCP._LOCK
    RCP._LOCK = Spy()
    try:
        for _ in range(3):
            assert e["c"].get(GET, headers=ADMIN).json()["copy"]["state"]["state"] == "idle"
        assert held == []                     # idle: the card's reads never take the lock
    finally:
        RCP._LOCK = RCP_LOCK
    # a start that finds the lock held for a moment waits for it instead of answering 409
    e["gh"].add()
    assert RCP._LOCK.acquire(blocking=False)
    threading.Timer(0.5, RCP._LOCK.release).start()
    r = e["c"].post(COPY, headers=ADMIN)
    assert r.status_code == 202, r.text
    assert RCP.wait(30) and _last(e)["result"] == "ok"


def test_the_hourly_loop_calls_auto_every_hour():
    """auto() itself returns at once when off (it clears the behind alert and keeps its
    outcome), so the loop calls it whatever the switch says."""
    import inspect

    from foundry_router import main
    src = inspect.getsource(main)
    i = src.index("git_repos.check_mirrors, self)")
    block = src[i:i + 1400]
    assert "await asyncio.wait_for(asyncio.to_thread(release_copy.auto, self),\n" \
        "                                       timeout=release_copy.AUTO_BOUND)" in block
    t = block.index("except asyncio.TimeoutError:")
    assert block.index("release_copy.auto") < t < block.index('log.exception("release copy check failed")')
    assert "auto_on" not in block
    assert 'log.exception("release copy check failed")' in block


# ------------------------------------------------------------------------- the setting

def test_the_auto_setting_saves_as_a_bool_with_protection(app, client):
    _keys(app, protect=False)
    svc = _svc(app)
    d = client.get(GET, headers=ADMIN).json()
    assert d["values"]["release_copy_auto"] is False and d["defaults"]["release_copy_auto"] is False
    for bad in (1, 0, "true", None, [True]):
        r = client.post(CFG, headers=ADMIN, json={"release_copy_auto": bad})
        assert r.status_code == 400 and r.json()["error"] == "release_copy_auto: true or false", \
            (bad, r.text)
    # any other key stays a string
    r = client.post(CFG, headers=ADMIN, json={"release_order": True})
    assert r.status_code == 400 and r.json()["error"] == "release_order: a string"
    # on is a non-default value: admin protection (or users) first
    r = client.post(CFG, headers=ADMIN, json={"release_copy_auto": True})
    assert r.status_code == 409 and r.json()["code"] == "protection_off"
    assert client.post(CFG, headers=ADMIN, json={"release_copy_auto": False}).status_code == 200
    assert "releases" not in svc.config_store.raw
    _keys(app)
    r = client.post(CFG, headers=ADMIN, json={"release_copy_auto": True})
    assert r.status_code == 200, r.text
    assert r.json()["values"]["release_copy_auto"] is True
    assert svc.config_store.raw["releases"] == {"release_copy_auto": True}
    assert "release_copy_auto: true" in svc.config_store.path.read_text(encoding="utf-8")
    assert client.get(GET, headers=ADMIN).json()["copy"]["auto"] is True
    # not a source setting: the open answer and the effective sources do not change
    assert client.get(OPEN).json() == _default_answer()
    ev = [json.loads(x["detail"]) for x in svc.db.query(
        "SELECT * FROM event_log WHERE source=? ORDER BY id", (R.EVENT,))]
    assert ev[-1]["old"] == {"release_copy_auto": False}
    assert ev[-1]["new"] == {"release_copy_auto": True}
    msg = svc.db.query("SELECT message FROM event_log WHERE source=? ORDER BY id",
                       (R.EVENT,))[-1]["message"]
    assert "release_copy_auto: off -> on" in msg
    # only the copy switch changed: it decides no machine's code source, so no alert
    al = svc.db.query("SELECT * FROM cc_alerts WHERE kind='release_source'")
    assert al == []
    # a save of other keys keeps it (and alerts: a source key changed)
    r = client.post(CFG, headers=ADMIN, json={"release_order": "local"})
    assert svc.config_store.raw["releases"] == {"release_copy_auto": True,
                                                "release_order": "local"}
    al = svc.db.query("SELECT * FROM cc_alerts WHERE kind='release_source'")
    assert len(al) == 1 and "release_order: github -> local" in al[0]["title"]
    # off together with a source key: the alert names both; off again removes the table
    client.post(CFG, headers=ADMIN, json={"release_order": "github", "release_copy_auto": False})
    assert "releases" not in svc.config_store.raw
    assert "release_copy_auto" not in svc.config_store.path.read_text(encoding="utf-8")
    al = svc.db.query("SELECT * FROM cc_alerts WHERE kind='release_source' ORDER BY created_ts")
    assert len(al) == 2 and "release_copy_auto: on -> off" in al[1]["title"]
    assert "release_order: local -> github" in al[1]["title"]
    assert len(svc.db.query("SELECT * FROM event_log WHERE source=?", (R.EVENT,))) == 3


def test_the_routes_are_admin_classified(app):
    from foundry_router import route_classes as RC
    assert RC.classify(COPY) == "admin"
    assert any(p == COPY for p, _, _ in RC.table(app))


# ------------------------------------------------------------------------- the review's fixes

def test_complete_needs_every_asset_by_name_and_size(cp):
    """A copy made while GitHub still added files: SHA256SUMS alone no longer makes it
    complete; every GitHub asset must be on the LAN, once, by name and size."""
    e = cp
    e["gh"].add()
    _auto_on(e)
    assert RCP.auto(e["svc"]) == "started"
    assert RCP.wait(30) and _last(e)["result"] == "ok"
    assert RCP.auto(e["svc"]) == "nothing"
    rel = e["fj"].releases[TAG]
    rel["assets"] = [a for a in rel["assets"] if a["name"] != "FoundryClientSetup-1.exe"]
    rel["files"].pop("FoundryClientSetup-1.exe")
    e["fj"].uploads.clear()
    assert RCP.auto(e["svc"]) == "started"
    assert RCP.wait(30) and _last(e)["result"] == "ok"
    assert e["fj"].uploads == ["FoundryClientSetup-1.exe"]
    # an asset of another size is not complete either
    a = next(x for x in rel["assets"] if x["name"] == "FoundryClient-1.AppImage")
    a["size"] = 3
    assert RCP.auto(e["svc"]) == "started"
    assert RCP.wait(30) and _last(e)["result"] == "ok"
    assert RCP.auto(e["svc"]) == "nothing"


def test_a_release_github_is_still_building_waits_without_an_alert(cp):
    e = cp
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2 * 86400))
    e["gh"].add(no_assets_sums=True, published=old)
    c = _copy(e)
    res = _last(e)
    want = (f"GitHub is still building {TAG} (its client files come after SHA256SUMS): the copy "
            "tries again later")
    assert res["result"] == "waiting" and res["why"] == want and res["step"] == "github"
    assert c["last"][0]["result"] == "waiting"
    assert e["fj"].calls == [] and e["fj"].uploads == []        # nothing uploaded
    ev = _events(e, RCP.EV_WAITING)
    assert len(ev) == 1 and ev[0]["d"] == {"event": RCP.EV_WAITING, "tag": TAG, "why": want}
    assert _events(e, RCP.EV_FAILED) == [] and _alerts(e, RCP.ALERT_FAILED + "%") == []
    # auto: no 6-hour wait (tried again the next hour); after 24 hours the behind alert names
    # a release whose assets job never finished
    _auto_on(e)
    now = time.time()
    for k in range(3):
        assert RCP.auto(e["svc"], now + k * 3600) == "started"
        assert RCP.wait(30) and _last(e)["result"] == "waiting"
    assert len(_events(e, RCP.EV_WAITING)) == 1          # one event per wait, not one an hour
    assert _alerts(e, RCP.ALERT_FAILED + "%") == []
    al = _alerts(e, RCP.ALERT_BEHIND)
    assert len(al) == 1 and "assets job never finished" in al[0]["detail"]
    assert "no ASSETS.SHA256SUMS" in al[0]["detail"]
    # GitHub finishes: the next hour copies it and the behind alert clears
    e["gh"].add(published=old)
    assert RCP.auto(e["svc"], now + 4 * 3600) == "started"
    assert RCP.wait(30) and _last(e)["result"] == "ok"
    assert _alerts(e, RCP.ALERT_BEHIND)[0]["status"] == "resolved"
    assert RCP.auto(e["svc"], now + 5 * 3600) == "nothing"


def test_a_release_before_assets_sums_existed_copies_without_it(cp):
    e = cp
    e["gh"].add("v0.181.300", no_assets_sums=True)
    e["fj"].upstream["v0.181.300"] = COMMIT
    assert RCP.start(e["svc"], ["v0.181.300"], "t") == {"started": True}
    assert RCP.wait(30)
    res = _last(e, "v0.181.300")
    assert res["result"] == "ok", res
    assert "ASSETS.SHA256SUMS" not in e["fj"].uploads and e["fj"].uploads[-1] == "SHA256SUMS"


def _wrap_conn(monkeypatch, on_connect=None, on_send=None):
    orig = RCP._Ctx._conn

    def conn(self, timeout):
        u, c = orig(self, timeout)
        if on_connect:
            def connect():
                on_connect(c)
            c.connect = connect
        if on_send:
            real = c.send

            def send(data):
                on_send(data)
                return real(data)
            c.send = send
        return u, c
    monkeypatch.setattr(RCP._Ctx, "_conn", conn)


def test_a_tls_stream_closed_mid_upload_is_a_broken_upload_not_the_pin(cp, monkeypatch):
    """Forgejo refusing a body over MAX_SIZE can close the stream mid-body (ssl.SSLEOFError):
    that is a broken upload with the MAX_SIZE hint, never "not the pinned one"."""
    e = cp
    e["gh"].add()
    monkeypatch.setattr(RCP, "BIG_MB", 0)

    def eof(data):
        if bytes(data[:4]) == b"AAAA":
            raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
    _wrap_conn(monkeypatch, on_send=eof)
    _copy(e)
    res = _failed(e, "assets", "refused FoundryClient-1.AppImage", "MAX_SIZE may be too low")
    assert "pinned" not in res["why"]
    # below BIG_MB the broken upload is named as such
    monkeypatch.setattr(RCP, "BIG_MB", 100)
    _copy(e)
    res = _last(e)
    assert res["why"] == "the upload of FoundryClient-1.AppImage to git-lan broke (SSLEOFError)"


@pytest.mark.parametrize("err,want", [
    (ssl.SSLError("the server's certificate is not the pinned one"),
     "git-lan's certificate is not the pinned one: enrol it again if it was reinstalled"),
    (ssl.SSLError("handshake failure"), "cannot reach git-lan (SSLError)"),
    (ConnectionRefusedError(), "cannot reach git-lan (ConnectionRefusedError)")])
def test_only_the_pin_reads_as_a_certificate_problem(cp, monkeypatch, err, want):
    e = cp
    e["gh"].add()

    def fail(c):
        raise err
    _wrap_conn(monkeypatch, on_connect=fail)
    _copy(e)
    res = _failed(e, "assets", want)
    assert "MAX_SIZE" not in res["why"] and e["fj"].uploads == []


def test_start_releases_the_lock_when_its_thread_cannot_start(cp, monkeypatch):
    """The previous copy's thread is still alive in _THREAD: the lock is released anyway."""
    e = cp
    stop = threading.Event()
    prev = threading.Thread(target=stop.wait, daemon=True)
    prev.start()
    monkeypatch.setattr(RCP, "_THREAD", prev)

    class Bad(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")
    try:
        with monkeypatch.context() as m:
            m.setattr(RCP.threading, "Thread", Bad)
            with pytest.raises(RuntimeError):
                RCP.start(e["svc"], [TAG], "t")
        assert not RCP.running()
        assert RCP._THREAD is prev
        assert RCP.state(e["svc"]) == {"state": "idle"}           # no false `running` left
        assert _events(e, RCP.EV_FAILED) == []
    finally:
        stop.set()
        prev.join(5)


def test_stale_temp_folders_are_removed_and_temp_names_are_fixed(cp, monkeypatch):
    e = cp
    e["gh"].add()
    root = e["tmp"] / "release-copy"
    (root / "copy-old1").mkdir(parents=True)
    (root / "copy-old1" / "FoundryClient-1.AppImage").write_bytes(b"x" * 10)
    (root / "keep.txt").write_text("not ours", encoding="utf-8")
    names = []
    orig = RCP.gh_download

    def rec(url, dest, size, step, name=""):
        names.append((dest.name, name))
        return orig(url, dest, size, step, name)
    monkeypatch.setattr(RCP, "gh_download", rec)
    _copy(e)
    assert _last(e)["result"] == "ok"
    assert _tmp_left(e) == ["keep.txt"]
    assert sorted(n for _d, n in names) == ["FoundryClient-1.AppImage",
                                            "FoundryClientSetup-1.exe",
                                            "foundry_router-1-py3-none-any.whl"]
    assert all(re.fullmatch(r"asset-[0-9]+\.bin", d) for d, _n in names), names


def test_an_ok_copy_resolves_the_failed_alerts_of_older_tags(cp):
    e = cp
    e["gh"].add()
    for t in ("v0.181.1", "v0.100.999", "v99.0.0"):
        RCP._raise(e["svc"], RCP.ALERT_FAILED + t, f"Release copy of {t} failed: x", "x")
    e["svc"].db.execute("UPDATE cc_alerts SET status='dismissed' WHERE dedupe_key=?",
                        (RCP.ALERT_FAILED + "v0.100.999",))
    _copy(e)
    assert _last(e)["result"] == "ok"
    st = {r["dedupe_key"]: r["status"] for r in _alerts(e, RCP.ALERT_FAILED + "%")}
    assert st == {RCP.ALERT_FAILED + "v0.181.1": "resolved",
                  RCP.ALERT_FAILED + "v0.100.999": "resolved",
                  RCP.ALERT_FAILED + "v99.0.0": "new"}
    # a tag the same run tried is not cleared by the newer tag's ok copy (check of the fixes)
    RCP._raise(e["svc"], RCP.ALERT_FAILED + "v0.181.2", "Release copy of v0.181.2 failed: x", "x")
    ctx = RCP._prepare(e["svc"])
    ctx.tried |= {"v0.181.2"}
    RCP._resolve_older(e["svc"], TAG, "lan", ctx.tried - {TAG})
    st = {r["dedupe_key"]: r["status"] for r in _alerts(e, RCP.ALERT_FAILED + "%")}
    assert st[RCP.ALERT_FAILED + "v0.181.2"] == "new"
    RCP._resolve_older(e["svc"], TAG, "lan")
    st = {r["dedupe_key"]: r["status"] for r in _alerts(e, RCP.ALERT_FAILED + "%")}
    assert st[RCP.ALERT_FAILED + "v0.181.2"] == "resolved"


def test_auto_off_or_not_ready_clears_the_behind_alert_and_keeps_its_outcome(cp):
    e = cp
    svc = e["svc"]
    e["gh"].add()

    def behind():
        svc.db.kv_set(RCP.BEHIND_KV, json.dumps(TAG))
        RCP._raise(svc, RCP.ALERT_BEHIND, f"The git server has no complete copy of {TAG}", "d")
    behind()
    assert RCP.auto(svc, 1797595200.0) == "off"
    assert _alerts(e, RCP.ALERT_BEHIND)[0]["status"] == "resolved"
    assert svc.db.kv_get(RCP.AUTO_LAST_KV) is not None
    c = e["c"].get(GET, headers=ADMIN).json()["copy"]
    assert c["auto_last"] == {"at": 1797595200.0, "outcome": "off: the hourly copy is off"}
    assert e["connects"] == [] and e["fj"].calls == []
    _auto_on(e)
    behind()
    svc.secret_store.lock()
    assert RCP.auto(svc) == "not_ready"
    assert _alerts(e, RCP.ALERT_BEHIND)[0]["status"] == "resolved"
    c = e["c"].get(GET, headers=ADMIN).json()["copy"]
    assert c["auto_last"]["outcome"].startswith("not ready: the secret store could not give")
    assert e["connects"] == []


def test_auto_keeps_each_outcome(cp):
    e = cp
    e["gh"].add()
    _auto_on(e)
    assert RCP.auto(e["svc"]) == "started"
    assert RCP.wait(30)
    out = lambda: e["c"].get(GET, headers=ADMIN).json()["copy"]["auto_last"]["outcome"]  # noqa
    assert out() == f"started a copy of {TAG}"
    assert RCP.auto(e["svc"]) == "nothing"
    assert out() == f"nothing to copy: the git server has a complete copy of {TAG}"
    e["gh"].latest = "v404.0.0"
    assert RCP.auto(e["svc"]) == "github"
    assert out().startswith("GitHub could not be read: ")


def test_the_copy_stops_at_the_next_asset_after_four_hours(cp, monkeypatch):
    e = cp
    e["gh"].add()
    orig = RCP._lan_release

    def late(ctx, tag, gh):
        rel = orig(ctx, tag, gh)
        ctx.deadline = time.monotonic() - 1            # four hours have passed
        return rel
    monkeypatch.setattr(RCP, "_lan_release", late)
    _copy(e)
    _failed(e, "assets", "the copy ran for 4 hours")
    assert e["fj"].uploads == []
    # a copy already over its time stops before the next tag
    monkeypatch.setattr(RCP, "_lan_release", orig)
    monkeypatch.setattr(RCP, "MAX_RUN", -1)
    _copy(e)
    _failed(e, "github", "the copy ran for 4 hours")


def test_two_lan_assets_of_one_name_are_both_deleted(cp):
    e = cp
    files = e["gh"].add()
    fj = e["fj"]
    fj.repos[("foundry", "releases")] = {"mirror": True, "tags": {TAG: COMMIT},
                                         "original_url": f"https://github.com/{REPO}"}
    n = "FoundryClient-1.AppImage"
    fj.releases[TAG] = {"id": 7, "tag_name": TAG, "name": "x", "body": "", "draft": False,
                        "prerelease": False, "files": {n: files[n]},
                        "assets": [{"id": 8, "name": n, "size": len(files[n])},
                                   {"id": 9, "name": n, "size": len(files[n])}]}
    _copy(e)
    assert _last(e)["result"] == "ok"
    assert fj.deleted == [n, n] and fj.uploads.count(n) == 1
    assert [a["name"] for a in fj.releases[TAG]["assets"]].count(n) == 1


def test_a_commit_other_than_the_signed_one_fails(cp):
    e = cp
    e["gh"].add()
    e["gh"].commits[TAG] = "c3" * 20
    e["fj"].upstream[TAG] = "c3" * 20
    _copy(e)
    _failed(e, "verify", f"GitHub's SHA256SUMS for {TAG} names commit {COMMIT}, but the tag is "
                         f"commit {'c3' * 20}: nothing is copied")
    assert e["fj"].calls == []


def test_assets_sha256sums_naming_another_commit_fails(cp):
    e = cp
    files = {"FoundryClientSetup-1.exe": b"E" * 3000}
    asums = (f"{hashlib.sha256(files['FoundryClientSetup-1.exe']).hexdigest()}  "
             f"FoundryClientSetup-1.exe\n@release  {TAG[1:]}\n@file  ASSETS.SHA256SUMS\n"
             f"@commit  {'d4' * 20}\n")
    e["gh"].add(files=files, assets_sums=asums)
    _copy(e)
    _failed(e, "verify", f"GitHub's ASSETS.SHA256SUMS for {TAG} names commit {'d4' * 20}, but "
                         f"the tag is commit {COMMIT}: nothing is copied")
    assert e["fj"].calls == []


def test_from_sigs_from_on_sha256sums_must_name_its_commit(cp, monkeypatch):
    from foundry_platform import sshsig
    e = cp
    monkeypatch.setattr(sshsig, "SIGS_FROM", "0.0.1")
    e["gh"].add(sums_commit=False)
    _copy(e)
    _failed(e, "verify", f"GitHub's SHA256SUMS for {TAG} has no @commit line, and releases from "
                         "v0.0.1 on must name their commit: nothing is copied")
    assert e["fj"].calls == []
    # before SIGS_FROM (today) a SHA256SUMS with no @commit line copies
    monkeypatch.setattr(sshsig, "SIGS_FROM", "")
    _copy(e)
    assert _last(e)["result"] == "ok"


def test_a_client_file_assets_sha256sums_does_not_list_fails(cp):
    e = cp
    files = {"FoundryClientSetup-1.exe": b"E" * 3000, "FoundryClient-1.AppImage": b"A" * 5000,
             "foundry_router-1-py3-none-any.whl": b"W" * 1200}
    asums = "".join(f"{hashlib.sha256(files[n]).hexdigest()}  {n}\n"
                    for n in ("FoundryClient-1.AppImage", "FoundryClientSetup-1.exe"))
    asums += f"@release  {TAG[1:]}\n@file  ASSETS.SHA256SUMS\n"
    e["gh"].add(files=files, assets_sums=asums)
    _copy(e)
    _failed(e, "verify", "has file(s) ASSETS.SHA256SUMS does not list "
                         "(foundry_router-1-py3-none-any.whl): nothing is copied")
    assert e["fj"].calls == []


def test_from_sigs_from_on_a_missing_sig_fails(cp, monkeypatch):
    from foundry_platform import sshsig
    e = cp
    e["gh"].add(sign=False)
    monkeypatch.setattr(sshsig, "SIGS_FROM", "0.0.1")
    _copy(e)
    _failed(e, "verify", f"GitHub release {TAG} has no SHA256SUMS.sig, and releases from "
                         "v0.0.1 on must be signed")
    assert e["fj"].calls == []
    # the ASSETS.SHA256SUMS.sig alone missing fails the same way
    files = e["gh"].add()
    del files["ASSETS.SHA256SUMS.sig"]
    _copy(e)
    _failed(e, "verify", "has no ASSETS.SHA256SUMS.sig")
    # a release before SIGS_FROM copies unsigned, as today
    monkeypatch.setattr(sshsig, "SIGS_FROM", "999.0.0")
    e["gh"].add(sign=False)
    _copy(e)
    assert _last(e)["result"] == "ok" and _last(e)["sig"] == "none"


def test_with_the_release_key_pinned_another_keys_signature_copies_nothing(cp, monkeypatch):
    """v0.181.365 (R2b): the shipped constants; the stand-in release is signed by a test key."""
    from foundry_platform import sshsig
    from tests.release_key import KEY, SINCE
    e = cp
    monkeypatch.setattr(sshsig, "RELEASE_SIGNERS", (KEY,))
    monkeypatch.setattr(sshsig, "SIGS_FROM", SINCE)
    e["gh"].add()
    _copy(e)
    res = _last(e)
    assert (res["result"], res["step"]) == ("failed", "verify") and "not the pinned release key" in json.dumps(res), res
    assert e["fj"].calls == []
