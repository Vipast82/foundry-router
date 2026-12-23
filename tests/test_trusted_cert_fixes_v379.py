"""v0.181.379, the address and the certificate of the router after their review: an address without
a scheme, redirects, the listener switched off under pinned machines, Windows' own request before
the client gives up, moving a workstation, and one check for every connection."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests import test_proxy_trust as PT
from tests.client.test_release_source_r4_v361 import Web
from tests.client.test_setup_wizard import ENROL, env as wizard  # noqa: F401  (a fixture)
from tests.stand_in import stand_in
from tests.test_create_lxc_sums_v356 import BASH
from tests.test_proxy_trust import FWD, PASS, PROXY, PUBLIC, SETTINGS, _from, _said, _set, H
from tests.test_proxy_trust import _no_docker, env  # noqa: F401  (fixtures)
from tests.test_trusted_cert_v379 import (CODE, JUNC, KEY, SH, SLOT, SP, WP, WS, colons, helper,
                                          host, module, needs_bash, router, slot_values)  # noqa: F401
from tests.win_ps import SHELLS, needs_ps

ROOT = Path(__file__).resolve().parents[1]
LAN_HTTP = ["192.168.0.10:11435", "192.168.0.10", "[fd00::1]:11435", "[fd00::1]", "localhost",
            "localhost:11435", "router", "router:11435", "router:8080", "router.lan:11435", "router.lan:8080",
            "192.168.0.10:8080", "foundry.example.com:11435"]
NAMES = ["foundry.example.com", "Foundry.Example.com", "foundry.example.com/", "foundry.example.com:443",
         "a.b.example.org", "4u.example.com", "foundry.example.com:11436", "router.lan:11436",
         "router:11436", "192.168.0.10:11436", "[fd00::1]:11436"]
UNCLEAR = ["router.lan", "router.LAN/", "router.local", "router.home.arpa", "router.internal",
           "foundry.example.com:8080", "foundry.example.com.:8443/"]
FULL = ["http://foundry.example.com", "https://router.lan", "http://192.168.0.10:11435"]
WANT = {**{a: "http://" + a for a in LAN_HTTP}, **{a: "https://" + a for a in NAMES},
        **{a: "" for a in UNCLEAR}, **{a: a for a in FULL}}


# --------------------------------------------------------------- 1. an address without a scheme

LXC = ["contrib/studio-slot/proxmox/create-slot-lxc.sh", "install/create-workstation-lxc.sh"]


def sh_function(path: str) -> str:
    t = (ROOT / path).read_text(encoding="utf-8")
    m = re.search(r"^ *with_scheme\(\) \{.*?^ *\}\n", t, re.M | re.S)
    assert m, path
    return re.sub(r"^ +", "", m.group(0), flags=re.M)


@needs_bash
def test_the_shell_installers_add_the_scheme():
    texts = {sh_function(p) for p in (SH, WS, JUNC, *LXC)}
    assert len(texts) == 1                                    # one text in all of them
    s = "set -euo pipefail\n" + texts.pop() + \
        'for a in "$@"; do if r="$(with_scheme "$a")"; then echo "$a=$r"; else echo "$a="; fi; done\n'
    r = subprocess.run([BASH, "-c", s, "x", *WANT], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert dict(ln.split("=", 1) for ln in r.stdout.splitlines()) == WANT


def test_no_installer_puts_http_before_a_name_by_itself():
    for p in (SH, WS, JUNC, WP, SP, *LXC, "foundry_client/setup_api.py"):
        t = (ROOT / p).read_text(encoding="utf-8")
        assert not re.search(r"""ROUTER="http://\$ROUTER"|router="http://\$router"|"""
                             r"""\$Router = "http://\$Router"|"http://" \+ router""", t), p


@needs_ps
@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: Path(s).stem if isinstance(s, str) else None)
def test_the_windows_installers_add_the_scheme(tmp_path, shell):
    fns = set()
    for p in (WP, SP):
        t = (ROOT / p).read_text(encoding="utf-8")
        a = t.index("function Add-Scheme")
        fns.add(t[a:t.index("\n}\n", a) + 3])
    assert len(fns) == 1
    (tmp_path / "in.txt").write_text("\n".join(WANT), encoding="ascii")
    (tmp_path / "t.ps1").write_text(
        "param($f)\n" + fns.pop() + 'foreach ($a in (Get-Content $f)) { Write-Output "$a=$(Add-Scheme $a)" }\n',
        encoding="utf-8")
    r = subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(tmp_path / "t.ps1"),
                        str(tmp_path / "in.txt")], capture_output=True, text=True, timeout=120)
    assert dict(ln.split("=", 1) for ln in r.stdout.splitlines()) == WANT, r.stderr


def test_the_setup_page_adds_the_scheme(wizard):  # noqa: F811
    from foundry_client import workstation as W
    for a, want in WANT.items():
        if want:
            assert W.with_scheme(a) == want
        else:
            with pytest.raises(ValueError, match="http:// or https://"):
                W.with_scheme(a)
    seen = []

    def connect(router, fp, *a):
        seen.append(router)
        raise OSError("stopped here")
    wizard["svc"].connect = connect
    ask = {"code": CODE, "root": str(wizard["tmp"] / "F")}
    assert wizard["c"].post("/api/setup/enrol", json={"router": "foundry.example.com", **ask}).status_code == 502
    assert seen == ["https://foundry.example.com"]
    r = wizard["c"].post("/api/setup/enrol", json={"router": "router.lan", **ask})
    assert r.status_code == 400 and "http:// or https://" in r.text and len(seen) == 1


@needs_bash
def test_setup_host_sends_no_code_to_an_unclear_name(host):  # noqa: F811
    r = host.sh(SH, "--no-build", "--router", "router.lan", "--code-stdin", code=CODE, **host.env)
    assert r.rc == 1 and "https://router.lan" in r.text and not host.tls.seen


# --------------------------------------------------------------------------------- 2. redirects

@pytest.fixture()
def sign_in(tmp_path):
    """A proxy that sends everybody to its own sign-in, on another name."""
    a, b = Web(tmp_path), Web(tmp_path)

    class Any(dict):
        def __contains__(self, k):
            return True

        def __getitem__(self, k):
            return b.url.replace("127.0.0.1", "localhost") + "/login"
    a.files = Any()
    b.files["/login"] = (200, b"{}")
    h = a.srv.RequestHandlerClass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        h.do_GET(self)
    h.do_POST = do_POST
    yield a, b
    a.stop()
    b.stop()


def _relay(url):
    from foundry_client.relay import Relay
    return Relay(None, {"client": {"backend_url": url}}, KEY)


def _move(url):
    from foundry_client import move
    return move._release_via_router({"client": {"backend_url": url}})("game1")


def _coordinator(url):
    from foundry_coordinator.adapters.foundry import FoundryClient
    return FoundryClient(url, KEY, timeout=10)


def _media(url):
    m = module("contrib/media-adapter/foundry_media_mcp.py")
    return m.http({"foundry_url": url, "api_key": KEY}, "GET", "/media/models")


CALLS = {"client report": lambda u: _relay(u)._http_post("/v1/foundry/telemetry/heartbeat", {}),
         "client specs": lambda u: _relay(u).machine_specs(), "client move": _move,
         "coordinator": lambda u: _coordinator(u)._req("GET", "/v1/foundry/work/usage"),
         "coordinator, optional": lambda u: _coordinator(u)._get_optional("/v1/foundry/work/x"),
         "coordinator settings": lambda u: _coordinator(u).get_config("game1"), "media": _media}


@pytest.mark.parametrize("who", CALLS)
def test_a_key_never_follows_a_redirect(sign_in, monkeypatch, who):
    from foundry_client import secrets
    monkeypatch.setattr(secrets, "get", lambda *a, **k: KEY)
    a, b = sign_in
    if who == "client specs":
        assert CALLS[who](a.url) == {}
    else:
        with pytest.raises(Exception) as e:
            CALLS[who](a.url)
        assert "redirect" in str(e.value) and "sign-in" in str(e.value), str(e.value)
    assert a.seen and not b.seen


@pytest.mark.parametrize("path", [WS, WP, SH, SP, "install/git-server.sh", JUNC])
def test_an_installer_says_what_a_redirect_means(tmp_path, router, path):  # noqa: F811
    from tests.test_trusted_cert_v379 import run
    router.web.files["/v1/foundry/enroll"] = (302, b"<html>Found</html>")
    router.web.files["/v1/foundry/git-server/enroll"] = (302, b"<html>Found</html>")
    r = run(tmp_path, router, path)
    assert r.returncode == 1 and "redirect" in r.text and "sign-in" in r.text, r.text


def test_the_setup_page_says_what_a_redirect_means(wizard, router):  # noqa: F811
    router.web.files["/v1/foundry/enroll"] = (302, b"<html>Found</html>")
    wizard["svc"].connect = None
    r = wizard["c"].post("/api/setup/enrol", json={"router": router.url, "code": CODE,
                                                    "root": str(wizard["tmp"] / "F")})
    assert r.status_code == 400 and "redirect" in r.text and "sign-in" in r.text


# ----------------------------------------------------------- 3. the listener under pinned machines

BUNDLE = PT.SLOT_PULL
OWN = {"https_enabled": True}


def _slot(env):  # noqa: F811
    from tests.test_machines import _deployed
    _deployed(env["app"])
    env["c"].post("/admin/api/secrets/init", json={"passphrase": PASS}, headers=H)
    code = env["c"].post(
        "/admin/api/machines", headers=H, json={
            "kind": "slot", "project": "animaluprising", "slot": "slot-2", "ip": "192.168.0.52",
            "place_link": "roblox-studio:1+launchmode:edit+task:EditPlace+placeId:111+universeId:222"}).json()
    r = env["c"].post("/v1/foundry/enroll", json={"code": code["code"], "hostname": "s2"})
    return {"Authorization": "Bearer " + r.json()["key"]}


def test_switching_the_listener_off_names_the_machines_that_use_it(env):  # noqa: F811
    from foundry_router.config import SecretsConfig
    auth, conf = _slot(env), lambda: env["svc"].config_store.config.secrets
    _set(env)
    assert env["c"].post(SETTINGS, json=OWN, headers=H).status_code == 200
    # over the router's own TLS (the test client's https scheme, no proxy)
    assert env["c"].get(BUNDLE, headers=auth).status_code == 200
    for body, to in (({"https_enabled": False}, PUBLIC), ({"https_port": 11499}, "11499")):
        r = env["c"].post(SETTINGS, json=body, headers=H)
        assert r.json()["error"]["code"] == "machines_on_listener", r.text
        assert "slot-2" in _said(r) and to in _said(r)
        assert conf().https_enabled is True and conf().https_port == SecretsConfig().https_port
    # nothing else asks, and only a plain yes counts
    assert env["c"].post(SETTINGS, json={"pull_log_days": 9, **OWN}, headers=H).status_code == 200
    r = env["c"].post(SETTINGS, json={"https_enabled": False, "confirm": "yes"}, headers=H)
    assert r.status_code == 409
    # its newest pull came through the proxy: it needs the listener no more, only this page does
    assert _from(env, PROXY, FWD).get(BUNDLE, headers=auth).status_code == 200
    r = env["c"].post(SETTINGS, json={"https_enabled": False}, headers=H)
    assert r.status_code == 409 and "slot-2" not in _said(r) and "This page is open" in _said(r)
    page = _from(env, PROXY, {**H, **FWD})
    assert page.post(SETTINGS, json={"https_enabled": False}).status_code == 200


def test_a_confirmed_switch_goes_through_and_plain_http_never_asks(env):  # noqa: F811
    auth = _slot(env)
    env["c"].post(SETTINGS, json=OWN, headers=H)
    assert env["c"].get(BUNDLE, headers=auth).status_code == 200
    r = env["c"].post(SETTINGS, json={"https_enabled": False, "confirm": True}, headers=H)
    assert r.status_code == 200 and env["svc"].config_store.config.secrets.https_enabled is False
    env["c"].post(SETTINGS, json=OWN, headers=H)
    lan = _from(env, "192.168.0.60")
    assert lan.get(BUNDLE, headers=auth).status_code == 200
    assert lan.post(SETTINGS, json={"https_enabled": False}, headers=H).status_code == 200


def test_a_pull_log_from_before_the_way_was_kept(tmp_path):
    """An older database gets the column; an https pull with no way named counts as the listener's."""
    import sqlite3
    from foundry_router.secret_store import SecretStore
    s = SecretStore(tmp_path / "s.db")
    s.record_pull("old", "", "", "https", "", "", [], "ok")
    s.record_pull("web", "", "", "https", "", "", [], "ok", via="proxy")
    s.record_pull("lan", "", "", "http", "", "", [], "ok")
    s.conn.close()
    c = sqlite3.connect(tmp_path / "s.db")
    c.execute("ALTER TABLE secret_pulls DROP COLUMN via")
    c.commit()
    c.close()
    s = SecretStore(tmp_path / "s.db")
    s.record_pull("web", "", "", "https", "", "", [], "unchanged", via="proxy")
    s.record_pull("own", "", "", "https", "", "", [], "ok", via="own")
    s.record_pull("own", "", "", "http", "", "", [], "refused")
    assert s.pullers("own") == ["old", "own"] and s.pullers("http") == ["lan"]
    s.conn.close()


def _over_tls(env, extra=None):  # noqa: F811
    """The trusted proxy, calling the router's own HTTPS port."""
    return PT.TestClient(PT.Peer(env["app"], PROXY), base_url="https://testserver",
                         headers={**FWD, **(extra or {})})


def test_a_proxy_on_the_https_port_uses_the_listener_too(env):  # noqa: F811
    auth, conf = _slot(env), lambda: env["svc"].config_store.config.secrets
    _set(env)
    assert env["c"].post(SETTINGS, json=OWN, headers=H).status_code == 200
    page, plain = _over_tls(env), _from(env, PROXY, FWD)
    assert page.get(BUNDLE, headers=auth).status_code == 200
    assert env["svc"].secret_store.pullers("own") == ["slot-2"]
    # its header does not change that
    assert _over_tls(env, {"X-Forwarded-Proto": "http"}).get(BUNDLE, headers=auth).status_code == 200
    assert "slot-2" in env["svc"].secret_store.pullers("own")
    r = plain.post(SETTINGS, json={"https_enabled": False}, headers=H)
    assert r.status_code == 409 and "slot-2" in _said(r)
    assert plain.get(BUNDLE, headers=auth).status_code == 200          # no machine is left there
    # the page itself came in there: asked about, for a new port too
    for body in ({"https_enabled": False}, {"https_port": 11499}):
        r = page.post(SETTINGS, json=body, headers=H)
        assert r.json()["error"]["code"] == "machines_on_listener" and "This page" in _said(r)
    # nothing would serve HTTPS any more: no confirmation helps
    r = page.post(SETTINGS, json={"https_enabled": False, "allow_http": False, "confirm": True}, headers=H)
    assert r.status_code == 400 and "11435" in _said(r, 400) and conf().https_enabled and conf().allow_http
    r = plain.post(SETTINGS, json={"https_enabled": False, "allow_http": False}, headers=H)
    assert r.status_code == 200, r.text
    # and the listener still runs until the restart: that page proves nothing for later
    env["svc"].config_store.save(lambda raw: raw["secrets"].update(https_enabled=False, allow_http=True))
    assert page.post(SETTINGS, json={"allow_http": False}, headers=H).status_code == 400


def test_the_listener_stays_while_it_is_the_only_way_to_sign_in(env):  # noqa: F811
    from foundry_router import secrets_api as S
    from types import SimpleNamespace as N
    cfg = env["svc"].config_store.config
    on = cfg.model_copy(update={
        "secrets": cfg.secrets.model_copy(update={"https_enabled": True}),
        "users_auth": cfg.users_auth.model_copy(update={"enabled": True, "allow_http_login": False})})
    off = on.secrets.model_copy(update={"https_enabled": False})
    req = N(scope={"type": "http", "scheme": "https", "client": ("192.0.2.9", 1), "headers": []}, app=env["app"])
    with pytest.raises(S.SecretStoreError, match="nobody could sign in") as e:
        S._sign_in_way(req, on, off)
    assert e.value.status == 409
    S._sign_in_way(req, on, on.secrets)                          # nothing changes
    S._sign_in_way(req, on, on.secrets.model_copy(update={"https_port": 11499}))
    http = on.model_copy(update={"users_auth": on.users_auth.model_copy(update={"allow_http_login": True})})
    S._sign_in_way(req, http, off)
    S._sign_in_way(req, cfg.model_copy(update={"secrets": on.secrets}), off)      # users are off


@pytest.mark.parametrize("scheme, ok", [("http", True), ("https", False)])
def test_the_listener_may_go_when_the_proxy_does_not_use_it(env, scheme, ok):  # noqa: F811
    from foundry_router import proxy_trust as P, secrets_api as S
    from types import SimpleNamespace as N
    _set(env)
    cfg = env["svc"].config_store.config
    on = cfg.model_copy(update={
        "secrets": cfg.secrets.model_copy(update={"https_enabled": True}),
        "users_auth": cfg.users_auth.model_copy(update={"enabled": True, "allow_http_login": False})})
    scope = {"type": "http", "scheme": scheme, "client": (PROXY, 1),
             "headers": [(k.lower().encode(), v.encode()) for k, v in FWD.items()]}
    P.ProxyTrustMiddleware.apply(scope, P.networks(on), on)
    off = on.secrets.model_copy(update={"https_enabled": False})
    if ok:
        S._sign_in_way(N(scope=scope, app=env["app"]), on, off)
    else:
        with pytest.raises(S.SecretStoreError, match="nobody could sign in"):
            S._sign_in_way(N(scope=scope, app=env["app"]), on, off)


# --------------------------------------------------- 4. Windows' own request before the client gives up

def test_the_client_lets_windows_fetch_the_authority_first(router, monkeypatch):  # noqa: F811
    from foundry_client import workstation as W
    asked = []
    monkeypatch.setattr(W._plat, "is_windows", lambda: True)

    def fetched(url):
        asked.append(url)
        router.use("trusted")                       # now Windows has the authority
    monkeypatch.setattr(W, "_windows_roots", fetched)
    router.use("not trusted")
    c = W._connect(router.url)
    c.request("GET", "/health")
    assert c.getresponse().status == 200 and asked == [router.url]
    c.close()
    asked.clear()
    monkeypatch.setattr(W, "_windows_roots", asked.append)
    sha = router.use("not trusted")
    router.web.seen.clear()
    with pytest.raises(W.NotTrusted):
        W._connect(router.url)
    assert asked == [router.url] and not router.web.seen
    W._connect(router.url, colons(sha)).close()     # a fingerprint never asks Windows
    assert len(asked) == 1


def test_that_request_carries_nothing_and_runs_on_windows_only(monkeypatch):
    from foundry_client import workstation as W
    runs = []
    monkeypatch.setattr(W.subprocess, "run", lambda a, **k: runs.append((a, k)))
    monkeypatch.setattr(W._plat, "is_windows", lambda: False)
    W._windows_roots("https://foundry.example.com")
    assert not runs
    monkeypatch.setattr(W._plat, "is_windows", lambda: True)
    odd = "https://foundry.example.com';calc;'"
    W._windows_roots(odd)
    (args, kw), = runs
    assert odd not in " ".join(args) and kw["env"]["FOUNDRY_URL_TO_ASK"] == odd + "/health"
    assert "-MaximumRedirection 0" in args[-1] and kw["timeout"] <= 30

    def broken(*a, **k):
        raise OSError("no PowerShell")
    monkeypatch.setattr(W.subprocess, "run", broken)
    W._windows_roots("https://foundry.example.com")          # never an error of its own


# --------------------------------------------------------------- 5. a git server's closed port

def test_a_git_servers_own_way_says_when_the_port_is_off(env):  # noqa: F811
    from foundry_router import proxy_trust as P
    page = _from(env, PROXY, {**H, **FWD})

    def note(c, name):
        return c.post("/admin/api/git-servers", json={"name": name}, headers=H).json()["install"].get("router_note")
    assert "HTTPS listener" in note(env["c"], "git-1") and "DNS name" not in note(env["c"], "git-1b")
    _set(env)                                                # plain http stays allowed
    assert note(env["c"], "git-2") == P.OWN_OFF == note(page, "git-3")
    env["svc"].config_store.save(lambda raw: raw["secrets"].update(https_enabled=True))
    assert note(env["c"], "git-4") is None and note(page, "git-5") == P.OWN_NOTE


# ------------------------------------------------------------------- 6. moving a pinned workstation

OLD_H, OLD_S, NEW = "http://192.0.2.1:11435", "https://192.0.2.1:11436", "https://foundry.example.com"


def _workstation(tmp_path):
    from foundry_client import config
    game, prof = tmp_path / "game", tmp_path / "prof" / "game1"
    game.mkdir()
    prof.mkdir(parents=True)
    cfg = config.load(tmp_path / "client.toml")
    cfg["client"].update(backend_url=OLD_H, router_https=OLD_S, router_fingerprint="ab" * 32)
    cfg["workspace"].update({"project": "game1", "game": str(game), "profiles": str(tmp_path / "prof"), "projects": {
        "game1": {"game": str(game), "kilo_config": str(game / "kilo.jsonc")}}})
    config.save(cfg, tmp_path / "client.toml")
    (prof / "project.toml").write_text(f'# mine\n[foundry]\nurl = "{OLD_H}"\n[x]\nother = "{OLD_H}9"\n',
                                       encoding="utf-8")
    (game / "kilo.jsonc").write_text('{ // mine\r\n "baseURL": "%s/v1", "b": "%s/v1" }\r\n' % (OLD_H, OLD_S),
                                     encoding="utf-8", newline="")
    (game / "opencode.jsonc").write_text('{"baseURL": "http://192.0.2.77:11435/v1"}', encoding="utf-8")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "foundry-media-game1.json").write_text(json.dumps({"foundry_url": OLD_H}))
    return game, prof


def test_a_workstation_moves_to_the_dns_name(tmp_path):
    from foundry_client import config, workstation as W
    game, prof = _workstation(tmp_path)
    with pytest.raises(ValueError):
        W.move_router("http://foundry.example.com", str(tmp_path), tmp_path / "client.toml")
    r = W.move_router(NEW + "/", str(tmp_path), tmp_path / "client.toml")
    cl = config.load(tmp_path / "client.toml")["client"]
    assert (cl["backend_url"], cl["router_https"], cl["router_fingerprint"]) == (NEW, "", "")
    assert (prof / "project.toml").read_text(encoding="utf-8") == \
        f'# mine\n[foundry]\nurl = "{NEW}"\n[x]\nother = "{OLD_H}9"\n'
    assert (game / "kilo.jsonc").read_bytes().decode() == \
        '{ // mine\r\n "baseURL": "%s/v1", "b": "%s/v1" }\r\n' % (NEW, NEW)
    assert NEW in (tmp_path / "config" / "foundry-media-game1.json").read_text()
    assert len(r["changed"]) == 4 and [Path(p).name for p in r["left"]] == ["opencode.jsonc"]
    again = W.move_router(NEW, str(tmp_path), tmp_path / "client.toml")
    assert again["changed"] == [] and len(again["left"]) == 1


def test_the_move_from_the_routers_own_pc_and_what_it_lists(tmp_path):
    """The usual address of a router on the same PC is the client's default, so the installer's
    apply step replaces it first: the installer names it (--old)."""
    from foundry_client import config, workstation as W
    here = "http://127.0.0.1:11435"
    game, prof = _workstation(tmp_path)
    cfg = config.load(tmp_path / "client.toml")
    cfg["client"].update(backend_url=NEW, router_https="", router_fingerprint="")
    config.save(cfg, tmp_path / "client.toml")
    (prof / "project.toml").write_text(f'[client]\nurl = "http://127.0.0.1:4096"\n[foundry]\nurl = "{here}"\n',
                                       encoding="utf-8")
    both = '{"provider": {"foundry": {"options": {"baseURL": "%s/v1"}}}, "x": "https://192.0.2.77:11436/mcp"}'
    (game / "kilo.jsonc").write_text(both % here, encoding="utf-8")
    # no router address in it, and a program of another kind on this PC
    (game / "opencode.jsonc").write_text('{"$schema": "https://opencode.ai/config.json", '
                                         '"a": "http://127.0.0.1:1234/v1"}', encoding="utf-8")
    media = tmp_path / "config" / "foundry-media-game1.json"
    media.write_text(json.dumps({"foundry_url": "https://other.example.com"}))
    r = W.move_router(NEW, str(tmp_path), tmp_path / "client.toml", [here, "", NEW])
    assert (prof / "project.toml").read_text(encoding="utf-8") == \
        f'[client]\nurl = "http://127.0.0.1:4096"\n[foundry]\nurl = "{NEW}"\n'
    assert (game / "kilo.jsonc").read_text(encoding="utf-8") == both % NEW
    assert [Path(p).name for p in r["changed"]] == ["project.toml", "kilo.jsonc"]
    assert [Path(p).name for p in r["left"]] == ["kilo.jsonc", "foundry-media-game1.json"]


@pytest.mark.parametrize("path", [WS, WP, SH, SP])
def test_fingerprint_none_asks_nothing(tmp_path, router, path, monkeypatch):  # noqa: F811
    """none = the normal check decides: a certificate that fails it stops the run, though somebody
    would say yes."""
    from tests.test_trusted_cert_v379 import run
    monkeypatch.setenv("NO_PIN", "1")
    router.use("not trusted")
    r = run(tmp_path, router, path, answer="y")
    assert r.returncode == 1 and "none" in r.text and "?" not in r.text and not router.sent(), r.text


def test_every_installer_passes_none_on():
    for p in (WS, SH):
        t = (ROOT / p).read_text(encoding="utf-8")
        assert re.search(r'"\$FINGERPRINT" = none \][^\n]*\n?[^\n]*NO_PIN=1', t) and "export NO_PIN" in t, p
    t = (ROOT / "install/git-server.sh").read_text(encoding="utf-8")      # stops before its question
    i = t.index('! router_trusted "$ROUTER"; then')
    assert t.index('[ "$no_pin" = 0 ] || die', i) < t.index("router certificate SHA-256", i)
    for p in (WP, SP):
        t = (ROOT / p).read_text(encoding="utf-8")
        assert '$env:NO_PIN = $(if ($noPin)' in t and "Env:NO_PIN" in t and '$noPin = $Fingerprint -eq "none"' in t, p


@needs_bash
def test_workstation_sh_moves_only_when_told_to(host, router):  # noqa: F811
    """--fingerprint none: the stored one is forgotten and the machine's files follow the address."""
    host.answer("workstation", host.doc("github", "local"))
    game = host.root / "game" / "game1"
    game.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(game)], check=True)

    def go(*more, **kw):
        host.tls.seen.clear()
        return host.sh(WS, "--root", host.posix(host.root), "--skip-tools", "--no-studio", "--no-start",
                       *more, **host.env, **kw)

    def moved(r):
        return [ln for ln in r.log.splitlines() if "[move-router]" in ln and " fpy " in ln]
    r = go("--router", host.tls.url, "--code-stdin", code="FNDR-1").ok()
    assert not moved(r)
    host.put(host.stub / "enrolled", json.dumps({
        "enrolled": True, "projects": ["game1"], "backend_url": "http://192.0.2.1:11435",
        "router_https": "https://192.0.2.1:11436", "router_fingerprint": "ab" * 32}))
    assert not moved(go("--repair", "--router", host.tls.url).ok())
    r = go("--repair", "--router", host.tls.url, "--fingerprint", "none").ok()
    assert len(moved(r)) == 1 and f"[{host.tls.url}]" in moved(r)[0]
    assert "[--old] [http://192.0.2.1:11435]" in moved(r)[0]
    assert "other.jsonc" in r.text                        # what it could not change is named
    # only with an https address of its own, and nothing is sent before that is clear
    for args in (["--repair"], ["--repair", "--router", "http://192.0.2.1:11435"]):
        r = go(*args, "--fingerprint", "none")
        assert r.rc == 1 and "--router https://" in r.text and not moved(r) and not host.tls.seen


def test_both_workstation_installers_move_the_same_way():
    ps = (ROOT / WP).read_text(encoding="utf-8")
    assert "-m foundry_client workstation move-router --router $Router --root $Root @oldArgs" in ps
    assert '-Router https://' in ps and '$Fingerprint -eq "none"' in ps


# ------------------------------------------------------ 7. every connection is checked, not the first

@pytest.mark.parametrize("path", ["contrib/studio-slot/proxmox/slot-keys.py", "install/slot-keys-win.py"])
def test_a_second_connection_is_checked_too(router, path):  # noqa: F811
    """The server closes after each answer, so the second call connects again."""
    m = module(path)
    sha = router.use("not trusted")
    c = m.connect(router.url, colons(sha))
    assert m.call(c, "GET", "/health", KEY)[0] == 200
    assert m.call(c, "GET", "/health", KEY)[0] == 200
    router.web.seen.clear()
    router.use("wrong name")                               # another certificate
    with pytest.raises(OSError, match="does not match"):
        m.call(c, "GET", "/health", KEY)
    assert not router.web.seen


def test_the_clients_own_connection_too(router):  # noqa: F811
    from foundry_client import workstation as W
    sha = router.use("not trusted")
    c = W._connect(router.url, colons(sha))
    c.request("GET", "/health")
    c.getresponse().read()
    router.web.seen.clear()
    router.use("wrong name")
    with pytest.raises(OSError):
        c.request("GET", "/health")
    assert not router.web.seen


# ---------------------------------------------------------- 8. the junction keeps its fingerprint

@needs_bash
def test_a_junction_keeps_its_fingerprint(tmp_path, router):  # noqa: F811
    router.web.files["/v1/foundry/enroll"] = (200, json.dumps({**SLOT, "slot": "studio-main"}).encode())
    posix = tmp_path.as_posix()
    t = (ROOT / JUNC).read_text(encoding="utf-8")
    t = re.sub(r"^ROOT=.*$", f'ROOT="{posix}/srv"', t, count=1, flags=re.M)
    t = t.replace('"$ROOT"\npersist_home\n', '"$ROOT"\n', 1)     # the image's own accounts
    (tmp_path / "e.sh").write_text(t, encoding="utf-8", newline="\n")
    (tmp_path / "bin").mkdir()
    # the files belong to the image's uid 1000: not here
    py = tmp_path / "bin" / "python3"
    stand_in(py, f"""#!/bin/bash
exec "{Path(sys.executable).as_posix()}" -c 'import os, sys
os.chown = lambda *a: None
exec(compile(sys.stdin.buffer.read().decode("utf-8"), "enrol", "exec"))'
""")
    kept = tmp_path / "srv" / "studio-main" / "fingerprint.txt"

    def go(*args):
        router.web.seen.clear()
        r = subprocess.run([BASH, "-c", 'PATH="$1:$PATH"; shift; exec bash "$@"', "x",
                            _msys(tmp_path / "bin"), f"{posix}/e.sh", "studio-enrol", "--router",
                            router.url, "--code-stdin", *args], input=CODE.encode() + b"\n",
                           capture_output=True, timeout=60)
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")
    pin = colons(router.use("not trusted"))
    rc, out = go("--fingerprint", pin)
    assert rc == 0 and kept.read_text().strip() == pin, out
    rc, out = go()                                         # a new enrolment that names none
    assert rc == 0 and kept.read_text().strip() == pin, out
    router.use("trusted")
    rc, out = go()
    assert rc == 1 and not router.web.seen and "--fingerprint none" in out
    assert kept.read_text().strip() == pin
    rc, out = go("--fingerprint", "none")
    assert rc == 0 and kept.read_text().strip() == "", out


def _msys(p: Path) -> str:
    s = p.as_posix()
    return f"/{s[0].lower()}{s[2:]}" if s[1:2] == ":" else s
