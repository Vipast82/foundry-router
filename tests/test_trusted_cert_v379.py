"""v0.181.379: an https router whose certificate is trusted the normal way needs no fingerprint.

Every program that talks to a router is run here against a real TLS server on 127.0.0.1 whose
certificate a throwaway authority signed. The authority is trusted only by the test (SSL_CERT_FILE),
never put into this machine's store. Each program must
- go on without a question when the certificate is trusted, has the right name and is in date, and
  store no fingerprint;
- send nothing (no code, no key) when that check fails and no fingerprint was given;
- let a fingerprint decide alone, as before."""
from __future__ import annotations

import datetime
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from tests.client.test_release_source_r4_v361 import Web
from tests.client.test_setup_wizard import ENROL, env as wizard  # noqa: F401  (a fixture)
from tests.release_key import unpinned
from tests.test_create_lxc_sums_v356 import BASH, GOOD, SCRIPTS, _run as create, _sums
from tests.win_ps import SHELLS, needs_ps

ROOT = Path(__file__).resolve().parents[1]
CODE, KEY = "FNDR-AAAA-BBBB", "fk-slot-" + "q7W" * 8
NOW = datetime.datetime.now(datetime.timezone.utc)
DAY = datetime.timedelta(days=1)
ASKS = "a trusted certificate asks nothing"
OLD = "reverse proxy's name, stop"


class Authority:
    """A throwaway certificate authority."""

    def __init__(self, folder: Path, name: str = "ca"):
        self.folder, self.n = folder, 0
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Test {name}")])
        ski = x509.SubjectKeyIdentifier.from_public_key(self.key.public_key())
        c = (x509.CertificateBuilder().subject_name(self.name).issuer_name(self.name)
             .public_key(self.key.public_key()).serial_number(x509.random_serial_number())
             .not_valid_before(NOW - 30 * DAY).not_valid_after(NOW + 30 * DAY)
             .add_extension(x509.BasicConstraints(True, 0), True).add_extension(ski, False)
             .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False,
                                          False), True)
             .sign(self.key, hashes.SHA256()))
        self.ski, self.file = ski, folder / f"{name}.crt"
        self.file.write_bytes(c.public_bytes(serialization.Encoding.PEM))

    def cert(self, *hosts, days: int = 10) -> tuple:
        """(PEM file with key, SHA-256) of a certificate for these names."""
        self.n += 1
        key = ec.generate_private_key(ec.SECP256R1())
        san = []
        for h in hosts:
            try:
                san.append(x509.IPAddress(ipaddress.ip_address(h)))
            except ValueError:
                san.append(x509.DNSName(h))
        c = (x509.CertificateBuilder()
             .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "router")]))
             .issuer_name(self.name).public_key(key.public_key())
             .serial_number(x509.random_serial_number())
             .not_valid_before(NOW - 20 * DAY).not_valid_after(NOW + days * DAY)
             .add_extension(x509.BasicConstraints(False, None), True)
             .add_extension(x509.SubjectAlternativeName(san), False)
             .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
             .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
             .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
                 self.ski), False)
             .sign(self.key, hashes.SHA256()))
        p = self.folder / f"{self.file.stem}-{self.n}.pem"
        p.write_bytes(c.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        return p, hashlib.sha256(c.public_bytes(serialization.Encoding.DER)).hexdigest()


def colons(sha: str) -> str:
    return ":".join(sha.upper()[i:i + 2] for i in range(0, 64, 2))


SLOT = {"kind": "slot", "machine": "m-1", "project": "game1", "slot": "slot-9", "key": KEY,
        "router_version": "0.181.9400", "settings": {},
        # what a router says about the check never counts
        "tls_pinned": "AB:" * 31 + "AB", "tls_trusted": True}


class Router:
    """An https server on 127.0.0.1 that answers the machines' routes and keeps what it was sent."""

    def __init__(self, tmp: Path):
        self.ca, self.other = Authority(tmp), Authority(tmp, "other")
        self.good, self.sha = self.ca.cert("127.0.0.1", "localhost")
        self.web = Web(tmp, self.good)
        self.url, self.bodies = self.web.url, []
        h, router = self.web.srv.RequestHandlerClass, self

        def do_POST(self):
            router.bodies.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            h.do_GET(self)
        h.do_POST = do_POST
        for p, d in (("/health", {"version": "0.181.9400"}), ("/v1/foundry/enroll", SLOT),
                     ("/v1/foundry/secrets/enrollment", SLOT), ("/v1/foundry/secrets/ready", {}),
                     ("/v1/foundry/git-server/enroll", {"server": "git-lan", "report_token": "t0k"}),
                     ("/v1/foundry/git-server/status", {}),
                     ("/v1/foundry/secrets/lanes-key", {"key": "lanes-" + "k" * 30}),
                     ("/v1/foundry/secrets/bundle", {"secrets": [], "config": {}}),
                     ("/v1/foundry/release-source", {"sources": []}),
                     ("/v1/foundry/control/workstation-enrollment",
                      {"kind": "workstation", "machine": "ws-1", "project": "game1",
                       "router_version": "0.181.9400", **{k: SLOT[k] for k in ("tls_pinned", "tls_trusted")}})):
            self.web.files[p] = (200, json.dumps(d).encode())

    def use(self, case: str) -> str:
        """The certificate of `case` from now on; its SHA-256."""
        pem, sha = {"trusted": lambda: (self.good, self.sha),
                    "renewed": lambda: self.ca.cert("127.0.0.1", "localhost"),
                    "wrong name": lambda: self.ca.cert("router.example.com", "192.0.2.10"),
                    "expired": lambda: self.ca.cert("127.0.0.1", days=-1),
                    "not trusted": lambda: self.other.cert("127.0.0.1")}[case]()
        self.web.use(pem)
        self.web.seen.clear()
        self.bodies.clear()
        return sha

    def sent(self) -> bool:
        """Did a code or a key arrive?"""
        return any(CODE.encode() in b for b in self.bodies) or \
            any(KEY in str(h.get("Authorization")) for _, h in self.web.seen)


BAD = ["wrong name", "expired", "not trusted"]


@pytest.fixture()
def router(tmp_path, monkeypatch):
    r = Router(tmp_path)
    # the authority is trusted by this process and its children only
    monkeypatch.setenv("SSL_CERT_FILE", str(r.ca.file))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    from foundry_client import workstation
    monkeypatch.setattr(workstation, "_windows_roots", lambda url: None)   # not this machine's store
    yield r
    r.web.stop()


def module(path: str):
    spec = importlib.util.spec_from_file_location("m_" + re.sub(r"\W", "_", path), ROOT / path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ------------------------------------------------------------------- the installers' own helpers

def helper(path: str) -> str:
    """The Python an installer carries for its calls to the router."""
    t = (ROOT / path).read_text(encoding="utf-8")
    if path.endswith(".ps1"):
        return t.split("\n$Helper = @'\n", 1)[1].split("\n'@\n", 1)[0]
    for part in t.split("<<'PY'\n")[1:]:
        body = part.split("\nPY\n", 1)[0]
        if "/enroll" in body and "HTTPSConnection" in body:
            return body
    raise AssertionError(path)


# installer, its enrolment command, the line that names the answer's file
WS, WP = "install/workstation.sh", "install/workstation.ps1"
SH, SP = "contrib/studio-slot/proxmox/setup-host.sh", "install/slot.ps1"
GIT, JUNC = "install/git-server.sh", "install/junction/junction-entrypoint.sh"
ASKING = [WS, WP, SH, SP]                 # ask a person; GIT asks in its shell part, JUNC never


def run(tmp: Path, router: Router, path: str, *cmd, fp: str = "", answer: str = "", **more):
    f = tmp / "helper.py"
    f.write_text(helper(path), encoding="utf-8")
    out = tmp / "out"
    env = {**os.environ, "ROUTER": router.url, "FINGERPRINT": fp, "FP": fp, "CODE": CODE,
           "OUT": str(out / "a.json"), "PYTHONIOENCODING": "utf-8", "UNATTENDED": "",
           "FOUNDRY_CLIENT_CONFIG": str(tmp / "client.toml"), **more}
    if path == JUNC:                              # writes three files into a folder, as root
        env["OUT"] = str(out)
        f.write_text("import os\nos.chown = lambda *a: None\n" + helper(path), encoding="utf-8")
    if path == GIT:
        (tmp / "hk").write_text("ssh-ed25519 AAAA x\n")
        env.update(FJ_URL="https://192.0.2.60:3000", FJ_SSH_PORT="2222", FJ_HOST_KEY=str(tmp / "hk"),
                   FJ_FP="CD" * 32, FJ_ADMIN="admin", FJ_VERSION="13.0.1")
        answer = answer or f"{CODE}\nadmintoken\n"
    if not cmd:
        if out.exists():
            shutil.rmtree(out)
        out.mkdir()
        cmd = () if path == JUNC else ("enroll",)
    r = subprocess.run([sys.executable, str(f), *cmd], input=answer.encode(), capture_output=True,
                       env=env, timeout=60)
    r.text = (r.stdout + r.stderr).decode("utf-8", "replace").replace("\r\n", "\n")
    assert "Traceback" not in r.text, r.text
    r.d = {}
    if (out / "a.json").exists():
        t = (out / "a.json").read_text()
        r.d = json.loads(t) if t.startswith("{") else dict(x.split("=", 1) for x in t.splitlines())
    return r


@pytest.fixture()
def junction_kind(router):
    router.web.files["/v1/foundry/enroll"] = (200, json.dumps(
        {**SLOT, "slot": "studio-main"}).encode())


@pytest.mark.parametrize("path", [*ASKING, GIT, JUNC])
def test_a_trusted_certificate_asks_nothing_and_is_not_pinned(tmp_path, router, junction_kind, path):
    if path in (WS, WP):
        router.web.files["/v1/foundry/enroll"] = (200, json.dumps(
            {**SLOT, "kind": "workstation"}).encode())
    r = run(tmp_path, router, path)
    assert r.returncode == 0 and router.sent(), r.text
    assert "SHA-256" not in r.text and "[y/N]" not in r.text
    if path == JUNC:
        assert (tmp_path / "out" / "fingerprint.txt").read_text().strip() == ""
    elif path == GIT:
        assert r.d["FOUNDRY_TLS_FINGERPRINT"] == "" and r.d["FOUNDRY_URL"] == router.url
    else:
        assert (r.d["tls_pinned"], r.d["tls_trusted"], r.d["router"]) == ("", True, router.url)


@pytest.mark.parametrize("case", BAD)
@pytest.mark.parametrize("path", [*ASKING, GIT, JUNC])
def test_a_failed_check_without_a_fingerprint_sends_nothing(tmp_path, router, path, case):
    sha = router.use(case)
    for answer in ("n\n", ""):                    # "no", and nobody there to answer
        r = run(tmp_path, router, path, answer=answer)
        assert r.returncode == 1 and not router.web.seen and not router.bodies, r.text
        assert not r.d
    if path in ASKING:
        assert colons(sha) in r.text and "does not trust it by itself" in r.text and ASKS in r.text
        assert "certificate not confirmed" in r.text
    else:
        assert "not trusted here" in r.text


@pytest.mark.parametrize("path", [SH, SP])
def test_a_person_confirms_and_the_certificate_is_pinned(tmp_path, router, path):
    sha = router.use("not trusted")
    r = run(tmp_path, router, path, answer="y\n")
    assert r.returncode == 0 and router.sent(), r.text
    assert (r.d["tls_pinned"], r.d["tls_trusted"]) == (colons(sha), False)


@pytest.mark.parametrize("path", [*ASKING, GIT, JUNC])
def test_a_fingerprint_decides_alone(tmp_path, router, junction_kind, path):
    if path in (WS, WP):
        router.web.files["/v1/foundry/enroll"] = (200, json.dumps(
            {**SLOT, "kind": "workstation"}).encode())
    for case in ("not trusted", "expired", "trusted"):       # the right one: whatever else is wrong
        sha = router.use(case)
        for fp in (colons(sha), sha):
            r = run(tmp_path, router, path, fp=fp)
            assert r.returncode == 0 and router.sent(), r.text
            assert "SHA-256" not in r.text.replace("--fingerprint", "")
            if path in ASKING:
                assert (r.d["tls_pinned"], r.d["tls_trusted"]) == (colons(sha), False)
            elif path == GIT:
                assert r.d["FOUNDRY_TLS_FINGERPRINT"].replace(":", "").lower() == sha
    # another one, even with a trusted certificate: it stops. So a renewed certificate stops a
    # pinned machine, and not one without a pin
    old = router.use("trusted")
    router.use("renewed")
    r = run(tmp_path, router, path, fp=colons(old), answer="" if path == GIT else "y\n")
    assert r.returncode == 1 and not router.web.seen and not r.d, r.text
    assert run(tmp_path, router, path).returncode == 0 and router.sent()


@pytest.mark.parametrize("path", [SH, SP])
def test_the_later_calls_of_an_installer_check_too(tmp_path, router, path):
    """`ready` (and the Windows slot's lanes key) after the enrolment, with what it stored."""
    k = tmp_path / "k"
    k.write_text(KEY)
    r = run(tmp_path, router, path)
    assert r.returncode == 0, r.text

    def ready(**change):
        d = {**json.loads((tmp_path / "out" / "a.json").read_text()), "key": KEY, **change}
        (tmp_path / "out" / "a.json").write_text(json.dumps(d))
        return run(tmp_path, router, path, "ready", *([str(k)] if path == SH else []), answer="y\n",
                   KEYFILE=str(k), fp=change.get("tls_pinned", ""))
    router.use("renewed")
    assert ready().returncode == 0 and router.sent()
    router.use("not trusted")
    r = ready()
    assert r.returncode == 1 and not router.web.seen and "not trusted here" in r.text, r.text
    sha = router.use("not trusted")
    assert ready(tls_pinned=colons(sha)).returncode == 0 and router.sent()


def test_an_unattended_windows_slot_stops_with_its_own_exit_code(tmp_path, router):
    router.use("not trusted")
    r = run(tmp_path, router, SP, answer="y\n", UNATTENDED="1")
    assert r.returncode == 11 and not router.web.seen, r.text
    router.use("trusted")
    assert run(tmp_path, router, SP, UNATTENDED="1").returncode == 0 and router.sent()


def test_the_git_servers_report_checks_too(tmp_path, router):
    assert run(tmp_path, router, GIT).returncode == 0
    router.use("renewed")
    r = run(tmp_path, router, GIT, "report", answer="{}")
    assert r.returncode == 0 and router.web.seen, r.text
    assert run(tmp_path, router, GIT, "version").text.strip() == "0.181.9400"
    router.use("expired")
    for cmd in ("report", "version"):
        r = run(tmp_path, router, GIT, cmd, answer="{}")
        assert r.returncode == 1 and not router.web.seen and "expired" in r.text, r.text


def test_nothing_says_the_old_sentence_any_more():
    for p in [ROOT / x for x in (*ASKING, GIT, JUNC)] + sorted((ROOT / "install").glob("create-*.sh")) \
            + [ROOT / "contrib/studio-slot/proxmox/create-slot-lxc.sh"] \
            + sorted((ROOT / "foundry_client").glob("*.py")):
        t = p.read_text(encoding="utf-8")
        assert OLD not in t and "certificate is renewed and this machine" not in t, p


# --------------------------------------------------------------------------- the Python programs

def _keys(path):
    return lambda url, fp: module(path).connect(url, fp)


def _client(url, fp):
    from foundry_client import workstation
    return workstation._connect(url, fp)


def _lanes(url, fp):
    from foundry_client import slot_lanes_key as L
    c, _ = L._conn(url, fp, 20)
    c.connect()
    return c


CONNECTS = {"client": _client, "slot": _keys("contrib/studio-slot/proxmox/slot-keys.py"),
            "windows slot": _keys("install/slot-keys-win.py"), "lanes": _lanes}


@pytest.mark.parametrize("who", CONNECTS)
def test_the_programs_connections(router, who):
    go = CONNECTS[who]
    for case in ("trusted", "renewed"):
        router.use(case)
        c = go(router.url, "")
        c.request("GET", "/health")
        assert json.loads(c.getresponse().read())["version"] == "0.181.9400"
        c.close()
    for case in BAD:
        sha = router.use(case)
        with pytest.raises(OSError):
            go(router.url, "")
        go(router.url, colons(sha)).close()
        assert not router.web.seen
    router.use("trusted")
    with pytest.raises(OSError):                  # a wrong pin on a trusted certificate
        go(router.url, colons(sha))


def test_the_slots_secrets(router, tmp_path, monkeypatch):
    m = module("contrib/studio-slot/slot-secrets.py")
    monkeypatch.setattr(m, "HOST_CA", str(tmp_path / "none"))

    def get(fp=""):
        return m.fetch(router.url, KEY, "game1", "slot-9", "", fp, 20)
    get()
    assert router.sent()
    for case in BAD:
        sha = router.use(case)
        with pytest.raises(OSError):
            get()
        assert not router.web.seen
        get(sha)
        assert router.sent()
    # an authority only the slot's host trusts counts through the mounted list
    monkeypatch.setenv("SSL_CERT_FILE", str(router.other.file))
    router.use("trusted")
    with pytest.raises(OSError):
        get()
    assert not router.web.seen
    monkeypatch.setattr(m, "HOST_CA", str(router.ca.file))
    get()
    assert router.sent()


def test_a_slots_stored_pin_and_the_way_to_drop_it(tmp_path, monkeypatch):
    m = module("contrib/studio-slot/proxmox/slot-keys.py")
    (tmp_path / "slot.env").write_text("FOUNDRY_URL=https://192.0.2.1:11436\n"
                                       "FOUNDRY_TLS_FINGERPRINT=AB:CD\n")
    got = []
    monkeypatch.setattr(m, "ACCESS", str(tmp_path / "access"))
    monkeypatch.setattr(m, "refresh", lambda a, conf, router, fp: got.append(fp) or 0)
    for args in ([], ["--fingerprint", ""], ["--fingerprint", "12:34"]):
        m.main(["--root", str(tmp_path), *args])
    assert got == ["AB:CD", "", "12:34"]


def test_the_clients_release_list_sends_its_key_only_after_the_check(router):
    from foundry_client import release_source as RS
    url = router.url + RS.ROUTE
    assert RS.read_list(url, "", KEY)[0] == 200 and router.sent()
    for case in BAD:
        router.use(case)
        assert RS.read_list(url, "", KEY)[0] == 0 and not router.web.seen
    sha = router.use("not trusted")
    assert RS.read_list(url, sha, KEY)[0] == 200 and router.sent()
    router.use("renewed")
    with pytest.raises(RS.PinMismatch):
        RS.read_list(url, sha, KEY)
    assert not router.web.seen


# --------------------------------------------------------------------------------- the client

def test_workstation_fetch_writes_how_the_answer_was_checked(router, tmp_path, monkeypatch):
    from foundry_client import secrets, workstation as W
    monkeypatch.setattr(secrets, "get", lambda name, *a, **k: KEY)
    monkeypatch.setattr(W, "enrolled", lambda *a: {"enrolled": True, "project": "game1", "backend_url": ""})
    out = tmp_path / "e.json"

    def got(fp=""):
        W.fetch(str(out), router.url, fp)
        d = json.loads(out.read_text(encoding="utf-8"))
        return d["tls_pinned"], d["tls_trusted"]
    assert got() == ("", True)
    sha = router.use("not trusted")
    assert got(sha) == (sha, False)
    out.unlink()
    router.use("not trusted")
    with pytest.raises((OSError, SystemExit)) as e:
        got()
    assert "not trusted here" in str(e.value) and not router.web.seen and not out.exists()


PIN = "ab" * 32


def _cfg():
    return {"client": {"router_https": "https://192.0.2.1:11436", "router_fingerprint": PIN}}


@pytest.mark.parametrize("name,enr,kept", [
    ("a repair through the proxy", {"router": "https://foundry.example.com", "tls_trusted": True}, True),
    ("a repair over http", {"router": "http://192.0.2.7:11435"}, True),
    ("a project more, through the proxy", {"router": "https://foundry.example.com", "keys": {"a": "b"},
                                           "keys_kept": ["c"]}, True),
    ("the same router enrolled again through the proxy",
     {"router": "https://foundry.example.com", "tls_trusted": True, "keys": {"a": "b"},
      "tls": {"fingerprint": colons(PIN)}}, True),
    ("another router", {"router": "https://other.example.com", "tls_trusted": True,
                        "keys": {"a": "b"}, "tls": {"fingerprint": "cd" * 32}}, False),
    ("an answer that names a fingerprint of its own",
     {"router": "https://foundry.example.com", "tls": {"fingerprint": "cd" * 32}}, True)])
def test_no_answer_makes_a_pinned_workstation_drop_its_pin(name, enr, kept):
    from foundry_client import workstation as W
    cfg = _cfg()
    W.follow_router(cfg, enr)
    assert cfg == (_cfg() if kept else {"client": {"router_https": "", "router_fingerprint": ""}})


def test_a_trusted_address_stays_https():
    from foundry_client import workstation as W
    at, said = "https://foundry.example.com", "http://192.0.2.1:11435"
    enr = {"router": at, "router_http": said, "tls_trusted": True,
           "kilo_provider": {"options": {"baseURL": said + "/v1"}}}
    got = W.keep_address(enr)
    assert got["router_http"] == at and got["kilo_provider"]["options"]["baseURL"] == at + "/v1"
    for other in ({**enr, "tls_trusted": False}, {**enr, "tls_trusted": "yes"},
                  {**enr, "router": "http://192.0.2.1:11435"}):
        assert W.keep_address(other) is other


def test_the_setup_page_enrols_without_a_question_and_asks_when_the_check_fails(wizard, router):
    """The Setup page with the client's own connection and a real server."""
    from foundry_client import config
    router.web.files["/v1/foundry/enroll"] = (200, json.dumps(ENROL).encode())
    wizard["svc"].connect = None
    ask = {"router": router.url, "code": CODE, "root": str(wizard["tmp"] / "F")}
    for case in BAD:
        router.use(case)
        r = wizard["c"].post("/api/setup/enrol", json=ask)
        assert r.status_code == 409 and r.json()["fingerprint_needed"] == "AB:CD:EF" and r.json()["reason"]
        assert not router.web.seen and not router.bodies
    router.use("trusted")
    r = wizard["c"].post("/api/setup/enrol", json=ask)
    assert r.status_code == 200, r.text
    assert router.sent()
    cl = config.load(wizard["tmp"] / "cfg" / "client.toml")["client"]
    assert cl["router_https"] == cl["router_fingerprint"] == "" and cl["backend_url"] == router.url


# ------------------------------------------------------------------------- the shell installers

needs_bash = pytest.mark.skipif(not BASH, reason="no GNU bash")
LXC = "install/create-git-lxc.sh"


def test_the_shell_check_is_the_same_text_everywhere():
    line = [ln for ln in (ROOT / GIT).read_text(encoding="utf-8").splitlines()
            if ln.startswith("router_trusted()")]
    assert len(line) == 1 and "curl -q -sS" in line[0] and " -k" not in line[0]
    for p in (LXC, *(s[0] for s in SCRIPTS.values())):
        assert (ROOT / p).read_text(encoding="utf-8").count("\n" + line[0] + "\n") == 1, p


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("curl"),
                    reason="needs a curl that reads SSL_CERT_FILE")
def test_the_shell_check_with_the_real_curl(router, tmp_path):
    line = next(ln for ln in (ROOT / GIT).read_text(encoding="utf-8").splitlines()
                if ln.startswith("router_trusted()"))
    (tmp_path / ".curlrc").write_text("insecure\n")          # a setting of the user's never counts

    def ok():
        r = subprocess.run(["bash", "-c", line + '\nrouter_trusted "$1" && echo YES || echo "NO $TLS_WHY"',
                            "x", router.url], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "HOME": str(tmp_path)})
        return r.stdout.strip()
    for case in ("trusted", "renewed"):
        router.use(case)
        assert ok() == "YES"
    for case in BAD:
        router.use(case)
        out = ok()
        assert out.startswith("NO curl:") and "\n" not in out and not router.web.seen


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_the_proxmox_scripts_ask_only_when_the_check_fails(tmp_path, kind):
    sums = _sums((GOOD, SCRIPTS[kind][1]))
    r = create(tmp_path, kind, sums=sums, router="https://foundry.example.com")
    assert r.rc == 0, r.text
    assert "openssl" not in r.log and "--fingerprint" not in r.log and "SHA-256: AB" not in r.text
    r = create(tmp_path, kind, sums=sums, router="https://foundry.example.com", STUB_TLS="60")
    assert r.rc == 0, r.text
    assert "[--fingerprint] [AB:CD:EF]" in r.log and ASKS in r.text and "certificate problem" in r.text


@pytest.fixture()
def host(tmp_path, router):
    """tests/test_release_fetch_sh_v363.py's machine, its https router with our certificate."""
    from tests.test_release_fetch_sh_v363 import Host, posix, slot_env
    (tmp_path / "h").mkdir()
    h = Host(tmp_path / "h")
    h.env, h.posix, h.slot_env = {"SSL_CERT_FILE": str(router.ca.file)}, posix, slot_env
    h.tls.use(router.good)
    yield h
    h.stop()


def slot_values(h) -> dict:
    return dict(ln.split("=", 1) for ln in (h.root / "slot.env").read_text(encoding="utf-8").splitlines()
                if "=" in ln and not ln.startswith("#"))


@needs_bash
def test_setup_host_from_enrolment_to_a_repair_and_a_move(host, router):
    """The whole script: nothing asked, no pin in slot.env, the LAN copy counts as over a pinned
    address; a renewed certificate changes nothing; a pinned slot moves only when told to."""
    sh = "contrib/studio-slot/proxmox/setup-host.sh"
    host.answer("slot", host.doc("github", "local"))

    def go(*args, code=""):
        host.tls.seen.clear()
        return host.sh(sh, "--no-build", "--router", host.tls.url, *args, code=code, **host.env)
    r = go("--code-stdin", code="FNDR-1").ok()
    v = slot_values(host)
    assert v["FOUNDRY_URL"] == host.tls.url and v["FOUNDRY_TLS_FINGERPRINT"] == ""
    assert "[y/N]" not in r.text and r.block()[0][2] == "yes"
    host.tls.use(router.ca.cert("127.0.0.1")[0])                       # renewed
    go("--repair").ok()
    assert slot_values(host)["FOUNDRY_TLS_FINGERPRINT"] == ""
    # not trusted, and nobody confirms: nothing is sent and slot.env stays
    pem, sha = router.other.cert("127.0.0.1")
    host.tls.use(pem)
    was = (host.root / "slot.env").read_bytes()
    r = go("--repair")
    assert r.rc == 1 and not host.tls.seen and ASKS in r.text
    assert (host.root / "slot.env").read_bytes() == was
    # pinned: kept by a repair that names none, and a trusted certificate does not replace it
    go("--repair", "--fingerprint", colons(sha)).ok()
    assert slot_values(host)["FOUNDRY_TLS_FINGERPRINT"] == colons(sha)
    go("--repair").ok()
    assert slot_values(host)["FOUNDRY_TLS_FINGERPRINT"] == colons(sha)
    host.tls.use(router.good)
    r = go("--repair")
    assert r.rc == 1 and not host.tls.seen and "--fingerprint none" in r.text
    assert slot_values(host)["FOUNDRY_TLS_FINGERPRINT"] == colons(sha)
    go("--repair", "--fingerprint", "none").ok()
    assert slot_values(host)["FOUNDRY_TLS_FINGERPRINT"] == ""


@needs_bash
def test_workstation_sh_with_a_trusted_certificate(host, router):
    host.answer("workstation", host.doc("github", "local"))
    game = host.root / "game" / "game1"
    game.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(game)], check=True)
    args = ["--router", host.tls.url, "--root", host.posix(host.root), "--skip-tools", "--no-studio",
            "--no-start"]

    def go(*more, **kw):
        host.tls.seen.clear()
        return host.sh(WS, *args, *more, **host.env, **kw)
    host.tls.use(router.other.cert("127.0.0.1")[0])
    r = go("--code-stdin", code="FNDR-1")
    assert r.rc == 1 and not host.tls.seen and ASKS in r.text
    host.tls.use(router.good)
    r = go("--code-stdin", code="FNDR-1").ok()
    d = json.loads((host.stub / "applied.json").read_text(encoding="utf-8"))
    assert (d["tls_pinned"], d["tls_trusted"], d["router"]) == ("", True, host.tls.url)
    assert "[y/N]" not in r.text and r.block()[0][2] == "yes"
    host.put(host.stub / "enrolled", json.dumps({"enrolled": True, "projects": ["game1"],
                                                 "backend_url": host.tls.url}))
    host.tls.use(router.ca.cert("127.0.0.1")[0])                       # renewed
    r = go("--repair").ok()
    d = json.loads((host.stub / "applied.json").read_text(encoding="utf-8"))
    assert (d["tls_pinned"], d["tls_trusted"]) == ("", True)


@needs_bash
def test_foundry_slot_reads_the_list_over_a_trusted_address(host, router):
    fs = "contrib/studio-slot/proxmox/foundry-slot.sh"
    host.listed(host.doc("github", "local"))

    def go():
        host.tls.seen.clear()
        return host.sh(fs, "update", "--version", "0.181.9400", "--no-switch", "--min-free-gb", "0",
                       **host.env)
    host.slot_env(host, fp="")
    r = go()
    assert r.rc == 3 and r.block()[0][2] == "yes", r.text
    assert any("Bearer " in str(h.get("Authorization")) for _, h in host.tls.seen)
    shutil.rmtree(host.root / "image-src", onerror=lambda f, p, e: (os.chmod(p, 0o700), f(p)))
    host.tls.use(router.other.cert("127.0.0.1")[0])
    r = go()
    assert r.rc == 3 and not host.tls.seen and r.block()[0][2] == "no", r.text
    assert "could not be read" in r.text


# ------------------------------------------------------------------------------- the PowerShells

@needs_ps
@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: Path(s).stem if isinstance(s, str) else None)
@pytest.mark.parametrize("path", [WP, SP])
def test_both_powershells_enrol_with_a_trusted_certificate(tmp_path, router, shell, path):
    """The script's own Invoke-Helper, Update-RootCertificates and helper, with py -3.12 = this
    Python: no question, no pin; and nothing sent when the check fails."""
    if path == WP:
        router.web.files["/v1/foundry/enroll"] = (200, json.dumps(
            {**SLOT, "kind": "workstation"}).encode())
    t = unpinned((ROOT / path).read_text(encoding="utf-8"))

    def fn(name):
        a = t.index(f"function {name}")
        return t[a:t.index("\n}\n", a) + 3]
    (tmp_path / "api.py").write_text(helper(path), encoding="utf-8")
    s = tmp_path / "run.ps1"
    s.write_text("param($Router, $api, $answer, $Python)\n$Fingerprint = ''; $Unattended = $true\n"
                 "$enrollFile = $answer\n"
                 "function py { $a = @($args | Select-Object -Skip 1); & $Python @a }\n"
                 + fn("Invoke-Helper") + fn("Update-RootCertificates")
                 + "Update-RootCertificates\n$env:CODE = '" + CODE + "'\n"
                 "Invoke-Helper @('enroll')\nif ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
                 "Write-Host ('PIN=[' + (Invoke-Helper @('get', 'tls_pinned')) + '] TRUSTED=' + "
                 "(Invoke-Helper @('get', 'tls_trusted')))\nexit 0\n", encoding="utf-8")

    def go():
        return subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(s), "-Router", router.url,
             "-api", str(tmp_path / "api.py"), "-answer", str(tmp_path / "a.json"), "-Python", sys.executable],
            input=b"", capture_output=True, timeout=120, cwd=str(tmp_path),
            env={**os.environ, "PYTHONIOENCODING": "utf-8",
                 "FOUNDRY_CLIENT_CONFIG": str(tmp_path / "client.toml")})
    router.use("not trusted")
    r = go()
    assert r.returncode in (1, 11) and not router.sent() and not router.bodies, r.stdout + r.stderr
    router.use("trusted")
    r = go()
    out = (r.stdout + r.stderr).decode("utf-8", "replace")
    assert r.returncode == 0 and router.sent(), out
    assert "PIN=[] TRUSTED=True" in out and "SHA-256" not in out
