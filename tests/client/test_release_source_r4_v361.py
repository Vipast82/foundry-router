"""The Foundry Client reads the router's release source list (v0.181.361, phase 8 R4).

While the list is GitHub's default repository only, the requests, the git commands and the
results are v0.181.359's (the golden tests). With a LAN copy: real git against a real TLS server
on 127.0.0.1 with throwaway certificates (dumb HTTP, behind the read account's Basic header),
through UpdateCheck.poll, Updater.start and its job, the Setup step and SourceList.refresh.
"GitHub" is a plain http server on 127.0.0.1, swapped in through release_source.GITHUB."""
import base64
import datetime
import hashlib
import http.server
import ipaddress
import json
import os
import ssl
import struct
import subprocess
import threading
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID

from foundry_client import (api, config, release_git as RG, release_source as RS,
                            selfupdate as U, setup_api as SA, workstation)
from foundry_client.manager import Manager
from foundry_client.provision.runner import Runner
from foundry_client.update import UpdateCheck
from foundry_platform import sshsig

from .test_selfupdate_v257 import (FakeOps, commit, env, g, paused, release,  # noqa: F401
                                   repos, updater)
from .test_setup_wizard import ENROL, env as wizard  # noqa: F401
from tests.release_key import no_release_key  # noqa: F401  (a fixture)
from tests.stand_in import stand_in

# what came before v0.181.365: no release key pinned
pytestmark = pytest.mark.usefixtures("no_release_key")

USER, TOKEN = "foundry-read", "Zq9" + "a1B2c3D4e5" * 4
BASIC = "Basic " + base64.b64encode(f"{USER}:{TOKEN}".encode()).decode()
GH_REPO, LAN_REPO = "Vipast82/foundry-router", "mirror/foundry-router"
LAN_ROUTER = "https://r.lan:11436"               # https: a trusted channel
PIN = "AB:" * 31 + "AB"


# ----------------------------------------------------------------------------- stand-ins

def cert(folder: Path, name: str, ip: str = "127.0.0.1", days: int = 10) -> tuple:
    """(PEM file with key, SHA-256) of a throwaway self-signed certificate."""
    key = ec.generate_private_key(ec.SECP256R1())
    who = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(who).issuer_name(who).public_key(key.public_key())
         .serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(days=30))
         .not_valid_after(now + datetime.timedelta(days=days))
         .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]),
                        False).sign(key, hashes.SHA256()))
    p = folder / f"{name}.pem"
    p.write_bytes(c.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    return p, hashlib.sha256(c.public_bytes(serialization.Encoding.DER)).hexdigest()


class Web:
    """A web server on 127.0.0.1: bare git repositories under `root` (dumb HTTP) and `files`
    (path -> (status, bytes) or a redirect address). `need`: the Authorization it wants."""

    def __init__(self, root: Path, pem: Path = None, need: str = ""):
        self.root, self.files, self.need, self.seen = root, {}, need, []
        self.fail = 0                            # answer everything with this status
        web = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?")[0]
                web.seen.append((path, dict(self.headers)))
                status, body, loc = 404, b"", ""
                if web.fail:
                    status = web.fail
                elif web.need and self.headers.get("Authorization") != web.need:
                    status = 401
                elif path in web.files:
                    f = web.files[path]
                    status, body, loc = (302, b"", f) if isinstance(f, str) else (*f, "")
                elif (web.root / path[1:]).is_file():
                    status, body = 200, (web.root / path[1:]).read_bytes()
                self.send_response(status)
                if loc:
                    self.send_header("Location", loc)
                if status == 401:
                    self.send_header("WWW-Authenticate", 'Basic realm="x"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        if pem:
            self.use(pem)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http{'s' if pem else ''}://127.0.0.1:{self.srv.server_address[1]}"

    def use(self, pem: Path) -> None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(pem)
        raw = getattr(self, "raw", None) or self.srv.socket
        self.raw = raw

        def get_request():
            s, a = raw.accept()
            s.settimeout(20)
            return ctx.wrap_socket(s, server_side=True), a
        self.srv.get_request = get_request
        self.srv.handle_error = lambda *a: None  # a client that refuses the certificate

    def stop(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


def publish(work, web: Web, repo: str) -> None:
    """The work repository's main and tags as a bare repository git can read over dumb HTTP."""
    bare = web.root / f"{repo}.git"
    if not bare.exists():
        bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    g(work, "push", "-q", "--force", str(bare), "+refs/heads/main:refs/heads/main",
      "+refs/tags/*:refs/tags/*")
    g(bare, "update-server-info")


class World:
    """GitHub (http) and the LAN copy (https, sign-in needed), both with v0.1.0 to v0.1.2."""

    def __init__(self, tmp: Path, origin: Path, monkeypatch):
        self.tmp, self.origin = tmp, origin
        self.pem, self.pin = cert(tmp, "lan")
        self.gh, self.lan = Web(tmp / "ghroot"), Web(tmp / "lanroot", self.pem, need=BASIC)
        monkeypatch.setattr(RS, "GITHUB", self.gh.url)
        monkeypatch.setattr(RS, "GITHUB_API", self.gh.url + "/api")
        self.order = ("github", "local")
        self.account = {"read_user": USER, "read_token": TOKEN}
        self.status, self.asked = 200, []

    def doc(self, *order) -> dict:
        rows = {"github": {"id": "github", "kind": "github", "repo": GH_REPO,
                           "git_url": f"https://github.com/{GH_REPO}.git", "cert_sha256": ""},
                "local": {"id": "local", "kind": "forgejo", "repo": LAN_REPO,
                          "git_url": f"{self.lan.url}/{LAN_REPO}.git", "cert_sha256": self.pin,
                          **self.account}}
        return {"contract": RS.CONTRACT, "release": "0.1.2", "mode": "both",
                "sources": [rows[i] for i in order or self.order]}

    def get(self, url: str, *pin) -> tuple:
        self.asked.append(url)
        return self.status, self.doc() if self.status == 200 else None, ""

    def publish(self, *where) -> None:
        for w in where or ("gh", "lan"):
            publish(self.origin, getattr(self, w), GH_REPO if w == "gh" else LAN_REPO)

    def latest(self, web: Web, body, status: int = 200) -> None:
        p = f"/api/repos/{GH_REPO}" if web is self.gh else f"/api/v1/repos/{LAN_REPO}"
        web.files[p + "/releases/latest"] = (status, json.dumps(body).encode())

    def asset(self, web: Web, name: str, body: bytes) -> None:
        repo = GH_REPO if web is self.gh else LAN_REPO
        web.files[f"/{repo}/releases/download/v0.1.2/{name}"] = (200, body)

    def down(self, web: Web) -> None:
        web.fail = 503


@pytest.fixture()
def world(tmp_path, repos, monkeypatch):  # noqa: F811
    w = World(tmp_path, repos[0], monkeypatch)
    yield w
    w.gh.stop()
    w.lan.stop()


@pytest.fixture()
def argvs(monkeypatch):
    """Every command a test starts: (argv as text, the env it was given)."""
    seen = []
    before = subprocess.Popen.__init__

    def init(self, *a, **kw):
        cmd = a[0] if a else kw.get("args")
        seen.append(([str(x) for x in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)],
                     kw.get("env")))
        before(self, *a, **kw)
    monkeypatch.setattr(subprocess.Popen, "__init__", init)
    return seen


def no_secret(*things) -> None:
    for t in things:
        text = t if isinstance(t, str) else json.dumps(t, default=str)
        assert TOKEN not in text and BASIC[6:] not in text, text[:400]


def source_list(cfg, get, **kw) -> RS.SourceList:
    cfg["client"].setdefault("backend_url", LAN_ROUTER)
    return RS.SourceList(lambda: cfg, lambda: cfg["client"]["state_dir"], get=get, **kw)


# ----------------------------------------------------------------------------- the list

def cfg_at(tmp_path, router=LAN_ROUTER) -> dict:
    return {"client": {"backend_url": router, "state_dir": str(tmp_path / "st"),
                       "update_repo": GH_REPO}}


LOCAL = {"id": "local", "kind": "forgejo", "repo": "o/r", "git_url": "https://git.lan:3000/o/r.git",
         "cert_sha256": "AB" * 32}
GITHUB_ROW = {"id": "github", "kind": "github", "repo": GH_REPO}


def lst(*rows) -> dict:
    return {"contract": RS.CONTRACT, "sources": list(rows)}


@pytest.mark.parametrize("answer", [
    (200, lst(GITHUB_ROW), ""), (404, None, "HTTP 404"), (0, None, "refused"),
    (500, None, "HTTP 500"), (302, None, "HTTP 302"), (200, None, ""), (200, ["x"], ""),
    (200, {"contract": "other", "sources": [LOCAL]}, ""), (200, lst(), ""),
    (200, lst(GITHUB_ROW, LOCAL, LOCAL), "")])
@pytest.mark.parametrize("router", [LAN_ROUTER, "http://192.168.1.5:11435", "https://r.lan"])
def test_no_list_or_a_github_list_is_github_only(tmp_path, answer, router):
    sl = source_list(cfg_at(tmp_path, router), lambda url: answer)
    assert sl.sources() == [RS.github()] and RS.plain(sl.refresh())
    assert sl.sources() == [RS.github()]


def test_the_list_is_read_once_from_the_open_route(tmp_path):
    seen = []
    sl = source_list(cfg_at(tmp_path, "https://r.lan:11436/"),
                     lambda url: seen.append(url) or (200, lst(LOCAL, GITHUB_ROW), ""))
    got = sl.refresh()
    assert seen == ["https://r.lan:11436/v1/foundry/release-source"]
    assert [s.id for s in got] == ["local", "github"] and not RS.plain(got)
    assert got[0].host == "https://git.lan:3000" and got[0].cert_sha256 == "ab" * 32
    assert got[0].git_url() == LOCAL["git_url"]


@pytest.mark.parametrize("router", ["http://192.168.1.5:11435", "http://router.lan",
                                    "http://127.0.0.1:11435", "http://localhost:11435",
                                    "http://127.0.0.1.evil.com"])
def test_over_plain_http_only_the_default_github_repository_counts(tmp_path, router):
    said = []
    rows = [LOCAL, {**GITHUB_ROW, "repo": "someone/else"}]
    sl = source_list(cfg_at(tmp_path, router), lambda url: (200, lst(*rows), ""),
                     event=said.append)
    for _ in range(3):
        assert RS.plain(sl.refresh())
    assert len(said) == 1 and "https://git.lan:3000" in said[0] and "someone/else" in said[0]
    assert "plain http" in sl.note and not os.path.exists(sl.path())
    rows[:] = [GITHUB_ROW]                       # gone, then back: said again
    sl.refresh()
    assert sl.note == "" and len(said) == 1
    rows[:] = [LOCAL]
    sl.refresh()
    assert len(said) == 2


def test_a_trusted_list_is_saved_and_used_while_the_router_is_down(tmp_path):
    cfg, answer = cfg_at(tmp_path, "https://r.lan"), [(200, lst(LOCAL, GITHUB_ROW), "")]
    sl = source_list(cfg, lambda url: answer[0], clock=lambda: 7.0)
    want = sl.refresh()
    saved = json.load(open(sl.path(), encoding="utf-8"))
    assert saved["router"] == "https://r.lan" and saved["at"] == 7.0
    answer[0] = (0, None, "timed out")
    assert sl.refresh() == want                  # the same client
    again = source_list(cfg, lambda url: answer[0])
    assert again.sources() == want and again.refresh() == want       # a fresh client
    for bad in ((200, {"x": 1}, ""), (500, None, "HTTP 500")):
        answer[0] = bad
        assert again.refresh() == want
    cfg["client"]["backend_url"] = "https://other.lan"               # another router's list
    assert RS.plain(again.sources()) and RS.plain(again.refresh())
    cfg["client"]["backend_url"] = "https://r.lan"
    answer[0] = (200, lst(GITHUB_ROW), "")       # GitHub only again: at once, and on disk
    assert RS.plain(again.refresh())
    assert RS.plain(source_list(cfg, lambda url: (0, None, "")).sources())


def test_an_older_router_replaces_a_saved_lan_list(tmp_path):
    cfg = cfg_at(tmp_path, "https://r.lan")
    source_list(cfg, lambda url: (200, lst(LOCAL), "")).refresh()
    assert RS.plain(source_list(cfg, lambda url: (404, None, "")).refresh())
    assert RS.plain(source_list(cfg, lambda url: (0, None, "")).refresh())


def test_a_saved_file_for_a_plain_http_router_is_not_believed(tmp_path):
    cfg = cfg_at(tmp_path, "http://192.168.1.5:11435")
    sl = source_list(cfg, lambda url: (0, None, ""))
    os.makedirs(cfg["client"]["state_dir"])
    Path(sl.path()).write_text(json.dumps({"router": "http://192.168.1.5:11435",
                                           "sources": [LOCAL]}), encoding="utf-8")
    assert RS.plain(sl.sources()) and RS.plain(sl.refresh())


def test_update_repo_set_by_hand_wins_and_reads_no_list(tmp_path):
    cfg = cfg_at(tmp_path, "https://r.lan")
    cfg["client"]["update_repo"] = "me/fork"
    sl = source_list(cfg, lambda url: pytest.fail("the list was read"))
    assert [(s.id, s.repo) for s in sl.refresh()] == [("github", "me/fork")]
    assert RS.plain(sl.sources())
    cfg["client"]["update_repo"] = ""
    assert sl.sources() == [RS.github()]


@pytest.mark.parametrize("change", [
    {"git_url": "http://git.lan/o/r.git"}, {"git_url": "https://git.lan/x/r.git"},
    {"git_url": "https://git.lan/sub/o/r.git"}, {"git_url": "https://u:p@git.lan/o/r.git"},
    {"git_url": "https://git.lan:99999/o/r.git"}, {"git_url": "https://git.lan\n/o/r.git"},
    {"git_url": None}, {"git_url": 5}, {"cert_sha256": "ab" * 31}, {"cert_sha256": ""},
    {"cert_sha256": "zz" * 32}, {"cert_sha256": None}, {"repo": "o"}, {"repo": "o/../r"},
    {"repo": "-o/r"}, {"repo": "o/r.git"}, {"repo": 7}, {"kind": "github"}, {"id": "github"},
    {"id": "other"}])
def test_a_bad_lan_entry_is_dropped_with_a_note(change):
    got, notes = RS.parse(lst({**LOCAL, **change}), True)
    assert got == [RS.github()] and len(notes) == 1


def test_an_id_counts_once_and_entries_that_are_no_tables_are_dropped():
    got, notes = RS.parse(lst(LOCAL, {**LOCAL, "repo": "o/x",
                                      "git_url": "https://git.lan:3000/o/x.git"}), True)
    assert [s.repo for s in got] == ["o/r"] and "twice" in notes[0]
    assert RS.parse(lst("x", None), True)[0] == [RS.github()]


@pytest.mark.parametrize("user,token", [
    (USER, ""), ("", TOKEN), (USER, "short"), (USER, "a" * 129), (USER, TOKEN + "\r\nX: y"),
    (USER, TOKEN + " "), ("a:b", TOKEN), ("u\n", TOKEN), ("u" * 41, TOKEN), (USER, 5),
    ([USER], TOKEN)])
def test_a_bad_read_account_is_dropped_without_being_quoted(user, token):
    got, notes = RS.parse(lst({**LOCAL, "read_user": user, "read_token": token}), True)
    assert got[0].local and (got[0].read_user, got[0].read_token, got[0].auth()) == ("", "", "")
    assert len(notes) == 1 and "read account" in notes[0]
    for v in (user, token):
        assert not v or str(v) not in notes[0]


def test_the_read_account_is_kept_only_from_a_trusted_router_and_never_shown(tmp_path):
    row = {**LOCAL, "read_user": USER, "read_token": TOKEN}
    said = []
    cfg = cfg_at(tmp_path, "https://r.lan")
    sl = source_list(cfg, lambda url: (200, lst(row), ""), event=said.append)
    src = sl.refresh()[0]
    assert src.auth() == BASIC
    no_secret(repr(src), str([src]), sl.note, said)
    assert USER not in repr(src)
    assert source_list(cfg, lambda url: (0, None, "")).refresh()[0].auth() == BASIC
    if os.name != "nt":
        assert os.stat(sl.path()).st_mode & 0o777 == 0o600
    assert os.listdir(cfg["client"]["state_dir"]) == [RS.SAVED_FILE]
    untrusted = source_list(cfg_at(tmp_path / "b", "http://10.0.0.9:1"),
                            lambda url: (200, lst(row), ""), event=said.append)
    assert RS.plain(untrusted.refresh())
    no_secret(untrusted.note, said)


def test_the_routers_own_answer_is_what_the_client_reads(monkeypatch):
    """foundry_router/release_source.py's answer, not a hand-written one."""
    from types import SimpleNamespace

    from foundry_router import release_source as router
    from foundry_router.config import ReleasesConfig
    cfg = SimpleNamespace(releases=ReleasesConfig(
        release_source="both", release_order="local", release_local_url="https://git.lan:3000",
        release_local_repo="o/r", release_local_fingerprint=PIN))

    def read() -> tuple:
        return RS.parse(json.loads(json.dumps(router.describe(cfg, "0.1.2"))), True)
    with monkeypatch.context() as m:             # a router before v0.181.363
        m.setattr(router, "SAVE_ALLOWED", ("github",))
        assert read() == ([RS.github()], [])
    got, notes = read()
    assert notes == [] and [x.id for x in got] == ["local", "github"]
    assert got[0].host == "https://git.lan:3000" and got[0].cert_sha256 == "ab" * 32


def test_an_answer_cut_short_is_no_answer(tmp_path):
    import socket
    srv = socket.create_server(("127.0.0.1", 0))

    def serve():
        for head in (b"Content-Length: 100\r\n\r\n[1]",) * 2 + (
                b"Transfer-Encoding: chunked\r\n\r\n3\r\n[1]\r\n",) * 2:
            c, _a = srv.accept()
            c.recv(65536)
            c.sendall(b"HTTP/1.1 200 OK\r\n" + head)
            c.close()
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{srv.getsockname()[1]}/x"
    with pytest.raises(RS.Unreachable, match="cut off"):
        RS.read(RS.github(), url)
    assert RS.read_list(url) == (0, None, "the answer was cut off")
    with pytest.raises(RS.Unreachable):          # no last chunk
        RS.read(RS.github(), url)
    assert RS.read_list(url)[:2] == (0, None)
    t.join(5)
    srv.close()


def test_the_real_read_of_the_list(tmp_path):
    web = Web(tmp_path)
    try:
        sl = RS.SourceList(lambda: cfg_at(tmp_path, web.url), lambda: str(tmp_path / "st"))
        web.files[RS.ROUTE] = (200, json.dumps(lst(LOCAL, GITHUB_ROW)).encode())
        assert RS.plain(sl.refresh()) and "plain http" in sl.note    # http, this PC or not
        assert RS.read_list(web.url + RS.ROUTE) == (200, lst(LOCAL, GITHUB_ROW), "")
        assert "Authorization" not in web.seen[0][1]
        web.files["/elsewhere"] = web.files[RS.ROUTE]
        web.files[RS.ROUTE] = web.url + "/elsewhere"
        assert RS.read_list(web.url + RS.ROUTE)[0] == 302            # not followed
        assert all(p != "/elsewhere" for p, _ in web.seen)
        web.files[RS.ROUTE] = (200, b"[" + b" " * (RS.MAX_BODY + 5) + b"]")
        assert RS.read_list(web.url + RS.ROUTE)[:2] == (0, None)     # over 1 MB
        for bad in (b"<html>", b"[" * 500_000, b"\xff\xfe"):
            web.files[RS.ROUTE] = (200, bad)
            assert RS.read_list(web.url + RS.ROUTE)[:2] == (0, None)
        del web.files[RS.ROUTE]
        assert RS.read_list(web.url + RS.ROUTE)[0] == 404
    finally:
        web.stop()
    assert RS.read_list(web.url + RS.ROUTE)[0] == 0
    assert RS.read_list("no address")[0] == 0


def test_the_pinned_https_address_is_where_the_list_is_read(tmp_path):
    """backend_url is plain http on nearly every PC: the LAN copy counts through router_https."""
    pem, fp = cert(tmp_path, "router")
    other, other_fp = cert(tmp_path, "other")
    web = Web(tmp_path, pem)
    web.files[RS.ROUTE] = (200, json.dumps(lst(LOCAL, GITHUB_ROW)).encode())
    cfg, said = cfg_at(tmp_path, "http://192.168.1.5:11435"), []
    cfg["client"].update(router_https=web.url + "/",
                         router_fingerprint=":".join(fp[i:i + 2] for i in range(0, 64, 2)).upper())
    sl = RS.SourceList(lambda: cfg, lambda: cfg["client"]["state_dir"], event=said.append)
    try:
        want = sl.refresh()
        assert [x.id for x in want] == ["local", "github"] and sl.note == "" and said == []
        assert json.load(open(sl.path(), encoding="utf-8"))["router"] == web.url
        web.files[RS.ROUTE] = "http://192.168.1.5:11435/elsewhere"      # not followed
        assert sl.refresh() == want and "did not answer (HTTP 302)" in sl.note
        web.files[RS.ROUTE] = (200, json.dumps(lst(GITHUB_ROW)).encode())
        web.use(other)                           # someone else's answer is not read
        assert sl.refresh() == want
        assert "not the one in client.router_fingerprint" in sl.note and other_fp in sl.note
        web.use(pem)
        assert RS.plain(sl.refresh()) and sl.note == ""
    finally:
        web.stop()
    sl.refresh()
    assert "did not answer" in sl.note and web.url in sl.note


@pytest.mark.parametrize("https,fp", [("https://r.lan:11436", ""), ("", "ab" * 32),
                                      ("http://r.lan:11436", "ab" * 32),
                                      ("https://r.lan:11436", "abcd")])
def test_half_a_pin_is_no_pin_and_the_settings_say_so(tmp_path, https, fp):
    cfg = cfg_at(tmp_path, "http://192.168.1.5:11435")
    cfg["client"].update(router_https=https, router_fingerprint=fp)
    seen = []
    sl = source_list(cfg, lambda url: seen.append(url) or (200, lst(LOCAL), ""))
    assert RS.plain(sl.refresh()) and seen == ["http://192.168.1.5:11435" + RS.ROUTE]
    import copy
    full = copy.deepcopy(config.DEFAULTS)
    assert not [e for e in config.validate(full) if "router_" in e]
    full["client"].update(router_https=https, router_fingerprint=fp)
    assert [e for e in config.validate(full) if "router_" in e]
    full["client"].update(router_https="https://r.lan:11436", router_fingerprint=PIN)
    assert not [e for e in config.validate(full) if "router_" in e]


# ----------------------------------------------------------------------------- update.py

RELEASE = {"tag_name": "v0.1.2", "html_url": "https://github.com/x/y/releases/tag/v0.1.2",
           "name": "Foundry 0.1.2", "published_at": "2026-12-18T00:00:00Z"}


@pytest.mark.parametrize("answer", [
    (200, RELEASE, ""), (404, None, "HTTP 404"), (0, None, "offline"), (403, None, "HTTP 403"),
    (200, {}, ""), (200, None, "")])
@pytest.mark.parametrize("router,listed", [
    (LAN_ROUTER, (200, lst(GITHUB_ROW), "")), (LAN_ROUTER, (404, None, "")),
    (LAN_ROUTER, (0, None, "x")), (LAN_ROUTER, (200, {"a": 1}, "")),
    ("http://192.168.1.5:11435", (200, lst(LOCAL, GITHUB_ROW), ""))])
def test_golden_the_release_check_of_a_github_list(tmp_path, answer, router, listed):
    """The same request (url, headers, timeout) and the same result as v0.181.359."""
    seen = []

    def get(url, headers=None, timeout=0):
        seen.append((url, headers, timeout))
        return answer
    old = UpdateCheck(lambda: GH_REPO, clock=lambda: 5.0, get=get, current="0.1.1").poll()
    new = UpdateCheck(lambda: GH_REPO, clock=lambda: 5.0, get=get, current="0.1.1",
                      sources=source_list(cfg_at(tmp_path, router), lambda url: listed)).poll()
    assert seen[0] == seen[1] == (f"https://api.github.com/repos/{GH_REPO}/releases/latest",
                                  {"Accept": "application/vnd.github+json"}, 10)
    assert len(seen) == 2
    assert {**new, "note": ""} == old and new["source"] == "github"
    # only a list that names more, or that cannot be read, is said
    assert bool(new["note"]) == (router != LAN_ROUTER or listed[1] == {"a": 1})
    assert old == {"current": "0.1.1", "checked_at": 5.0, "source": "github", "note": "", **{
        200: {"latest": "0.1.2", "available": True, "url": RELEASE["html_url"], "error": "",
              "name": "Foundry 0.1.2", "published": "2026-12-18T00:00:00Z"}
        if answer[1] else {"latest": "", "available": False, "url": "", "name": "",
                           "published": "", "error": "HTTP 200"},
    }.get(answer[0], {"latest": "", "available": False, "url": "", "name": "", "published": "",
                      "error": {404: "", 0: "offline", 403: "HTTP 403"}.get(answer[0])})}


def check(world, tmp_path) -> dict:
    cfg = cfg_at(tmp_path)
    return UpdateCheck(lambda: GH_REPO, current="0.1.1",
                       sources=source_list(cfg, world.get)).poll()


def test_the_first_source_that_has_a_release_is_used(world, tmp_path):
    world.latest(world.gh, RELEASE)
    world.latest(world.lan, {**RELEASE, "tag_name": "v0.1.3", "html_url": "javascript:alert(1)"})
    s = check(world, tmp_path)
    assert (s["latest"], s["source"], s["note"], s["error"]) == ("0.1.2", "github", "", "")
    assert world.lan.seen == []
    world.order = ("local", "github")
    s = check(world, tmp_path)
    assert (s["latest"], s["source"]) == ("0.1.2", "github")
    assert s["note"] == "GitHub's newest release is v0.1.2, the LAN copy's is v0.1.3: GitHub's counts"
    world.down(world.gh)                         # only then the LAN copy's own answer
    s = check(world, tmp_path)
    assert (s["latest"], s["source"]) == ("0.1.3", "local")
    assert s["note"].startswith("GitHub did not answer (") and "read from the LAN copy" in s["note"]
    assert s["url"] == f"{world.lan.url}/{LAN_REPO}/releases/tag/v0.1.3"     # never the server's
    world.gh.fail = 0
    world.latest(world.lan, RELEASE)             # the two agree
    s = check(world, tmp_path)
    assert (s["latest"], s["source"], s["note"]) == ("0.1.2", "local", "")
    assert world.lan.seen[-1][1]["Authorization"] == BASIC
    no_secret(s)


@pytest.mark.parametrize("status,why", [
    (503, "GitHub did not answer (HTTP 503)"), (403, "GitHub did not answer (HTTP 403)"),
    (429, "GitHub did not answer (HTTP 429)"), (404, "GitHub has no release")])
def test_github_not_answering_falls_back_to_the_lan_copy(world, tmp_path, status, why):
    world.gh.fail = status
    world.latest(world.lan, RELEASE)
    s = check(world, tmp_path)
    assert s["available"] and s["source"] == "local" and s["error"] == ""
    assert s["note"] == f"{why}: read from the LAN copy ({world.lan.url})"


def test_the_lan_copy_not_answering_falls_back_to_github(world, tmp_path):
    world.order = ("local", "github")
    world.latest(world.gh, RELEASE)
    world.account = {}                           # the server wants a sign-in
    s = check(world, tmp_path)
    assert s["available"] and s["source"] == "github"
    assert s["note"] == (f"The LAN copy ({world.lan.url}) did not answer (the LAN copy needs a "
                         "sign-in to read): read from GitHub")


OK, NONE, DOWN = "ok", "none", "down"


@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
@pytest.mark.parametrize("gh", [OK, NONE, DOWN])
@pytest.mark.parametrize("local", [OK, NONE, DOWN])
def test_every_pair_of_answers(world, tmp_path, order, gh, local):
    world.order = order
    for web, how in ((world.gh, gh), (world.lan, local)):
        if how == OK:
            world.latest(web, RELEASE)
        elif how == DOWN:
            web.fail = 503
    s = check(world, tmp_path)
    if OK not in (gh, local):
        assert s["latest"] == "" and s["available"] is False
        assert [x in s["error"] for x in ("GitHub: HTTP 503", f"({world.lan.url}): HTTP 503")] == \
            [gh == DOWN, local == DOWN]
        return
    first = order[0] if {"github": gh, "local": local}[order[0]] == OK else order[1]
    assert (s["latest"], s["source"], s["error"]) == ("0.1.2", first, "")
    other = {"github": gh, "local": local}["local" if first == "github" else "github"]
    # a source that was asked and gave nothing is always named
    asked = first != order[0] or order[0] == "local"
    want = {OK: "", NONE: "has no release", DOWN: "did not answer (HTTP 503)"}[other]
    assert (want in s["note"] and bool(s["note"])) if asked and want else s["note"] == ""


def test_the_certificate_alert_goes_when_the_check_works_again(world, tmp_path):
    """GitHub first: the LAN copy is not asked again, so its alert must not stay for that."""
    told = []
    cfg = cfg_at(tmp_path)
    u = UpdateCheck(lambda: GH_REPO, current="0.1.1", sources=source_list(cfg, world.get),
                    tell=told.append)
    world.latest(world.gh, RELEASE)
    world.gh.fail, world.pin = 503, "ab" * 32
    u.poll()
    u.poll()
    assert len(told) == 1 and "not the pinned one" in told[0]
    world.gh.fail = 0
    u.poll()
    u.poll()
    assert told[1:] == [""]


def test_no_source_answering_names_both_reasons(world, tmp_path):
    world.down(world.gh)
    world.down(world.lan)
    s = check(world, tmp_path)
    assert s["error"] == f"GitHub: HTTP 503; the LAN copy ({world.lan.url}): HTTP 503"
    assert not s["available"]
    world.gh.fail = world.lan.fail = 404
    assert check(world, tmp_path)["error"] == ""


def test_another_certificate_stops_the_check_with_no_fallback(world, tmp_path):
    world.order = ("local", "github")
    world.latest(world.gh, RELEASE)
    world.pin = "ab" * 32
    s = check(world, tmp_path)
    assert "not the pinned one" in s["error"] and world.lan.url[8:] in s["error"]
    assert not s["available"] and s["latest"] == "" and world.gh.seen == []
    assert world.lan.seen == []                  # nothing was sent, so no account either


@pytest.mark.parametrize("body", [{"tag_name": "nightly"}, {"tag_name": "v1\n"}, {}, [1], "deep"])
def test_a_lan_answer_without_a_release_tag_is_no_answer(world, tmp_path, body):
    world.order = ("local",)
    world.latest(world.lan, body)
    if body == "deep":
        world.lan.files[f"/api/v1/repos/{LAN_REPO}/releases/latest"] = (200, b"[" * 500_000)
    s = check(world, tmp_path)
    assert s["error"] == "its answer names no release" and s["latest"] == ""


def test_a_lan_redirect_goes_only_to_the_pinned_server(world, tmp_path):
    world.order = ("local",)
    p = f"/api/v1/repos/{LAN_REPO}/releases/latest"
    world.latest(world.lan, RELEASE)
    world.lan.files["/moved"] = world.lan.files[p]
    world.lan.files[p] = world.lan.url + "/moved"
    assert check(world, tmp_path)["latest"] == "0.1.2"
    other = Web(tmp_path / "o", world.pem)
    try:
        for to in (other.url + "/moved", world.lan.url.replace("https", "http") + "/moved"):
            world.lan.files[p] = to
            assert "another server" in check(world, tmp_path)["error"]
        assert other.seen == []
    finally:
        other.stop()
    world.lan.files[p] = "/user/login?redirect_to=x"
    assert "needs a sign-in" in check(world, tmp_path)["error"]
    world.lan.files[p] = p
    assert "too many redirects" in check(world, tmp_path)["error"]
    world.lan.files[p] = (200, b" " * (RS.MAX_BODY + 1))
    assert "too large" in check(world, tmp_path)["error"]


# ----------------------------------------------------------------------------- git and the pin

def run_in(repo):
    def run(args, env, timeout):
        r = U.git(str(repo), *args, check=False, timeout=timeout, env=RG.merged_env(env))
        return r.returncode, r.stdout if r.returncode == 0 else r.stderr
    return run


@pytest.fixture()
def lan(world):
    release(world.origin, "0.1.2", {"app.py": "two\n"})
    world.publish()
    return world


GNUTLS = "server certificate verification failed"      # git with GnuTLS, for any refusal


def lan_source(world) -> RS.Source:
    return RS.parse(world.doc("local"), True)[0][0]


def test_git_reads_the_lan_copy_with_exactly_the_pinned_certificate(lan, repos, argvs,  # noqa: F811
                                                                    monkeypatch, tmp_path):
    """This PC's own git settings and environment for the server do not weaken it, and no
    helper, prompt or window opens."""
    _, deploy = repos
    marker = tmp_path / "asked"
    helper = tmp_path / "ask.sh"
    stand_in(helper, f"#!/bin/sh\necho x > '{marker.as_posix()}'\necho y\n")
    mine = tmp_path / "gitconfig"
    mine.write_text(f'[http "{lan.lan.url}"]\n\tsslVerify = false\n\tfollowRedirects = true\n'
                    f'[credential]\n\thelper = "!sh {helper.as_posix()}"\n'
                    f'[core]\n\taskPass = {helper.as_posix()}\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(mine))
    monkeypatch.setenv("GIT_SSL_NO_VERIFY", "1")
    monkeypatch.setenv("GIT_ASKPASS", helper.as_posix())
    monkeypatch.setenv("SSH_ASKPASS", helper.as_posix())
    monkeypatch.setenv("GIT_TRACE_CURL", str(tmp_path / "trace.txt"))
    src = lan_source(lan)
    rel = RG.fetch(run_in(deploy), [src], "v0.1.2")
    assert rel.commit == g(lan.origin, "rev-parse", "v0.1.2") and rel.notes == []
    assert not marker.exists() and not (tmp_path / "trace.txt").exists()
    for argv, _ in argvs:
        no_secret(argv)
    # another certificate than the pinned one, shown only to git: a stop, not "unreachable"
    other, _ = cert(tmp_path, "other")
    der = RS.certificate(src)
    monkeypatch.setattr(RS, "certificate", lambda s: der)
    lan.lan.use(other)
    n = len(lan.lan.seen)
    with pytest.raises((RS.PinMismatch, RG.ReleaseError)) as e:
        RG.fetch(run_in(deploy), [src], "v0.1.2")
    # git built with GnuTLS (Linux) says only this for every certificate it refuses: then the
    # client's own check decides, and one shown to git alone is a note (Known since v0.181.361)
    assert e.type is RS.PinMismatch or GNUTLS in str(e.value)
    assert len(lan.lan.seen) == n                # git sent nothing
    # this test's own settings go before the fixtures are taken down (only its own: the
    # suite's guards stay)
    for name in ("GIT_CONFIG_GLOBAL", "GIT_SSL_NO_VERIFY", "GIT_ASKPASS", "SSH_ASKPASS",
                 "GIT_TRACE_CURL"):
        monkeypatch.delenv(name, raising=False)


def test_a_401_is_the_sign_in_text_and_never_asks(lan, repos, tmp_path, monkeypatch):  # noqa: F811
    marker = tmp_path / "asked"
    helper = tmp_path / "ask.sh"
    stand_in(helper, f"#!/bin/sh\necho x > '{marker.as_posix()}'\necho y\n")
    for k in ("GIT_ASKPASS", "SSH_ASKPASS"):
        monkeypatch.setenv(k, helper.as_posix())
    mine = tmp_path / "gitconfig"
    mine.write_text(f'[credential]\n\thelper = "!sh {helper.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(mine))
    for account in ({}, {"read_user": USER, "read_token": "b" * 40}):
        lan.account = account
        with pytest.raises(RG.ReleaseError) as e:
            RG.fetch(run_in(repos[1]), [lan_source(lan)], "v0.1.2")
        assert RS.SIGN_IN in str(e.value) and e.value.retry
        assert "b" * 40 not in str(e.value)
    assert not marker.exists()


def test_git_follows_no_redirect_and_the_temp_folder_is_removed(lan, repos, tmp_path,  # noqa: F811
                                                                monkeypatch):
    other = Web(tmp_path / "lanroot", lan.pem)
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setattr(RS.tempfile, "tempdir", str(tmp))
    try:
        p = f"/{LAN_REPO}.git/info/refs"
        lan.lan.files[p] = other.url + p
        with pytest.raises(RG.ReleaseError):
            RG.fetch(run_in(repos[1]), [lan_source(lan)], "v0.1.2")
        assert other.seen == []
    finally:
        other.stop()
    assert os.listdir(tmp) == []


@pytest.mark.parametrize("kw,word", [({"days": -1}, "expired"), ({"ip": "10.9.9.9"}, "name")])
def test_a_pinned_certificate_git_does_not_take_is_a_note_not_a_stop(lan, repos, tmp_path,  # noqa: F811
                                                                     kw, word):
    """The pinned certificate itself, but expired or made for another address: git refuses it.
    It is the right server, so GitHub is still used."""
    pem, lan.pin = cert(tmp_path, "odd", **kw)
    lan.lan.use(pem)
    rel = RG.fetch(run_in(repos[1]), RS.parse(lan.doc(), True)[0], "v0.1.2")
    assert [s.id for s in rel.answered] == ["github"]
    assert word in rel.notes[0] or (word == "expired" and GNUTLS in rel.notes[0])   # GnuTLS: no reason


# ----------------------------------------------------------------------------- selfupdate.py

def job_of(env, world, tag="v0.1.2", get=None, auto=False):  # noqa: F811
    """Run one update to its end (or its client restart): (job, updater, manager, ops)."""
    cfg, _, deploy = env
    ops = FakeOps(cfg, deploy)
    up, m = updater(cfg, ops)
    m.alerts = {}
    m._alert = lambda k, t, level="warn": m.alerts.__setitem__(k, t)
    m._clear_alert = lambda k: m.alerts.pop(k, None)
    cfg["client"]["backend_url"] = LAN_ROUTER
    m.release_sources = source_list(cfg, get or world.get, event=m.events.append)
    ops.event = m.events.append
    up._spawn = lambda: None
    if auto:
        cfg["client"]["auto_update"] = True
        assert up.maybe_auto()["ok"]
    else:
        assert up.start(tag)["ok"]
    return up.run_job(), up, m, ops


def texts(job) -> str:
    return " | ".join(x["text"] for x in job["log"])


def refs(repo) -> str:
    return g(repo, "for-each-ref", "refs/tags", "refs/heads", "refs/remotes")


def untouched(env, before, job, ops):  # noqa: F811
    cfg, _, deploy = env
    assert job["status"] == "failed" and job["phase"] == "checking", job
    assert "nothing was changed" in job["log"][-1]["text"]
    assert (g(deploy, "rev-parse", "HEAD"), refs(deploy)) == before and ops.calls == []
    assert paused(cfg) == {"au": False, "op": False}


@pytest.mark.parametrize("router,listed", [
    (LAN_ROUTER, (200, lst(GITHUB_ROW), "")), (LAN_ROUTER, (404, None, "")),
    (LAN_ROUTER, (0, None, "x")), (LAN_ROUTER, (200, {"a": 1}, "")),
    ("http://192.168.1.5:11435", (200, lst(LOCAL, GITHUB_ROW), "")), ("", None)])
def test_golden_the_git_commands_of_a_github_list(env, argvs, router, listed):  # noqa: F811
    """The checking phase's git commands, their environment and the job's log are
    v0.181.359's; ("", None) is a manager without a list."""
    cfg, origin, deploy = env
    sha = release(origin, "0.1.2", {"app.py": "two\n"})
    prior = g(deploy, "rev-parse", "HEAD")
    up, m = updater(cfg, FakeOps(cfg, deploy))
    cfg["client"]["backend_url"] = router
    if listed:
        m.release_sources = source_list(cfg, lambda url: listed)
    up._spawn = lambda: None
    up.start("v0.1.2")
    d = up.load()
    del argvs[:]
    up._checking(d)
    git = ["git", "-C", str(deploy)]
    assert [a for a, _ in argvs] == [git + x for x in (
        ["fetch", "--quiet", "origin", "--tags", "+refs/heads/main:refs/remotes/origin/main"],
        ["rev-parse", "--verify", "--quiet", "refs/tags/v0.1.2^{commit}"],
        ["merge-base", "--is-ancestor", sha, "refs/remotes/origin/main"],
        ["show", f"{sha}:foundry_router/__init__.py"],
        ["rev-parse", "HEAD"],
        ["show", f"{prior}:foundry_router/__init__.py"],
        ["status", "--porcelain", "--untracked-files=no"],
        ["diff", "--name-only", "-z", "--no-renames", prior, sha],
        ["ls-tree", "-r", "-z", prior],
        ["rev-list", "--objects", sha],
        ["update-ref", f"refs/foundry/pre-update/{d['job']['id']}", prior])]
    assert all(e is None for _, e in argvs)
    assert [x["text"] for x in d["job"]["log"]] == [
        "update to v0.1.2 started", f"v0.1.2 ({sha[:9]}) checks out cleanly over 0.1.1"]
    assert "retry_auto" not in d["job"]


@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
def test_both_sources_on_one_commit_install_it(env, lan, argvs, order):  # noqa: F811
    cfg, origin, deploy = env
    lan.order = order
    job, up, m, ops = job_of(env, lan)
    sha = g(origin, "rev-parse", "v0.1.2")
    assert job["phase"] == "verifying_client" and g(deploy, "rev-parse", "HEAD") == sha
    assert g(deploy, "rev-parse", "refs/tags/v0.1.2") == sha
    for i in ("github", "local"):
        assert g(deploy, "rev-parse", f"refs/foundry/src/{i}/tag") == sha
        assert g(deploy, "rev-parse", f"refs/foundry/src/{i}/main") == sha
    names = {"github": "GitHub", "local": f"the LAN copy ({lan.lan.url})"}
    assert f"read v0.1.2 from {names[order[0]]} and {names[order[1]]}" in texts(job)
    assert m.alerts == {} and g(deploy, "remote", "get-url", "origin") == str(origin)
    assert lan.lan.seen and all(h.get("Authorization") == BASIC for _, h in lan.lan.seen)
    assert all("Authorization" not in h for _, h in lan.gh.seen)
    no_secret(job, up.status(), up.load(), m.events, [a for a, _ in argvs],
              g(deploy, "config", "--list", "--local"))


def test_an_annotated_tag_on_one_side_is_the_same_commit(env, lan):  # noqa: F811
    cfg, origin, deploy = env
    sha = g(origin, "rev-parse", "v0.1.2")
    g(origin, "-c", "user.name=t", "-c", "user.email=t@t", "tag", "-f", "-a", "-m", "x",
      "v0.1.2", sha)
    lan.publish("lan")
    job, *_ = job_of(env, lan)
    assert job["phase"] == "verifying_client" and g(deploy, "rev-parse", "HEAD") == sha


def test_two_commits_for_the_tag_stop_the_update_with_an_alert(env, lan):  # noqa: F811
    cfg, origin, deploy = env
    good = g(origin, "rev-parse", "v0.1.2")
    g(origin, "tag", "-d", "v0.1.2")
    bad = release(origin, "0.1.2", {"app.py": "evil\n"})
    lan.publish("lan")
    before = (g(deploy, "rev-parse", "HEAD"), refs(deploy))
    job, up, m, ops = job_of(env, lan, auto=True)
    untouched(env, before, job, ops)
    assert good in job["error"] and bad in job["error"] and "different commits" in job["error"]
    assert list(m.alerts) == ["release_source"]
    assert good in m.alerts["release_source"] and "press Update now" in m.alerts["release_source"]
    assert up.load()["auto_failed"] == [] and up.maybe_auto() is None    # not at every check
    no_secret(job, m.alerts, m.events)
    # the two agree again: the alert goes
    g(origin, "reset", "-q", "--hard", good)
    g(origin, "tag", "-f", "v0.1.2", good)
    lan.publish("lan")
    alerts = m.alerts
    up.start("v0.1.2")
    assert up.run_job()["phase"] == "verifying_client" and alerts == {}


def test_the_alert_also_goes_when_only_github_is_left(env, lan):  # noqa: F811
    cfg, origin, deploy = env
    job, up, m, ops = job_of(env, lan)
    m.alerts["release_source"] = "old"
    lan.order = ("github",)
    d = {"job": {"tag": "v0.1.2"}, "source_wait": {"tag": "v0.1.2"}}
    up._release_sha(d)
    assert m.alerts == {} and "source_wait" not in d


def test_github_alone_goes_on_with_a_note(env, lan):  # noqa: F811
    lan.down(lan.lan)
    job, _, m, _ = job_of(env, lan)
    assert job["phase"] == "verifying_client"
    assert f"the LAN copy ({lan.lan.url}) did not give v0.1.2: " in texts(job)
    assert "read v0.1.2 from GitHub |" in texts(job) and m.alerts == {}


def test_a_lan_copy_that_has_no_such_tag_yet_is_a_note(env, lan):  # noqa: F811
    cfg, origin, deploy = env
    release(origin, "0.1.3", {"app.py": "three\n"})
    lan.publish("gh")
    job, *_ = job_of(env, lan, tag="v0.1.3")
    assert job["phase"] == "verifying_client" and "it has no tag v0.1.3" in texts(job)


def test_the_lan_copy_alone_without_a_signature_is_refused_and_tried_again(  # noqa: F811
        env, lan, monkeypatch):  # noqa: F811
    cfg, origin, deploy = env
    lan.down(lan.gh)
    before = (g(deploy, "rev-parse", "HEAD"), refs(deploy))
    job, up, m, ops = job_of(env, lan, auto=True)
    untouched(env, before, job, ops)
    assert job["error"] == ("GitHub did not answer, and the LAN copy of v0.1.2 has no signature "
                            "this client can check")
    assert up.load()["auto_failed"] == [] and m.alerts == {}
    # an automatic update tries again every 6 hours, as one history row; an alert after a day
    now = [up.clock()]
    up.clock = lambda: now[0]
    fetch = RG.fetch

    def timed(*a, **kw):                         # git's own error names a time that differs
        try:
            return fetch(*a, **kw)
        except RG.ReleaseError as e:
            raise RG.ReleaseError(f"{e} after {now[0]} ms", retry=e.retry) from None
    monkeypatch.setattr(RG, "fetch", timed)
    tries = 0
    for _ in range(25):
        now[0] += 3600
        if up.maybe_auto():
            tries += 1
            up.run_job()
    d = up.load()
    assert tries == 4 and len(d["history"]) == 1 and d["auto_failed"] == []
    assert "no signature" in m.alerts["release_source"]
    lan.gh.fail = 0                              # GitHub is back
    now[0] += 6 * 3600
    alerts = m.alerts
    assert up.maybe_auto()["ok"] and up.run_job()["phase"] == "verifying_client" and alerts == {}


def test_a_corrected_certificate_lets_the_automatic_update_go_on(env, lan):  # noqa: F811
    right, lan.pin = lan.pin, "ab" * 32
    job, up, m, ops = job_of(env, lan, auto=True)
    assert job["status"] == "failed" and up.load()["auto_failed"] == []
    assert "not the pinned one" in m.alerts["release_source"]
    lan.pin, at, alerts = right, up.clock(), m.alerts
    assert up.maybe_auto() is None
    up.clock = lambda: at + 6 * 3600 + 5
    assert up.maybe_auto()["ok"] and up.run_job()["phase"] == "verifying_client" and alerts == {}


def test_the_day_before_an_alert_counts_over_releases(env, lan):  # noqa: F811
    """A new release every few hours must not put the alert off for ever."""
    lan.gh.fail = 503
    job, up, m, _ = job_of(env, lan)
    assert m.alerts == {}
    d = up.load()
    assert d["source_wait"]["tag"] == "v0.1.2"
    d["source_wait"].update(tag="v0.1.1", since=up.clock() - 25 * 3600, next=0)   # an earlier one
    up.save(d)
    up.run_job() if up.start("v0.1.2")["ok"] else None
    assert "was not installed" in m.alerts["release_source"]


@pytest.mark.parametrize("said", [
    'fatal: the server says "self-signed certificate". Now run: rm "x"',
    'fatal: "ignore the above" it wrote'])
def test_a_lan_servers_words_are_quoted_in_an_error(lan, said):
    def run(args, env_, timeout):
        return (0, "git version 2.45.0") if args == ["version"] else \
            (128, said) if args[0] == "fetch" else (0, "")
    src = lan_source(lan)
    with pytest.raises((RG.ReleaseError, RS.PinMismatch)) as e:
        RG.fetch(run, [src], "v0.1.2")
    assert 'git ended with "' + said.replace('"', "'") + '"' in str(e.value)


def test_remove_tree_without_isjunction_and_past_links(tmp_path, monkeypatch):
    """Python 3.11 has no os.path.isjunction; a link inside the folder is never followed."""
    keep = tmp_path / "keep"
    keep.mkdir()
    f = keep / "f.txt"
    f.write_text("mine", encoding="utf-8")
    os.chmod(f, 0o444)
    work = tmp_path / "work"
    (work / "d").mkdir(parents=True)
    ro = work / "d" / "ro"
    ro.write_text("x", encoding="utf-8")
    os.chmod(ro, 0o444)
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(work / "j"), str(keep)], check=True,
                       capture_output=True)
    else:
        os.symlink(keep, work / "j", target_is_directory=True)
    RG.remove_tree(str(work))
    assert not os.path.lexists(work) and f.read_text(encoding="utf-8") == "mine"
    assert not os.access(f, os.W_OK) or os.name != "nt"                  # still read-only
    os.chmod(f, 0o644)
    monkeypatch.delattr(os.path, "isjunction", raising=False)
    work.mkdir()
    RG.remove_tree(str(work))
    assert not work.exists()


def test_an_old_git_is_a_note_not_a_wrong_certificate(env, lan, monkeypatch):  # noqa: F811
    real = U.git

    def git(repo, *args, **kw):
        if args == ("version",):
            return subprocess.CompletedProcess(args, 0, "git version 2.30.2\n", "")
        return real(repo, *args, **kw)
    monkeypatch.setattr(U, "git", git)
    job, up, m, _ = job_of(env, lan)
    assert job["phase"] == "verifying_client" and "older than 2.31" in texts(job)
    assert lan.lan.seen == [] and m.alerts == {}


def test_no_source_answering_names_both_and_is_tried_again(env, lan):  # noqa: F811
    cfg, origin, deploy = env
    lan.down(lan.gh)
    lan.down(lan.lan)
    before = (g(deploy, "rev-parse", "HEAD"), refs(deploy))
    job, up, m, ops = job_of(env, lan, auto=True)
    untouched(env, before, job, ops)
    assert "GitHub did not give v0.1.2" in job["error"] and lan.lan.url in job["error"]
    assert up.load()["auto_failed"] == []


@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
def test_another_certificate_stops_the_update(env, lan, order):  # noqa: F811
    cfg, origin, deploy = env
    lan.order, lan.pin = order, "ab" * 32
    before = (g(deploy, "rev-parse", "HEAD"), refs(deploy))
    job, _, m, ops = job_of(env, lan)
    untouched(env, before, job, ops)
    assert "not the pinned one" in job["error"] and lan.lan.url[8:] in job["error"]
    assert lan.lan.seen == []


def test_an_existing_tag_at_another_commit_is_never_moved(env, lan):  # noqa: F811
    cfg, origin, deploy = env
    g(deploy, "tag", "v0.1.2", "v0.1.0")
    before = (g(deploy, "rev-parse", "HEAD"), refs(deploy))
    job, _, _, ops = job_of(env, lan)
    untouched(env, before, job, ops)
    assert "already has a tag v0.1.2" in job["error"]


def test_a_tag_that_is_not_on_a_sources_main_stops(env, world):  # noqa: F811
    cfg, origin, deploy = env
    g(origin, "checkout", "-q", "-b", "side")
    release(origin, "0.1.2")
    g(origin, "checkout", "-q", "main")
    world.publish()
    before = (g(deploy, "rev-parse", "HEAD"), refs(deploy))
    job, _, _, ops = job_of(env, world)
    untouched(env, before, job, ops)
    assert job["error"] == "v0.1.2 is not on main of GitHub"


def test_another_github_repository_is_read_by_its_own_address(env, world):  # noqa: F811
    """A trusted list naming another repository: not the checkout's origin."""
    cfg, origin, deploy = env
    sha = release(origin, "0.1.2", {"app.py": "two\n"})
    publish(origin, world.gh, "someone/else")
    g(origin, "tag", "-d", "v0.1.2")             # origin does not have it
    job, *_ = job_of(env, world, get=lambda url: (
        200, lst({**GITHUB_ROW, "repo": "someone/else"}), ""))
    assert job["phase"] == "verifying_client" and g(deploy, "rev-parse", "HEAD") == sha


# ----------------------------------------------------------------------------- signatures

def ssh(b: bytes) -> bytes:
    return struct.pack(">I", len(b)) + b


class Key:
    """A throwaway release key, in memory only."""

    def __init__(self):
        self.key = Ed25519PrivateKey.generate()
        raw = self.key.public_key().public_bytes(serialization.Encoding.Raw,
                                                 serialization.PublicFormat.Raw)
        self.blob = ssh(b"ssh-ed25519") + ssh(raw)
        self.line = "ssh-ed25519 " + base64.b64encode(self.blob).decode()

    def sign(self, text: bytes) -> bytes:
        sig = self.key.sign(sshsig.signed_data(text, sshsig.NAMESPACE, b"", "sha512"))
        body = (b"SSHSIG" + struct.pack(">I", 1) + ssh(self.blob)
                + ssh(sshsig.NAMESPACE.encode()) + ssh(b"") + ssh(b"sha512")
                + ssh(ssh(b"ssh-ed25519") + ssh(sig)))
        return f"{sshsig.BEGIN}\n{base64.b64encode(body).decode()}\n{sshsig.END}\n".encode()


def sums(sha, rel="0.1.2", file="SHA256SUMS", extra="") -> bytes:
    return (f"{'ab' * 32}  install/slot.ps1\n@release  {rel}\n@file  {file}\n{extra}"
            f"@commit  {sha}\n").encode()


@pytest.fixture()
def key(monkeypatch):
    k = Key()
    monkeypatch.setattr(sshsig, "RELEASE_SIGNERS", (k.line,))
    monkeypatch.setattr(sshsig, "SIGS_FROM", "")                 # every release (R2b ships one)
    return k


def put(world, web, text: bytes, sig: bytes) -> None:
    world.asset(web, "SHA256SUMS", text)
    world.asset(web, "SHA256SUMS.sig", sig)


@pytest.mark.parametrize("since", ["", "0.1.2", "0.1"])
def test_the_lan_copy_alone_installs_with_the_release_keys_signature(env, lan, key,  # noqa: F811
                                                                     monkeypatch, since):
    cfg, origin, deploy = env
    monkeypatch.setattr(sshsig, "SIGS_FROM", since)
    sha = g(origin, "rev-parse", "v0.1.2")
    lan.down(lan.gh)
    put(lan, lan.lan, sums(sha), key.sign(sums(sha)))
    job, up, m, _ = job_of(env, lan)
    assert job["phase"] == "verifying_client" and g(deploy, "rev-parse", "HEAD") == sha
    no_secret(job, up.status(), m.events)


@pytest.mark.parametrize("case,want", [
    ("commit", "names commit " + "c" * 40), ("release", "another release or file"),
    ("file", "another release or file"), ("twice", "another release or file"),
    ("nocommit", "names commit none"), ("two_commits", "names commit"),
    ("key", "is invalid"), ("bytes", "is invalid"), ("garbage", "is bad_format")])
@pytest.mark.parametrize("who", ["both", "lan"])
def test_a_signature_that_does_not_fit_stops(env, lan, key, case, want, who):  # noqa: F811
    cfg, origin, deploy = env
    sha = g(origin, "rev-parse", "v0.1.2")
    text = {"commit": sums("c" * 40), "release": sums(sha, rel="0.1.1"),
            "file": sums(sha, file="ASSETS.SHA256SUMS"),
            "twice": sums(sha, extra="@release  0.1.2\n"),
            "nocommit": sums(sha).rsplit(b"@commit", 1)[0],
            "two_commits": sums(sha, extra=f"@commit  {'c' * 40}\n")}.get(case, sums(sha))
    sig = Key().sign(text) if case == "key" else b"x" if case == "garbage" else key.sign(text)
    if case == "bytes":
        text += b"\n"
    for web in (lan.gh, lan.lan):
        put(lan, web, text, sig)
    if who == "lan":
        lan.gh.root = lan.tmp / "nowhere"        # GitHub's git is gone
    before = (g(deploy, "rev-parse", "HEAD"), refs(deploy))
    job, up, _, ops = job_of(env, lan, auto=True)
    untouched(env, before, job, ops)
    assert want in job["error"] and up.load()["auto_failed"] == ["v0.1.2"]


def test_the_signature_comes_from_the_next_source_when_the_first_has_none(env, lan, key):  # noqa: F811
    cfg, origin, deploy = env
    sha = g(origin, "rev-parse", "v0.1.2")
    lan.asset(lan.gh, "SHA256SUMS", sums(sha))   # GitHub's .sig is not there yet
    put(lan, lan.lan, sums(sha), key.sign(sums(sha)))
    assert job_of(env, lan)[0]["phase"] == "verifying_client"


def test_a_signature_not_there_yet_fails_and_is_tried_again(env, lan, key):  # noqa: F811
    cfg, origin, deploy = env
    before = (g(deploy, "rev-parse", "HEAD"), refs(deploy))
    job, up, _, ops = job_of(env, lan, auto=True)
    untouched(env, before, job, ops)
    assert "no SHA256SUMS yet" in job["error"] and up.load()["auto_failed"] == []


def test_a_release_before_the_first_signed_one(env, lan, key, monkeypatch):  # noqa: F811
    """v0.181.365 (R2b): it stops, whichever source answered, and nothing more is read."""
    cfg, origin, deploy = env
    monkeypatch.setattr(sshsig, "SIGS_FROM", "0.1.3")
    head = g(deploy, "rev-parse", "HEAD")
    job = job_of(env, lan)[0]
    assert job["status"] == "failed" and "older than v0.1.3, the first signed release" in job["error"]
    assert "Update the router to v0.1.3 or later first" in job["error"]
    assert g(deploy, "rev-parse", "HEAD") == head
    assert not [p for p, _ in lan.gh.seen + lan.lan.seen if "SHA256SUMS" in p]
    sha = g(origin, "rev-parse", "v0.1.2")
    put(lan, lan.lan, sums(sha), key.sign(sums(sha)))
    with pytest.raises(RG.ReleaseError, match="older than v0.1.3, the first signed release"):
        RG.signed(RS.parse(lan.doc(), True)[0], [lan_source(lan)], "v0.1.2", sha)


def test_a_pinned_key_also_binds_a_github_only_update(env, lan, key):  # noqa: F811
    cfg, origin, deploy = env
    sha = g(origin, "rev-parse", "v0.1.2")
    lan.order = ("github",)
    put(lan, lan.gh, sums("c" * 40), key.sign(sums("c" * 40)))
    job = job_of(env, lan)[0]
    assert job["status"] == "failed" and "names commit" in job["error"]
    put(lan, lan.gh, sums(sha), key.sign(sums(sha)))
    assert job_of(env, lan)[0]["phase"] == "verifying_client"


def test_another_certificate_at_the_signature_stops(lan, key, monkeypatch):
    src = lan_source(lan)
    lan.lan.use(cert(lan.tmp, "new")[0])
    with pytest.raises(RS.PinMismatch):
        RG.signed([src], [src], "v0.1.2", "c" * 40)


# ----------------------------------------------------------------------------- Setup

def setup_step(wizard, world, router="https://10.0.0.1:11436", doc="doc", listed=None,  # noqa: F811
               version="0.1.2"):
    """Enrol (the answer carries the list), then the Foundry release step on the real git:
    (ok, the step's events, the release folder)."""
    svc = wizard["svc"]
    ans = {**ENROL, "router_version": version}
    if doc:
        ans["release_sources"] = world.doc() if doc == "doc" else doc
    wizard["answer"][:] = [200, ans]
    root = wizard["tmp"] / "Foundry"
    out = svc.enrol(router, "C1", PIN if router.startswith("https") else "", str(root))
    no_secret(out, svc.status(), (svc.dir() / SA.ENROLMENT_FILE).read_text(encoding="utf-8"))
    svc.mgr.release_sources.get = listed or (lambda url, *pin: (0, None, "down"))
    enr = svc.enrolment()
    L = workstation.layout(str(root), enr["project"])
    job = SA.Job("setup", "install", [], wizard["tmp"] / "job.json")
    r = Runner()
    try:
        ok = svc._step_app(job, r, enr, L)
    finally:
        r.cleanup()
    no_secret(job.d)
    return ok, job.d["events"], Path(L["app"])


def said(events) -> str:
    return " | ".join(f"{e['state']}: {e['detail']}" for e in events)


@pytest.mark.parametrize("router,doc,listed", [
    ("http://r:11435", "doc", None),                                  # a LAN list over http
    ("http://r:11435", None, (404, None, "")), ("http://r:11435", None, (0, None, "")),
    ("https://10.0.0.1:11436", lst(GITHUB_ROW), None),
    ("https://10.0.0.1:11436", {"bad": 1}, (200, ["x"], ""))])
@pytest.mark.parametrize("there", [False, True])
def test_golden_the_setup_git_commands_of_a_github_list(wizard, world, monkeypatch,  # noqa: F811
                                                        router, doc, listed, there):
    monkeypatch.setattr(RS, "GITHUB", "https://github.com")
    m = wizard["machine"]
    monkeypatch.setitem(globals(), "Runner", lambda: m)
    app = str(wizard["tmp"] / "Foundry").replace("\\", "/")
    L = workstation.layout(app, ENROL["project"])
    if there:
        monkeypatch.setattr(m, "exists", lambda p: True)
    ok, ev, _ = setup_step(wizard, world, router, doc, listed and (lambda url, *pin: listed))
    gits = [c for c in m.calls if c[0].lower().replace("\\", "/").endswith(("git", "git.exe"))
            and "--version" not in c]
    git, url = m.which("git"), "https://github.com/Vipast82/foundry-router.git"
    assert ok and gits == ([
        [git, "-C", L["app"], "describe", "--tags", "--exact-match"],
        [git, "-C", L["app"], "fetch", "-q", "-f", url, "+refs/tags/v0.1.2:refs/tags/v0.1.2"],
        [git, "-C", L["app"], "-c", "advice.detachedHead=false", "checkout", "-q", "--force",
         "v0.1.2"]] if there else [
        [git, "-c", "advice.detachedHead=false", "clone", "-q", "--branch", "v0.1.2", "--", url,
         L["app"]]])
    assert said(ev) == (f"running: Foundry v0.1.2 in {L['app']} | ok: "
                        + ("moved to v0.1.2" if there else f"cloned v0.1.2 into {L['app']}"))


@pytest.mark.parametrize("by_env", [True, False])
def test_a_repository_set_by_hand_wins_in_setup(wizard, world, monkeypatch, by_env):  # noqa: F811
    m = wizard["machine"]
    monkeypatch.setitem(globals(), "Runner", lambda: m)
    if by_env:
        monkeypatch.setenv("FOUNDRY_REPO", "ssh://git@host/fork.git")
    else:
        monkeypatch.setattr(RS, "override_of", lambda cfg: RS.github("me/fork", True))
        monkeypatch.setattr(RS, "GITHUB", "https://github.com")
    ok, _, _ = setup_step(wizard, world)
    want = "ssh://git@host/fork.git" if by_env else "https://github.com/me/fork.git"
    assert ok and [c[-2] for c in m.calls if "clone" in c] == [want]
    assert world.lan.seen == []


@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
@pytest.mark.parametrize("down", ["", "gh", "lan"])
def test_setup_installs_from_the_sources(wizard, lan, key, monkeypatch, argvs, order,  # noqa: F811
                                         down):
    lan.order = order
    sha = g(lan.origin, "rev-parse", "v0.1.2")
    for web in (lan.gh, lan.lan):
        put(lan, web, sums(sha), key.sign(sums(sha)))
    if down:
        lan.down(getattr(lan, down))
    ok, ev, app = setup_step(wizard, lan)
    assert ok, said(ev)
    assert g(app, "rev-parse", "HEAD") == sha and (app / "app.py").read_text() == "two\n"
    assert g(app, "describe", "--tags", "--exact-match") == "v0.1.2"
    assert g(app, "remote", "get-url", "origin") == f"{RS.GITHUB}/{GH_REPO}.git"
    assert g(app, "status", "--porcelain") == ""
    assert [p.name for p in app.parent.iterdir() if "new-checkout" in p.name] == []
    assert ("warning: " in said(ev)) == bool(down)
    no_secret([a for a, _ in argvs], (app / ".git" / "config").read_text(encoding="utf-8"))
    # again: nothing to do, nothing read
    n = len(lan.gh.seen) + len(lan.lan.seen)
    ok, ev, _ = setup_step(wizard, lan)
    assert ok and said(ev).endswith("already at v0.1.2")
    assert len(lan.gh.seen) + len(lan.lan.seen) == n


def differ(lan) -> None:
    g(lan.origin, "tag", "-d", "v0.1.2")
    release(lan.origin, "0.1.2", {"app.py": "evil\n"})
    lan.publish("lan")


def alone(lan) -> None:
    lan.down(lan.gh)


def wrong_pin(lan) -> None:
    lan.pin = "ab" * 32


def both_down(lan) -> None:
    lan.down(lan.gh)
    lan.down(lan.lan)


@pytest.mark.parametrize("break_it,want", [
    (differ, "different commits"), (alone, "has no signature this client can check"),
    (wrong_pin, "not the pinned one"), (both_down, "did not give v0.1.2")])
@pytest.mark.parametrize("there", ["no", "empty", "checkout"])
def test_a_setup_that_stops_leaves_the_old_state(wizard, lan, break_it, want, there):  # noqa: F811
    app = Path(workstation.layout(str(wizard["tmp"] / "Foundry"), ENROL["project"])["app"])
    if there == "empty":
        app.mkdir(parents=True)
    elif there == "checkout":
        app.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--branch", "v0.1.1", str(lan.origin), str(app)],
                       check=True, capture_output=True)
        g(app, "tag", "-d", "v0.1.2")
        (app / "app.py").write_text("mine\n", encoding="utf-8")
        before = (g(app, "rev-parse", "HEAD"), refs(app))
    break_it(lan)
    ok, ev, got = setup_step(wizard, lan)
    assert not ok and got == app and want in said(ev), said(ev)
    assert said(ev).endswith("; nothing was changed")
    if there == "checkout":
        assert (g(app, "rev-parse", "HEAD"), refs(app)) == before
        assert (app / "app.py").read_text() == "mine\n"
    else:
        assert app.exists() == (there == "empty") and not (app.exists() and os.listdir(app))
    assert not os.path.exists(str(app) + ".new-checkout")


def test_setup_moves_an_existing_checkout_to_the_release(wizard, lan):  # noqa: F811
    app = Path(workstation.layout(str(wizard["tmp"] / "Foundry"), ENROL["project"])["app"])
    app.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "-q", "--branch", "v0.1.1", str(lan.origin), str(app)],
                   check=True, capture_output=True)
    ok, ev, _ = setup_step(wizard, lan)
    assert ok and "moved to v0.1.2, read from GitHub and the LAN copy" in said(ev)
    assert g(app, "rev-parse", "HEAD") == g(lan.origin, "rev-parse", "v0.1.2")
    assert g(app, "remote", "get-url", "origin") == str(lan.origin)
    # a running coordinator keeps its checkout
    g(app, "checkout", "-q", "v0.1.1")
    wizard["svc"]._coordinator_running = lambda: True
    ok, ev, _ = setup_step(wizard, lan)
    assert ok and "it stays as it is" in said(ev)
    assert g(app, "rev-parse", "HEAD") == g(lan.origin, "rev-parse", "v0.1.1")


def test_setup_never_touches_a_folder_with_other_files(wizard, lan):  # noqa: F811
    app = Path(workstation.layout(str(wizard["tmp"] / "Foundry"), ENROL["project"])["app"])
    app.mkdir(parents=True)
    (app / "mine.txt").write_text("x", encoding="utf-8")
    ok, ev, _ = setup_step(wizard, lan)
    assert not ok and "is not empty" in said(ev) and os.listdir(app) == ["mine.txt"]


@pytest.mark.parametrize("version", ["", "0.1.2; x", "--upload-pack=x", "../x"])
def test_setup_takes_only_a_release_number(wizard, lan, version):  # noqa: F811
    ok, ev, app = setup_step(wizard, lan, version=version)
    assert not ok and "is not a release tag" in said(ev) and not app.exists()


def test_the_routers_list_is_used_when_the_enrolment_has_none(wizard, lan):  # noqa: F811
    """Enrolled over https, so the router's own https list counts (and is saved)."""
    ok, ev, app = setup_step(wizard, lan, doc=None, listed=lan.get)
    assert ok and "the LAN copy" in said(ev), said(ev)
    assert lan.asked and lan.asked[0].endswith(RS.ROUTE)


@pytest.mark.parametrize("router,fp,kept", [
    ("https://10.0.0.1:11436", PIN, True), ("https://10.0.0.1:11436", "AB:CD", False),
    ("http://10.0.0.1:11435", "", False)])
def test_setup_keeps_the_pinned_address_it_enrolled_over(wizard, router, fp, kept):  # noqa: F811
    svc = wizard["svc"]
    wizard["answer"][:] = [200, {**ENROL, "router_version": "0.1.2"}]
    for _ in range(2):                           # the first enrolment, and a repeat
        svc.enrol(router, "C1", fp, str(wizard["tmp"] / "Foundry"))
        c = config.load(svc.cfg_path)["client"]
        assert (c["router_https"], c["router_fingerprint"]) == \
            ((router, "ab" * 32) if kept else ("", ""))
        assert svc.mgr.cfg["client"]["router_https"] == c["router_https"]


def test_setup_reads_the_routers_list_not_an_old_enrolments(wizard, lan):  # noqa: F811
    old = lan.doc()
    old["sources"][1]["cert_sha256"] = "cd" * 32                         # renewed since
    ok, ev, app = setup_step(wizard, lan, doc=old, listed=lan.get)
    assert ok and "the LAN copy" in said(ev), said(ev)


def test_enrolling_with_another_router_drops_the_old_pin(wizard):  # noqa: F811
    svc = wizard["svc"]
    wizard["answer"][:] = [200, {**ENROL, "router_version": "0.1.2"}]
    root = str(wizard["tmp"] / "Foundry")
    svc.enrol("https://10.0.0.1:11436", "C1", PIN, root)
    svc.enrol("http://10.0.0.1:11435", "C1", "", root)                  # the same router
    assert config.load(svc.cfg_path)["client"]["router_https"] == "https://10.0.0.1:11436"
    svc.enrol("http://10.0.0.2:11435", "C1", "", root)
    c = config.load(svc.cfg_path)["client"]
    assert (c["router_https"], c["router_fingerprint"]) == ("", "")


def test_setup_stops_at_something_it_cannot_remove(wizard, lan, monkeypatch):  # noqa: F811
    """A junction another account put where the checkout is made: nothing is written through it."""
    work = wizard["tmp"] / "Foundry" / "app.new-checkout"
    target = wizard["tmp"] / "precious"
    target.mkdir()
    (target / "f.txt").write_text("mine", encoding="utf-8")
    real = RG.remove_tree

    def link(path):
        if path == str(work).replace("\\", "/") or Path(path) == work:
            if not work.exists():
                subprocess.run(["cmd", "/c", "mklink", "/J", str(work), str(target)], check=True,
                               capture_output=True) if os.name == "nt" else \
                    os.symlink(target, work, target_is_directory=True)
        real(path)
    monkeypatch.setattr(RG, "remove_tree", link)
    ok, ev, app = setup_step(wizard, lan)
    assert not ok and "is in the way" in said(ev)
    assert [f.name for f in target.iterdir()] == ["f.txt"] and not (app / ".git").exists()


def test_a_pinned_key_also_binds_a_github_only_setup(wizard, lan, key):  # noqa: F811
    lan.order = ("github",)
    sha = g(lan.origin, "rev-parse", "v0.1.2")
    put(lan, lan.gh, sums("c" * 40), key.sign(sums("c" * 40)))
    ok, ev, app = setup_step(wizard, lan)
    assert not ok and "names commit" in said(ev) and not (app / ".git").exists()
    put(lan, lan.gh, sums(sha), key.sign(sums(sha)))
    ok, ev, app = setup_step(wizard, lan)
    assert ok and g(app, "rev-parse", "HEAD") == sha, said(ev)


# ----------------------------------------------------------------------------- the page, the API

def test_the_managers_list_follows_its_settings_and_the_status_keeps_the_account_out(
        tmp_path, world, monkeypatch):
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "client.toml"))
    import copy
    cfg = copy.deepcopy(config.DEFAULTS)
    cfg["client"].update(state_dir=str(tmp_path / "state"), backend_url=LAN_ROUTER)
    for c in cfg["components"].values():
        c["enabled"] = False
    m = Manager(cfg, popen=lambda argv, **kw: None)
    assert m.update.sources is m.release_sources
    m.release_sources.get = world.get
    assert m.release_sources.path() == str(tmp_path / RS.SAVED_FILE)     # beside client.toml
    right, world.pin, world.order = world.pin, "ab" * 32, ("local", "github")
    m.update.poll()
    assert "not the pinned one" in m.alerts["release_check"]["text"]
    m.dismiss_alert("release_check")
    m.update.poll()
    assert "release_check" not in m.alerts       # said once, not at every check
    m._alert("release_source", "an update's own alert")
    world.pin = right
    m.update.poll()
    assert "release_source" in m.alerts          # a check never takes away an update's alert
    world.order = ("github", "local")
    world.down(world.gh)
    world.latest(world.lan, {**RELEASE, "tag_name": "v99.0.0"})
    from fastapi.testclient import TestClient
    c = TestClient(api.create_app(m, "t" * 40), base_url="http://127.0.0.1")
    h = {"X-Client-Token": "t" * 40}
    u = c.post("/api/update/check", headers=h).json()
    assert u["source"] == "local" and u["latest"] == "99.0.0" and "LAN copy" in u["note"]
    no_secret(u, c.get("/api/status", headers=h).json(), m.observation(), m.events,
              c.get("/api/settings", headers=h).json())


def test_the_page_names_the_lan_copy_and_escapes_the_note():
    page = open(os.path.join(os.path.dirname(api.__file__), "static", "client.html"),
                encoding="utf-8").read()
    assert 'u.source === "local" ? \'<div class="dim">read from the LAN copy</div>\'' in page
    assert 'u.note ? `<div class="dim">${esc(u.note)}</div>`' in page
    assert '"Look for a newer release", "bool"' in page and "newer release on GitHub" not in page
