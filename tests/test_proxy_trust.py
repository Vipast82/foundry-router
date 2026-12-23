"""A trusted reverse proxy (proxy_trust.py; Access → Secrets → Transport): requests that reach the
router through it count as https and carry their client's own address. The same headers from
anybody else change nothing, and with nothing set the router is as it was."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from foundry_router import git_servers as G
from foundry_router import proxy_trust as P
from foundry_router import users as U
from tests import test_users_v315 as T
from tests.test_users_v315 import CHAT, H, KEY, PW, Peer, _on

ROOT = pathlib.Path(__file__).resolve().parents[1]
PASS = "correct horse battery staple"
PROXY = "192.168.0.9"                 # on the home network, so its own address would be let in
CLIENT = "192.168.0.77"
PUBLIC = "https://foundry.example.com"
HOST = {"Host": "foundry.example.com"}
FWD = {**HOST, "X-Forwarded-Proto": "https", "X-Forwarded-For": CLIENT}
SETTINGS = "/admin/api/secrets/settings"


def _admin(env):
    return T._admin(env, "ann")


def _login(c, name="ann", pw=PW):
    return T._login(c, name, pw)


@pytest.fixture(autouse=True)
def _no_docker(monkeypatch):
    monkeypatch.setattr(P, "_GATEWAYS", ((), ()))
    monkeypatch.setattr(P, "_NETS", {})


@pytest.fixture()
def env(app):
    from foundry_router.client_keys import hash_key
    svc = app.state.services
    svc.config_store.save(lambda raw: raw.update(clients=[
        {"name": "ops", "key_hash": hash_key(KEY), "scopes": ["admin"]},
        {"name": "chat", "key_hash": hash_key(CHAT), "scopes": ["inference"]}]))
    with TestClient(Peer(app), base_url="https://testserver") as c:
        yield {"c": c, "app": app, "svc": svc}


def _set(env, proxies=PROXY, public=PUBLIC):
    r = env["c"].post(SETTINGS, json={"trusted_proxies": proxies, "public_url": public}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def _from(env, addr, headers=None, **kw):
    """A caller whose socket address is `addr`, over plain http, with these headers."""
    return TestClient(Peer(env["app"], addr), base_url="http://testserver",
                      headers=headers or {}, **kw)


def _https_only(env, **kw):
    env["svc"].config_store.save(lambda raw: raw.setdefault("secrets", {}).update(
        allow_http=False, https_enabled=True, **kw))


# ------------------------------------------------------------------------------ settings

def test_the_settings_save_and_come_back(env):
    c = env["c"]
    s = c.get("/admin/api/secrets", headers=H).json()
    assert s["settings"]["trusted_proxies"] == [] and s["settings"]["public_url"] == ""
    _set(env, "192.0.2.10, 2001:db8:1::/64", "https://Foundry.example.com:443/")
    s = c.get("/admin/api/secrets", headers=H).json()["settings"]
    assert s["trusted_proxies"] == ["192.0.2.10", "2001:db8:1::/64"] and s["public_url"] == PUBLIC
    raw = env["svc"].config_store.path.read_text(encoding="utf-8")
    assert "192.0.2.10" in raw and PUBLIC in raw                     # survives a restart
    from foundry_router.config import AppConfig, SecretsConfig
    assert AppConfig(secrets=s).secrets.trusted_proxies == ["192.0.2.10", "2001:db8:1::/64"]
    ev = env["svc"].db.query("SELECT message FROM event_log WHERE source='secrets'")
    assert any("trusted proxy set to 192.0.2.10" in e["message"] for e in ev)
    # another setting saved alone leaves both; empty takes both away
    assert c.post(SETTINGS, json={"pull_log_days": 9}, headers=H).status_code == 200
    assert env["svc"].config_store.config.secrets.public_url == PUBLIC
    _set(env, [], "")
    now = env["svc"].config_store.config.secrets
    assert now == SecretsConfig(pull_log_days=9)


def test_only_an_admin_saves_them(env):
    _admin(env)
    _on(env, allow_http_login=True)
    for h in ({}, {"Authorization": "Bearer " + CHAT}):
        assert env["c"].post(SETTINGS, json={"trusted_proxies": PROXY},
                             headers=h).status_code in (401, 403)
    assert env["svc"].config_store.config.secrets.trusted_proxies == []


@pytest.mark.parametrize("bad", [
    "0.0.0.0/0", "::/0", "10.0.0.0/8", "192.0.2.0/23", "2001:db8::/63", "::ffff:0:0/96",
    "0.0.0.0", "::", "255.255.255.255", "224.0.0.1", "127.0.0.0/24", "proxy.example.com",
    "192.0.2.10:443", "192.0.2.10/24", "192.0.2.300", "fe80::1%eth0", "*", 7, [7], {"a": 1},
    ["192.0.2.10", "0.0.0.0/0"], [f"192.0.2.{i}" for i in range(1, 11)]])
def test_broad_ranges_names_and_malformed_proxies_are_refused(env, bad):
    r = env["c"].post(SETTINGS, json={"trusted_proxies": bad}, headers=H)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_setting", r.text
    assert env["svc"].config_store.config.secrets.trusted_proxies == []


def test_a_narrow_network_is_taken_and_the_messages_say_what_to_write(env):
    assert P.parse_proxies("192.0.2.0/24") == ["192.0.2.0/24"]
    assert P.parse_proxies(["::ffff:192.0.2.10", "192.0.2.10/32"]) == ["192.0.2.10"]
    assert P.parse_proxies("127.0.0.1 ::1") == ["127.0.0.1", "::1"]
    for bad, says in (("10.0.0.0/8", "too wide"), ("proxy.lan", "no host name"),
                      ("192.0.2.10/24", "192.0.2.0/24")):
        r = env["c"].post(SETTINGS, json={"trusted_proxies": bad}, headers=H)
        assert says in r.json()["error"]["message"]


@pytest.mark.parametrize("bad", [
    "http://foundry.example.com", "foundry.example.com", "https://foundry.example.com/ui",
    "https://u:p@foundry.example.com", "https://foundry.example.com?x=1",
    "https://foundry.example.com#x", "https://foundry.example.com?", "https://", "https://a b",
    "https://foundry.example.com:0", "https://foundry.example.com:99999", "https://a;id",
    "https://$(id).example.com", 5, ["https://foundry.example.com"]])
def test_a_public_address_that_is_not_a_bare_https_origin_is_refused(env, bad):
    r = env["c"].post(SETTINGS, json={"public_url": bad}, headers=H)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_setting", r.text
    assert env["svc"].config_store.config.secrets.public_url == ""


def test_a_hand_edited_config_never_trusts_what_the_page_refuses(env):
    from foundry_router.config import SecretsConfig
    s = SecretsConfig(trusted_proxies=["0.0.0.0/0", "192.0.2.10", 5], public_url="http://x")
    assert s.trusted_proxies == ["192.0.2.10"] and s.public_url == ""
    assert SecretsConfig(trusted_proxies=None, public_url=None) == SecretsConfig()


def test_dockers_gateway_is_never_a_trusted_proxy(env, monkeypatch):
    monkeypatch.setattr(P, "_GATEWAYS", None)
    monkeypatch.setattr(P, "_in_docker_network", lambda: True)
    monkeypatch.setattr(P, "_driver", lambda link: "veth")
    monkeypatch.setattr(P, "_read", lambda p: {
        # eth0: default via 172.18.0.1, and the network 172.18.0.0/16 itself
        "/proc/net/route": "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                           "eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\n"
                           "eth0\t000012AC\t00000000\t0001\t0\t0\t0\t0000FFFF\n"}.get(p, ""))
    assert P.docker_gateways() == ("172.18.0.1",)
    for v in ("172.18.0.1", "172.18.0.0/24", "::ffff:172.18.0.1"):
        r = env["c"].post(SETTINGS, json={"trusted_proxies": v}, headers=H)
        assert r.status_code == 400 and "trust everybody" in r.json()["error"]["message"]
    assert env["c"].post(SETTINGS, json={"trusted_proxies": "172.18.0.5"},
                         headers=H).status_code == 200
    # a proxy that saw the caller as this gateway names nobody
    assert P.resolve({"client": ("172.18.0.5", 1), "headers": [
        (b"x-forwarded-for", b"203.0.113.7, 172.18.0.1")]}, P.networks(
            env["svc"].config_store.config))["client"] == ""
    # a config edited by hand: left out when requests are read, too
    env["svc"].config_store.save(lambda raw: raw["secrets"].update(trusted_proxies=["172.18.0.1"]))
    assert P.networks(env["svc"].config_store.config) == []
    px = _from(env, "172.18.0.1", H).get("/admin/api/secrets").json()
    assert px["transport"] == "http" and px["proxy"]["socket_is_gateway"] is True
    assert px["proxy"]["docker_gateways"] == ["172.18.0.1"]
    assert _from(env, "172.18.0.1", {**H, **FWD}).get(
        "/admin/api/secrets").json()["transport"] == "http"


def test_outside_a_container_there_is_no_gateway(monkeypatch):
    monkeypatch.setattr(P, "_GATEWAYS", None)
    monkeypatch.setattr(P, "_in_docker_network", lambda: False)
    assert P.docker_gateways() == ()


def test_the_page_is_told_the_socket_address(env):
    px = _from(env, PROXY, {**H, **FWD}).get("/admin/api/secrets").json()["proxy"]
    assert px["socket_address"] == PROXY == px["client_address"]
    assert px["forwarded"] is True and px["via"] is False
    _set(env)
    d = _from(env, PROXY, {**H, **FWD}).get("/admin/api/secrets").json()
    assert d["proxy"]["socket_address"] == PROXY and d["proxy"]["client_address"] == CLIENT
    assert d["proxy"]["via"] is True and d["transport"] == "https"


# ------------------------------------------------------------------------------ https

def test_signing_in_through_the_proxy(env):
    _admin(env)
    _on(env, allow_http_login=True)
    env["c"].post("/admin/api/config/users_auth", json={"allow_http_login": False}, headers=H)
    # nothing set: the headers of a proxy change nothing
    r = _login(_from(env, PROXY, FWD))
    assert r.status_code == 403 and r.json()["error"]["code"] == "https_only"
    assert r.json()["error"]["https_url"] == "https://foundry.example.com:11436/ui/login"
    _set(env)
    c = _from(env, PROXY, FWD)
    r = _login(c)
    assert r.status_code == 200, r.text
    sent = r.headers.get_list("set-cookie")
    assert any(x.startswith("__Host-fr_ui=") and "Secure" in x for x in sent)
    assert any(x.startswith("__Host-fr_csrf=") and "Secure" in x for x in sent)
    ses = [s for s in U.store(env["app"]).sessions()]
    assert ses[0]["addr"] == CLIENT
    # the session works on every surface that reads the cookie, writes included
    jar = "; ".join(x.split(";")[0] for x in sent if x.startswith("__Host-"))
    csrf = re.search(r"__Host-fr_csrf=([^;]+)", jar).group(1)
    c = _from(env, PROXY, {**FWD, "Cookie": jar, "Origin": PUBLIC})
    assert c.get("/auth/session").json()["user"] == "ann"
    assert c.get("/admin/api/users").status_code == 200
    assert c.get("/control/api/session").json()["actor"] == "user:ann"
    w = c.post("/admin/api/users", json={"name": "son", "role": "user", "password": PW},
               headers={"X-Foundry-CSRF": csrf})
    assert w.status_code == 200, w.text
    assert c.post("/auth/me/password", json={"current": PW, "new": PW + "-new"},
                  headers={"X-Foundry-CSRF": csrf}).status_code == 200
    # the same cookie and headers from another address: plain http, as before
    o = _from(env, "192.168.0.50", {**FWD, "Cookie": jar})
    assert o.get("/auth/session").status_code == 401
    r = _login(_from(env, "192.168.0.50", FWD))
    assert r.status_code == 403 and r.json()["error"]["code"] == "https_only"
    assert r.json()["error"]["https_url"] == PUBLIC + "/ui/login"
    # and the router's own https port goes on working beside it
    assert _login(env["c"], pw=PW + "-new").status_code == 200


def test_signing_out_through_the_proxy_ends_the_session(env):
    _admin(env)
    _on(env, allow_http_login=True)
    _set(env)
    r = _login(_from(env, PROXY, FWD))
    jar = "; ".join(x.split(";")[0] for x in r.headers.get_list("set-cookie")
                    if x.startswith("__Host-"))
    csrf = r.json()["csrf"]
    c = _from(env, PROXY, {**FWD, "Cookie": jar, "Origin": PUBLIC, "X-Foundry-CSRF": csrf})
    assert c.post("/control/api/logout").status_code == 200
    assert c.get("/auth/session").status_code == 401


def test_secrets_through_the_proxy_and_not_from_anybody_else(env):
    c = env["c"]
    _https_only(env)
    assert c.post("/admin/api/secrets/init", json={"passphrase": PASS},
                  headers=H).status_code == 200                      # over the own https port
    put = "/admin/api/secrets/shared/A_TOKEN"
    body = {"value": "x" * 20}
    key = c.post("/admin/api/setup/clients", json={"name": "s1", "scopes": ["secrets"]},
                 headers=H).json()["key"]
    pull = {"Authorization": f"Bearer {key}"}
    # not set: refused, whoever sends the headers
    assert _from(env, PROXY, {**H, **FWD}).put(put, json=body).json()["error"]["code"] \
        == "https_only"
    _set(env)
    assert _from(env, PROXY, {**H, **FWD}).put(put, json=body).status_code == 200
    r = _from(env, PROXY, {**pull, **FWD}).get("/v1/foundry/secrets/bundle")
    assert r.status_code == 200 and r.json()["secrets"][0]["value"] == "x" * 20
    pulls = c.get("/admin/api/secrets/pulls", headers=H).json()["pulls"]
    assert pulls[0]["addr"] == CLIENT
    for addr, h in (("192.168.0.50", FWD),                          # another machine
                    (PROXY, HOST),                                   # the proxy says nothing
                    (PROXY, {**FWD, "X-Forwarded-Proto": "http"}),   # a browser on plain http
                    (PROXY, {**FWD, "X-Forwarded-Proto": "https, http"}),
                    (PROXY, {**FWD, "X-Forwarded-Proto": "http, https"}),
                    (PROXY, {**FWD, "X-Forwarded-Proto": "javascript"}),
                    (PROXY, {**HOST, "Forwarded": "proto=https;for=" + CLIENT})):
        r = _from(env, addr, {**pull, **h}).get("/v1/foundry/secrets/bundle")
        assert r.status_code == 403 and r.json()["error"]["code"] == "https_only", (addr, h)
        assert "HTTPS port 11436" in r.json()["error"]["message"]      # a machine: never the name
        assert PUBLIC not in r.json()["error"]["message"]
        r = _from(env, addr, {**H, **h}).put(put, json=body)
        assert r.status_code == 403 and PUBLIC in r.json()["error"]["message"], (addr, h)
    for good in ("https", "HTTPS", "https, https", "wss"):
        assert _from(env, PROXY, {**pull, **FWD, "X-Forwarded-Proto": good}).get(
            "/v1/foundry/secrets/bundle").status_code == 200, good


def test_keys_are_handed_out_through_the_proxy(env):
    from tests.test_machines import _add, _deployed
    _deployed(env["app"])
    _https_only(env)
    admin = _from(env, PROXY, {**H, **FWD})
    code = _add(admin).json()["code"]
    r = _from(env, PROXY, FWD).post("/v1/foundry/enroll", json={"code": code})
    assert r.status_code == 403 and r.json()["error"]["code"] == "https_only"
    assert "use the HTTPS port 11436" in r.json()["error"]["message"]
    _set(env)
    r = _from(env, "192.168.0.50", FWD).post("/v1/foundry/enroll", json={"code": code})
    assert r.status_code == 403 and r.json()["error"]["code"] == "https_only"
    r = _from(env, PROXY, FWD).post("/v1/foundry/enroll", json={"code": code, "hostname": "s2"})
    assert r.status_code == 200 and r.json()["key"].startswith("fnd_"), r.text
    m = next(x for x in admin.get("/admin/api/machines").json()["machines"]
             if x["name"] == "slot-2")
    assert m["enrolled_addr"] == CLIENT                              # not the proxy's


def test_a_git_server_enrols_through_the_proxy(env, monkeypatch):
    from tests.test_git_servers_v332 import _body
    monkeypatch.setattr(G, "probe", lambda *a: {"forgejo": "13.0.1", "admin": "ann"})
    c = env["c"]
    assert c.post("/admin/api/secrets/init", json={"passphrase": PASS}, headers=H).status_code == 200
    _https_only(env)
    code = c.post("/admin/api/git-servers", json={"name": "git-lan"}, headers=H).json()["code"]
    _set(env)
    r = _from(env, "192.168.0.50", FWD).post(G.ENROLL_PATH, json=_body(code))
    assert r.status_code == 403 and r.json()["error"]["code"] == "https_only"
    r = _from(env, PROXY, FWD).post(G.ENROLL_PATH, json=_body(code))
    assert r.status_code == 200, r.text
    row = c.get("/admin/api/git-servers", headers=H).json()["servers"][0]
    assert row["enrolled_addr"] == CLIENT


def test_the_release_account_goes_through_the_trusted_proxy_only():
    from starlette.requests import Request

    from foundry_router.release_read import on_tls
    from types import SimpleNamespace as NS
    cfg = NS(secrets=NS(trusted_proxies=[PROXY], public_url=PUBLIC))

    def req(addr, scheme="http", **h):
        s = {"type": "http", "scheme": scheme, "client": (addr, 5), "method": "GET", "path": "/",
             "headers": [(k.replace("_", "-").lower().encode(), v.encode()) for k, v in h.items()]}
        P.ProxyTrustMiddleware.apply(s, P.networks(cfg), cfg)
        return Request(s)
    good = {"X_Forwarded_Proto": "https", "X_Forwarded_For": CLIENT}
    assert on_tls(req(PROXY, **good)) and on_tls(req(PROXY, "https", **good))
    assert on_tls(req("192.168.0.50", "https"))
    assert not on_tls(req("192.168.0.50", **good))
    assert not on_tls(req("192.168.0.50", "https", **good))          # an unknown proxy between
    assert not on_tls(req(PROXY, "https", X_Forwarded_For=CLIENT))   # it does not say https
    assert not on_tls(req(PROXY, X_Forwarded_Proto="http"))
    assert not on_tls(None)
    for h in ({"X_Forwarded_Proto": "https"}, {"X_Forwarded_Host": "a"}):   # taken out, still seen
        assert not on_tls(req("192.168.0.50", "https", **h))


# ------------------------------------------------------------------------------ the client address

NETS = [__import__("ipaddress").ip_network(x) for x in ("192.0.2.10", "192.0.2.11", "2001:db8::/64")]


def _client_of(*xff, peer="192.0.2.10", more=()):
    got = P.resolve({"client": (peer, 1), "headers": [(b"X-Forwarded-For", x.encode("latin-1"))
                                                      for x in xff] + list(more)}, NETS)
    return got and got["client"]


@pytest.mark.parametrize("xff,want", [
    (("203.0.113.7",), "203.0.113.7"),
    (("192.168.0.5, 203.0.113.7",), "203.0.113.7"),          # the caller's own word is left of it
    (("192.168.0.5", "203.0.113.7"), "203.0.113.7"),         # two headers are one list
    (("203.0.113.7", "192.0.2.11"), "203.0.113.7"),          # a second trusted proxy is passed over
    (("203.0.113.7, 192.0.2.11, 2001:db8::9",), "203.0.113.7"),
    (("203.0.113.7:5123",), "203.0.113.7"),
    (("[2001:db8:9::7]:5123",), "2001:db8:9::7"),
    (("2001:db8:9::7",), "2001:db8:9::7"),
    (("[2001:db8:9::7]",), "2001:db8:9::7"),
    (("::ffff:203.0.113.7",), "203.0.113.7"),
    (("203.0.113.7, ::ffff:192.0.2.11",), "203.0.113.7"),
    (("203.0.113.7,",), "203.0.113.7"),
    # nothing to go by: an entry that cannot be read never makes the one left of it true
    (("192.168.0.5, unknown",), ""), (("192.168.0.5, proxy.lan",), ""),
    (("192.168.0.5, 203.0.113.7:x",), ""), (("192.168.0.5, [::1",), ""),
    (("192.168.0.5, 127.0.0.1",), ""), (("127.0.0.1",), ""), (("::1",), ""),
    (("::ffff:127.0.0.1",), ""), (("0.0.0.0",), ""), (("\xff\xfe",), ""),
    (("192.0.2.11",), ""), (("",), ""), ((" , ",), "")])
def test_the_client_is_the_last_entry_that_is_not_a_trusted_proxy(xff, want):
    assert _client_of(*xff) == want


def test_who_is_a_trusted_proxy():
    assert _client_of("203.0.113.7", peer="::ffff:192.0.2.10") == "203.0.113.7"
    assert _client_of("203.0.113.7", peer="2001:db8::5") == "203.0.113.7"
    for other in ("192.0.2.12", "127.0.0.1", "testclient", "", "2001:db8:1::5"):
        assert _client_of("203.0.113.7", peer=other) is None, other
    # a program on the proxy's machine that calls by itself: no forwarding header, as before
    assert P.resolve({"client": ("192.0.2.10", 1), "headers": [(b"host", b"x")]}, NETS) is None
    assert _client_of(more=[(b"x-forwarded-proto", b"https")]) == ""


def test_websockets_get_wss():
    from types import SimpleNamespace as NS
    cfg = NS(secrets=NS(trusted_proxies=[PROXY], public_url=""))
    for said, want in (("https", "wss"), ("wss", "wss"), ("http", "ws")):
        s = {"type": "websocket", "scheme": "ws", "client": (PROXY, 5),
             "headers": [(b"x-forwarded-proto", said.encode())]}
        P.ProxyTrustMiddleware.apply(s, P.networks(cfg), cfg)
        assert s["scheme"] == want and P.is_https(s) is (want == "wss")


def test_the_allow_list_sees_the_client_behind_the_proxy(env):
    _admin(env)
    _on(env, allow_http_login=True)
    _set(env)

    def health(addr, **h):
        return _from(env, addr, {**HOST, **h}).get("/health")
    assert health(PROXY, **{"X-Forwarded-For": CLIENT}).status_code == 200
    r = health(PROXY, **{"X-Forwarded-For": "203.0.113.7"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "address_not_allowed"
    # a home address the caller wrote itself, left of its own
    assert health(PROXY, **{"X-Forwarded-For": f"{CLIENT}, 203.0.113.7"}).status_code == 403
    # the proxy does not say for whom: its own home address lets nobody in
    for h in ({"X-Forwarded-Proto": "https"}, {"X-Forwarded-For": "127.0.0.1"},
              {"X-Forwarded-For": f"{CLIENT}, unknown"}, {"X-Real-IP": CLIENT}):
        r = health(PROXY, **h)
        assert r.status_code == 403 and "did not say" in r.json()["error"]["message"], h
    # from anybody else the header is not believed, in either direction
    assert health("8.8.8.8", **{"X-Forwarded-For": CLIENT}).status_code == 403
    assert health("192.168.0.50", **{"X-Forwarded-For": "203.0.113.7"}).status_code == 200


def test_a_proxy_on_this_machine_lends_nobody_its_loopback(env):
    from starlette.requests import Request

    from foundry_router.slot_pool import _key_transport_ok, transport_facts
    from types import SimpleNamespace as NS
    _admin(env)
    _on(env, allow_http_login=True)
    _set(env, "127.0.0.1")
    assert _from(env, "127.0.0.1", {**HOST, "X-Forwarded-For": "203.0.113.7"}).get(
        "/health").status_code == 403
    assert _from(env, "127.0.0.1", {**HOST, "X-Forwarded-Proto": "https"}).get(
        "/health").status_code == 403
    assert _from(env, "127.0.0.1").get("/health").status_code == 200   # a program on this machine
    _https_only(env)
    cfg = env["svc"].config_store.config

    def facts(**h):
        s = {"type": "http", "scheme": "http", "client": ("127.0.0.1", 5), "method": "GET",
             "path": "/", "app": env["app"],
             "headers": [(k.replace("_", "-").lower().encode(), v.encode()) for k, v in h.items()]}
        P.ProxyTrustMiddleware.apply(s, P.networks(cfg), cfg)
        r = Request(s)
        return transport_facts(r), _key_transport_ok(r)
    assert facts() == ({"scheme": "http", "loopback": True}, True)
    assert facts(X_Forwarded_For=CLIENT) == ({"scheme": "http", "loopback": False}, False)
    assert facts(X_Forwarded_Proto="http") == ({"scheme": "http", "loopback": False}, False)
    assert facts(X_Forwarded_Proto="https", X_Forwarded_For=CLIENT) == \
        ({"scheme": "https", "loopback": False}, True)


def test_wrong_tries_wait_per_client_behind_the_proxy(env):
    _admin(env)
    _on(env, allow_http_login=True)
    _set(env)

    def bad(xff, i, addr=PROXY):
        return _login(_from(env, addr, {**FWD, "X-Forwarded-For": xff}), f"guess{i}",
                      "x" * 12).status_code
    # a new address written in front each time does not start a new count
    assert [bad(f"10.0.0.{i}, 192.168.0.88", i) for i in range(6)] == [401] * 5 + [429]
    assert bad(CLIENT, 9) == 401                                     # another client is not held
    # from an untrusted peer the header moves no count
    assert [bad(f"10.0.1.{i}", 20 + i, "192.168.0.50") for i in range(6)] == [401] * 5 + [429]


def test_the_logs_name_the_client(env):
    svc = env["svc"]

    def seen(addr, xff):
        _from(env, addr, {"Authorization": "Bearer " + CHAT, "X-Forwarded-For": xff}).get(
            "/v1/models")
        from foundry_router.client_keys import activity
        return activity.snapshot()["seen"]["chat"]["addr"]
    assert seen("192.168.0.50", "10.9.9.9, 10.8.8.8") == "10.9.9.9"  # nothing set: as before
    _set(env)
    assert seen(PROXY, f"10.9.9.9, {CLIENT}") == CLIENT
    assert seen("192.168.0.50", "10.9.9.9") == "192.168.0.50"        # not its own word
    assert svc.config_store.config.secrets.trusted_proxies == [PROXY]


def test_an_admin_is_not_locked_out_by_the_setting(env):
    _admin(env)
    _on(env, allow_http_login=True)
    body = {"trusted_proxies": PROXY}
    for xff, says in (("203.0.113.7", "203.0.113.7"), ("unknown", "X-Forwarded-For")):
        r = _from(env, PROXY, {**H, **FWD, "X-Forwarded-For": xff}).post(SETTINGS, json=body)
        assert r.status_code == 409 and says in r.json()["error"]["message"], r.text
    assert _from(env, PROXY, {**H, **FWD}).post(SETTINGS, json=body).status_code == 200


def test_turning_users_on_through_a_proxy_that_names_nobody_is_refused(env):
    _admin(env)
    _set(env)
    r = _from(env, PROXY, {**H, **HOST, "X-Forwarded-Proto": "https"}).post(
        "/admin/api/config/users_auth", json={"enabled": True, "allow_http_login": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "client_unknown"
    r = _from(env, PROXY, {**H, **FWD}).post(
        "/admin/api/config/users_auth", json={"enabled": True, "allow_http_login": True})
    assert r.status_code == 200 and r.json()["settings"]["pinned"] == [CLIENT]
    assert r.json()["settings"]["your_address"] == CLIENT


# ------------------------------------------------------------------------------ origin and host

def test_writes_from_the_public_address_pass_the_origin_check(env):
    from foundry_router.admin_origin import cross_site
    _set(env)
    url, body = "/admin/api/secrets/settings", {"pull_log_days": 30}
    # a proxy that sends its own Host to the router: the page's origin is still the router's
    inner = {**H, "Host": "192.168.0.2:11435", "X-Forwarded-Proto": "https",
             "X-Forwarded-For": CLIENT, "Origin": PUBLIC}
    assert _from(env, PROXY, inner).post(url, json=body).status_code == 200
    for addr, h in ((PROXY, {"Origin": "https://evil.example"}),
                    (PROXY, {"Origin": "http://foundry.example.com"}),
                    (PROXY, {"Origin": "https://foundry.example.com.evil.example"}),
                    (PROXY, {"Sec-Fetch-Site": "cross-site"}), (PROXY, {"Origin": "null"}),
                    ("192.168.0.50", {})):
        r = _from(env, addr, {**inner, **h}).post(url, json=body)
        assert r.status_code == 403 and r.json()["error"]["code"] == "cross_site", (addr, h)
    assert cross_site("POST", {"host": "a", "origin": PUBLIC})       # no public address: as before
    # a Host the caller claims beside its own: believed from the proxy only
    claim = {**inner, "Origin": "https://b.example", "X-Forwarded-Host": "b.example"}
    assert _from(env, "192.168.0.50", claim).post(url, json=body).status_code == 403
    assert _from(env, PROXY, claim).post(url, json=body).status_code == 200
    _set(env, [], "")
    assert _from(env, "192.168.0.50", claim).post(url, json=body).status_code == 200    # as before


def test_the_control_center_takes_the_public_origin(env):
    _admin(env)
    _on(env, allow_http_login=True)
    _set(env)
    inner = {**FWD, "Host": "192.168.0.2:11435", "Origin": PUBLIC}
    r = _from(env, PROXY, inner).post("/control/api/login", json={"key": KEY})
    assert r.status_code == 200, r.text
    ck = r.headers["set-cookie"]
    assert "Secure" in ck
    h = {**inner, "Cookie": ck.split(";")[0], "X-Foundry-CSRF": r.json()["csrf"]}
    assert _from(env, PROXY, {**h, "Origin": "https://evil.example"}).post(
        "/control/api/logout").status_code == 403
    assert _from(env, "192.168.0.50", h).post("/control/api/logout").status_code == 403
    assert _from(env, PROXY, h).post("/control/api/logout").status_code == 200


def test_the_host_name_check_knows_the_public_name(env):
    _admin(env)
    _on(env, allow_http_login=True)
    r = env["c"].post("/admin/api/config/users_auth", json={
        "host_check": True, "host_names": ["testserver"]}, headers=H)
    assert r.status_code == 200, r.text
    c = _from(env, PROXY, FWD)
    assert c.get("/health").status_code == 421
    _set(env)
    assert c.get("/health").status_code == 200
    assert _from(env, PROXY, {**FWD, "Host": "evil.example"}).get("/health").status_code == 421


# ------------------------------------------------------------------------------ nothing set

def test_with_nothing_set_a_request_is_not_touched(env):
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope)
    from foundry_router.config import AppConfig
    import asyncio
    m = P.ProxyTrustMiddleware(inner, AppConfig)
    s = {"type": "http", "scheme": "http", "client": (PROXY, 5),
         "headers": [(k.lower().encode(), v.encode()) for k, v in FWD.items()]}
    before = json.dumps(s, default=str)
    asyncio.run(m(s, None, None))
    assert seen[0] is s and json.dumps(s, default=str) == before
    assert not P.is_https(s) and not P.trusting(s) and P.socket_peer(s) == PROXY


def test_every_check_asks_the_one_function():
    """No code reads the scheme or a forwarding header by itself any more."""
    known = {
        "proxy_trust.py": None,
        "client_auth.py": 3,       # what the log shows beside the socket's address
        "releases.py": 1,          # shown as claimed
        "request_context.py": 2, "admin_origin.py": 1,      # links and Host names
        "control_api.py": 2, "ui/setup_routes.py": 2}
    pat = re.compile(r"scope\.get\(\"scheme\"\)|url\.scheme\b|headers\.get\(\"x-forwarded")
    skip = re.compile(r"_scope\(")
    for f in sorted((ROOT / "foundry_router").rglob("*.py")):
        rel = f.relative_to(ROOT / "foundry_router").as_posix()
        n = sum(1 for ln in f.read_text(encoding="utf-8").splitlines()
                if pat.search(ln) and not skip.search(ln))
        if rel in known and known[rel] is None:
            continue
        assert n <= known.get(rel, 0), f"{rel}: use proxy_trust.is_https"


@pytest.mark.parametrize("users,proxies,want", [
    (False, [], True), (True, [], False), (False, ["192.0.2.10"], False),
    (True, ["192.0.2.10"], False), (False, ["0.0.0.0/0"], True)])
def test_uvicorn_leaves_the_headers_alone_while_a_proxy_is_trusted(app, monkeypatch, users,
                                                                   proxies, want):
    from foundry_router import __main__ as M
    app.state.services.config_store.save(lambda raw: raw.update(
        users_auth={"enabled": users}, secrets={"trusted_proxies": proxies}))
    ran = {}
    monkeypatch.setattr(M, "create_app", lambda: app)
    monkeypatch.setattr(M.uvicorn, "run", lambda a, **kw: ran.update(kw))
    M.run()
    assert ran["proxy_headers"] is want and app.state.proxy_headers is want


def test_until_the_restart_nothing_is_believed(env):
    """A router started before the setting: uvicorn puts a header's address in the socket's place,
    so a machine it listens to could name the proxy's."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    env["app"].state.proxy_headers = True
    out = _set(env)
    assert out["restart_needed"] is True and "Restart the router once" in out["note"]
    _https_only(env)
    served = ProxyHeadersMiddleware(Peer(env["app"], "192.168.0.50"), trusted_hosts="*")
    c = TestClient(served, base_url="http://testserver", headers={
        **H, "X-Forwarded-For": PROXY, "X-Forwarded-Proto": "http"})
    assert c.get("/admin/api/secrets").json()["proxy"]["restart_needed"] is True
    d = _from(env, PROXY, {**H, **FWD}).get("/admin/api/secrets").json()
    assert d["transport"] == "http" and d["proxy"]["via"] is False
    env["app"].state.proxy_headers = False                           # restarted
    assert _from(env, PROXY, {**H, **FWD}).get(
        "/admin/api/secrets").json()["transport"] == "https"
    assert _set(env, "192.0.2.10")["restart_needed"] is False


def test_a_real_server_shows_the_sockets_address_and_the_middleware_reads_it():
    """uvicorn as the router starts it with a trusted proxy (proxy_headers off), over a socket."""
    import socket
    import threading
    import time
    from types import SimpleNamespace as NS

    import httpx
    import uvicorn

    async def echo(scope, receive, send):
        body = json.dumps([scope["scheme"], scope["client"][0], P.socket_peer(scope)]).encode()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})
    cfg = NS(secrets=NS(trusted_proxies=["127.0.0.1"], public_url=""))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    srv = uvicorn.Server(uvicorn.Config(P.ProxyTrustMiddleware(echo, lambda: cfg), log_level="error",
                                        lifespan="off", proxy_headers=False))
    t = threading.Thread(target=srv.run, kwargs={"sockets": [sock]}, daemon=True)
    t.start()
    try:
        end = time.time() + 20
        while not srv.started and time.time() < end:
            time.sleep(0.05)
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/"
        fwd = {"X-Forwarded-Proto": "https", "X-Forwarded-For": f"10.0.0.1, {CLIENT}"}
        assert httpx.get(url, headers=fwd).json() == ["https", CLIENT, "127.0.0.1"]
        assert httpx.get(url).json() == ["http", "127.0.0.1", "127.0.0.1"]
        cfg.secrets.trusted_proxies = ["192.0.2.10"]
        assert httpx.get(url, headers=fwd).json() == ["http", "127.0.0.1", "127.0.0.1"]
    finally:
        srv.should_exit = True
        t.join(20)


def test_a_refused_slot_move_names_the_routers_own_port(env):
    from foundry_router.slot_pool import key_transport_refusal
    _https_only(env)
    beat = [{"source_id": "coordinator:ws", "detail": {"transport": {"scheme": "http"}}}]
    before = key_transport_refusal(env["svc"], "g", beat)
    assert "HTTPS port 11436" in before
    _set(env)
    assert key_transport_refusal(env["svc"], "g", beat) == before
    env["svc"].config_store.save(lambda raw: raw["secrets"].update(https_enabled=False))
    assert PUBLIC in key_transport_refusal(env["svc"], "g", beat)      # that port is off


# ------------------------------------------------------------------------------ install commands

def _installs(c):
    from tests.test_machines import _add
    slot = _add(c)
    assert slot.status_code == 200, slot.text
    ws = c.post("/admin/api/machines", json={"kind": "workstation", "name": "ws-a",
                                             "project": "animaluprising"})
    assert ws.status_code == 200, ws.text
    git = c.post("/admin/api/git-servers", json={"name": "git-lan"})
    assert git.status_code == 200, git.text
    return {k: r.json()["install"] for k, r in (("slot", slot), ("ws", ws), ("git", git))}


@pytest.mark.parametrize("https_only,local", [(True, False), (False, False), (False, True)])
def test_the_proxy_settings_keep_the_commands_for_the_routers_own_port(env, monkeypatch, https_only, local):
    from foundry_router import release_source as RS
    from tests.test_machines import _deployed
    _deployed(env["app"])
    env["svc"].config_store.save(lambda raw: raw.setdefault("secrets", {}).update(
        allow_http=not https_only, https_enabled=True))
    env["app"].state.tls = {"port": 11436, "fingerprint": "AA:BB"}
    if local:
        monkeypatch.setattr(RS, "mode", lambda cfg: "both")

    def commands():
        out = _installs(_from(env, "192.168.0.50", H))
        for k, x in out.items():
            assert x.pop("code")
        c = env["c"]
        c.request("DELETE", "/admin/api/machines/slot-2", headers=H)
        c.request("DELETE", "/admin/api/machines/ws-a", headers=H)
        c.request("DELETE", "/admin/api/git-servers/git-lan", headers=H)
        return out
    before = commands()
    for proxies, public in (([], PUBLIC), (PROXY, ""), (PROXY, PUBLIC)):
        _set(env, proxies, public)
        now = commands()
        both = [x.pop("public", None) for x in now.values()]
        assert now == before and all(both) is (proxies == PROXY and public == PUBLIC)
        for x in both:                    # v0.181.379: the DNS name's commands beside them
            assert not x or (x["router_url"] == PUBLIC and x["first"] is False)
    text = json.dumps(before)
    assert "https://testserver:11436 -Fingerprint AA:BB" in text or not (https_only or local)
    assert "router_note" not in text and P.OWN_ADDRESS not in text


def test_a_page_opened_through_the_proxy_shows_both_ways(env):
    """v0.181.379: the DNS name's commands carry no fingerprint and come first here; the router's
    own port keeps its fingerprint and never gets the proxy's name."""
    from tests.test_machines import _deployed
    _deployed(env["app"])
    env["svc"].config_store.save(lambda raw: raw.setdefault("secrets", {}).update(https_enabled=True))
    env["app"].state.tls = {"port": 11436, "fingerprint": "AA:BB"}
    _set(env)
    out = _installs(_from(env, PROXY, {**H, **FWD}))
    for k in out:
        pub = out[k].pop("public")
        assert pub["router_url"] == PUBLIC and pub["first"] is True
        assert pub["inside_lxc"].endswith(f" --router {PUBLIC}")
        assert "ingerprint" not in json.dumps(pub) and "router_note" not in pub
        assert k == "git" or pub["windows"].endswith(f" -Router {PUBLIC}")
        assert pub["proxmox_host"] == out[k]["proxmox_host"]
    text = json.dumps(out)
    assert "example.com" not in text and "testserver" not in text and PROXY not in text
    own = f"https://{P.OWN_ADDRESS}:11436"
    for k in out:
        assert out[k]["router_url"] == own and f" --router {own}" in out[k]["inside_lxc"]
        assert "router's own address" in out[k]["router_note"]
    for k in ("slot", "ws"):
        assert out[k]["inside_lxc"].endswith(" --fingerprint AA:BB")
        assert out[k]["windows"].endswith(f" -Router {own} -Fingerprint AA:BB")
        assert out[k]["router_fingerprint"] == "AA:BB"


def test_without_the_https_listener_the_proxied_page_asks_for_todays_address(env):
    from tests.test_machines import _deployed
    _deployed(env["app"])
    _set(env, PROXY, "")
    out = _installs(_from(env, PROXY, {**H, **FWD}))
    assert out["slot"]["router_url"] == f"http://{P.OWN_ADDRESS}:11435"
    assert "example.com" not in json.dumps(out) and "ingerprint" not in out["slot"]["inside_lxc"]
    # the proxy's name on a router that does not use the proxy yet: not its own address either
    _set(env, [], PUBLIC)
    out = _from(env, "192.168.0.50", {**H, **HOST}).post(
        "/admin/api/machines", json={"kind": "workstation", "name": "ws-b",
                                     "project": "animaluprising"}).json()["install"]
    assert out["router_url"] == f"http://{P.OWN_ADDRESS}:11435"


def test_a_workstation_that_enrols_through_the_proxy_keeps_that_address(env):
    from tests.test_machines import _deployed
    _deployed(env["app"])
    _set(env)
    c = env["c"]

    def enrol(name, addr, h):
        code = c.post("/admin/api/machines", json={
            "kind": "workstation", "name": name, "project": "animaluprising"},
            headers=H).json()["code"]
        r = _from(env, addr, h).post("/v1/foundry/enroll", json={"code": code})
        assert r.status_code == 200, r.text
        return r.json()
    assert enrol("ws-a", PROXY, FWD)["router_http"] == PUBLIC
    assert enrol("ws-b", "192.168.0.50", {})["router_http"] == "http://testserver:11435"


def test_links_use_the_public_address(env):
    _set(env)
    r = _from(env, PROXY, {**H, **FWD, "Host": "192.168.0.2:11435"}).get(
        "/admin/api/setup/clients")
    assert r.status_code == 200 and PUBLIC in r.text and "192.168.0.2:" not in r.text
    r = _from(env, "192.168.0.50", H).get("/admin/api/setup/clients")
    assert "http://testserver" in r.text and PUBLIC not in r.text
    # the signed picture links of a chat
    from foundry_router import request_context as RC
    ask = {"model": "Foundry-Chat", "messages": [{"role": "user", "content": "hi"}]}

    def origin(addr, **h):
        _from(env, addr, {"Authorization": "Bearer " + CHAT, **h}).post(
            "/v1/chat/completions", json=ask)
        return RC._last_origin
    inner = {**FWD, "Host": "192.168.0.2:11435"}
    assert origin(PROXY, **inner) == PUBLIC
    # somebody else's word is for nobody: not the scheme, not the name
    evil = {"X-Forwarded-Host": "evil.example"}
    assert origin("192.168.0.50", **inner, **evil) == "http://192.168.0.2:11435"
    assert origin(PROXY, **inner, **evil) == PUBLIC
    _set(env, PROXY, "")
    assert origin(PROXY, **{**FWD, "X-Forwarded-Proto": "https, https"}, **evil) == PUBLIC
    # no trusted proxy: as before
    _set(env, [], "")
    assert origin("192.168.0.50", **inner) == "https://192.168.0.2:11435"
    assert origin("192.168.0.50", **inner, **evil) == "https://evil.example"


# ------------------------------------------------------------------------------ review findings

ROUTES = ("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
          "eth0\t00000000\t0100A8C0\t0003\t0\t0\t0\t00000000\n"
          "eth0\t0000A8C0\t00000000\t0001\t0\t0\t0\t00FFFFFF\n")


@pytest.mark.parametrize("driver,card,sure,unsure", [
    ("veth", False, ("192.168.0.1",), ()), ("macvlan", False, (), ()), ("ipvlan", False, (), ()),
    ("tun", False, (), ("192.168.0.1",)), ("", False, (), ("192.168.0.1",)), ("", True, (), ())])
def test_only_a_docker_bridge_gateway_is_refused(env, monkeypatch, driver, card, sure, unsure):
    monkeypatch.setattr(P, "_GATEWAYS", None)
    monkeypatch.setattr(P, "_in_docker_network", lambda: True)
    monkeypatch.setattr(P, "_read", lambda p: ROUTES if p == "/proc/net/route" else "")
    monkeypatch.setattr(P, "_driver", lambda link: driver if link == "eth0" else "x")
    # not the card of the machine the test runs on
    exists = os.path.exists
    monkeypatch.setattr(P.os.path, "exists",
                        lambda p: card if p == "/sys/class/net/eth0/device" else exists(p))
    assert P.docker_gateways() == sure and P.unsure_gateways() == unsure
    r = env["c"].post(SETTINGS, json={"trusted_proxies": "192.168.0.1"}, headers=H)
    assert r.status_code == (400 if sure else 200), r.text
    px = env["c"].get("/admin/api/secrets", headers=H).json()["proxy"]
    assert px["unsure_gateways"] == list(unsure) and px["docker_gateways"] == list(sure)


def test_the_hosts_network_is_no_docker_network(monkeypatch):
    monkeypatch.setattr(P.os.path, "exists", lambda p: p == "/.dockerenv")
    for links, want in ((["lo", "eth0"], True), (["lo", "eth0", "docker0"], False),
                        (["eth0", "br-1a2b3c"], False)):
        monkeypatch.setattr(P, "_links", lambda links=links: links)
        assert P._in_docker_network() is want


def test_a_visitor_the_proxy_saw_as_dockers_gateway_is_nobody(env, monkeypatch):
    monkeypatch.setattr(P, "_GATEWAYS", (("172.18.0.1",), ()))
    _admin(env)
    _on(env, allow_http_login=True)
    _set(env, "172.18.0.5")
    r = _from(env, "172.18.0.5", {**HOST, "X-Forwarded-For": "172.18.0.1"}).get("/health")
    assert r.status_code == 403 and "did not say" in r.json()["error"]["message"]
    assert _from(env, "172.18.0.5", {**HOST, "X-Forwarded-For": CLIENT}).get(
        "/health").status_code == 200


def _users_on(env, **kw):
    """Users on, sign-in over HTTPS only, the router's own listener running."""
    _admin(env)
    env["app"].state.tls = {"port": 11436, "fingerprint": "AA:BB"}
    r = env["c"].post("/admin/api/config/users_auth", json={"enabled": True, **kw}, headers=H)
    assert r.status_code == 200, r.text


def _said(r, code=409):
    assert r.status_code == code, r.text
    return r.json()["error"]["message"]


def test_the_proxy_is_not_cleared_or_moved_from_under_the_page(env):
    _users_on(env)
    _set(env)
    me = _from(env, PROXY, {**H, **FWD})
    for body in ({"trusted_proxies": []}, {"trusted_proxies": "192.168.0.10"}):
        assert "count as plain HTTP" in _said(me.post(SETTINGS, json=body))
    assert env["svc"].config_store.config.secrets.trusted_proxies == [PROXY]
    # another proxy added beside it, or the same change on the router's own address
    assert me.post(SETTINGS, json={"trusted_proxies": f"{PROXY}, 192.168.0.10"}).status_code == 200
    assert env["c"].post(SETTINGS, json={"trusted_proxies": []}, headers=H).status_code == 200


def test_the_last_way_to_sign_in_stays(env):
    _users_on(env)
    _set(env)
    env["app"].state.tls = None
    assert "nobody could sign in" in _said(_from(env, "192.168.0.50", H).post(
        SETTINGS, json={"trusted_proxies": []}))


def test_the_public_address_is_not_cleared_from_that_name(env):
    _users_on(env, host_check=True, host_names=["testserver"])
    _set(env)
    me = _from(env, PROXY, {**H, **FWD})
    for body in ({"public_url": ""}, {"public_url": "https://other.example.com"},
                 {"trusted_proxies": []}):
        assert "host name check" in _said(me.post(SETTINGS, json=body))
    assert me.post(SETTINGS, json={"public_url": PUBLIC, "pull_log_days": 9}).status_code == 200
    assert env["c"].post(SETTINGS, json={"public_url": ""}, headers=H).status_code == 200


def test_the_public_address_is_not_cleared_when_the_page_needs_it_for_its_writes(env):
    _users_on(env)
    _set(env)
    me = _from(env, PROXY, {**H, **FWD, "Host": "192.168.0.2:11435", "Origin": PUBLIC})
    assert "another site" in _said(me.post(SETTINGS, json={"public_url": ""}))


def test_with_users_off_the_page_keeps_its_writes_too(env):
    _set(env)
    me = _from(env, PROXY, {**H, **FWD, "Host": "192.168.0.2:11435", "Origin": PUBLIC})
    for body in ({"public_url": ""}, {"public_url": "https://other.example.com"},
                 {"trusted_proxies": []}, {"trusted_proxies": "192.168.0.10"}):
        assert "another site" in _said(me.post(SETTINGS, json=body)), body
    assert me.post(SETTINGS, json={"pull_log_days": 9}).status_code == 200
    # a proxy that passes the Host on, and the router's own address: nothing is lost there
    assert _from(env, PROXY, {**H, **FWD, "Origin": PUBLIC}).post(
        SETTINGS, json={"public_url": ""}).status_code == 200
    _set(env)
    assert _from(env, "192.168.0.50", {**H, "Origin": "http://testserver"}).post(
        SETTINGS, json={"trusted_proxies": [], "public_url": ""}).status_code == 200


def _chat_call(env, headers, body, addr=PROXY, path=SETTINGS):
    """What the Full admin chat's own call answers, for an admin at `addr` with these headers."""
    import asyncio

    from starlette.requests import Request

    from foundry_router.chat_api import _admin_of
    from foundry_router.chat_router_tools import admin_request
    got = {}

    async def turn(scope, receive, send):
        r = Request(scope)
        got["admin"] = _admin_of(r, {"scopes": ["admin"], "client_id": "ops"})
    app, get = env["app"], (lambda: env["svc"].config_store.config)
    s = {"type": "http", "scheme": "http", "client": (addr, 5), "method": "POST", "path": "/",
         "query_string": b"", "server": ("testserver", 80), "root_path": "", "app": app,
         "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    asyncio.run(P.ProxyTrustMiddleware(turn, get)(s, None, None))
    assert b"cookie" not in [k for k, _ in got["admin"]["asked"]["headers"]]
    return env["c"].portal.call(lambda: admin_request(
        env["svc"].chat, "POST", path, body=body, admin=got["admin"]))


def test_the_full_admin_chat_is_held_to_the_same_check(env):
    inner = {**FWD, "Host": "192.168.0.2:11435", "Origin": PUBLIC, "Cookie": "x=y"}
    _set(env)
    code, out = _chat_call(env, inner, {"public_url": ""})            # users off
    assert code == 409 and "another site" in out["error"]["message"]
    _users_on(env, host_check=True, host_names=["testserver"])
    code, out = _chat_call(env, FWD, {"trusted_proxies": []})
    assert code == 409 and "host name check" in out["error"]["message"]
    env["c"].post("/admin/api/config/users_auth", json={"host_check": False}, headers=H)
    code, out = _chat_call(env, FWD, {"trusted_proxies": []})
    assert code == 409 and "count as plain HTTP" in out["error"]["message"]
    code, out = _chat_call(env, {**HOST, "X-Forwarded-Proto": "https"}, {"pull_log_days": 9})
    assert code == 403 and out["error"]["code"] == "address_not_allowed"      # for whom?
    assert _chat_call(env, FWD, {"pull_log_days": 9})[0] == 200
    # on the router's own address it may, and back again, not from a proxy that hides the admin
    assert _chat_call(env, {"Host": "testserver"}, {"trusted_proxies": []}, "192.168.0.50")[0] == 200
    far = {**FWD, "X-Forwarded-For": "203.0.113.7"}
    code, out = _chat_call(env, far, {"trusted_proxies": PROXY})
    assert code == 409 and "203.0.113.7" in out["error"]["message"]
    assert _chat_call(env, FWD, {"trusted_proxies": PROXY})[0] == 200


def test_the_full_admin_chat_names_no_proxy_to_a_machine(env):
    from tests.test_machines import _deployed
    _deployed(env["app"])
    _set(env, PROXY, "")
    code, out = _chat_call(env, FWD, {"kind": "workstation", "name": "ws-c",
                                      "project": "animaluprising"}, path="/admin/api/machines")
    assert code == 200 and "example.com" not in json.dumps(out["install"])
    assert out["install"]["router_url"] == "http://ROUTER-ADDRESS.invalid:11435"


def test_users_wait_for_the_restart_the_proxy_needs(env):
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    _admin(env)
    env["app"].state.proxy_headers = True
    env["app"].state.tls = {"port": 11436, "fingerprint": "AA:BB"}
    _set(env, f"{PROXY}, 127.0.0.1")
    url, on = "/admin/api/config/users_auth", {"enabled": True}
    r = _from(env, PROXY, {**H, **FWD}).post(url, json=on)
    assert "until the router restarts" in _said(r) and r.json()["error"]["code"] == "restart_first"
    # a proxy on this machine, whose address uvicorn already replaced
    served = ProxyHeadersMiddleware(Peer(env["app"], "127.0.0.1"), trusted_hosts="127.0.0.1")
    r = TestClient(served, base_url="http://testserver", headers={**H, **FWD}).post(url, json=on)
    assert r.json()["error"]["code"] == "restart_first"
    assert env["svc"].config_store.config.users_auth.enabled is False
    # on the router's own address nothing depends on the proxy; and after the restart it works
    assert env["c"].post(url, json=on, headers=H).status_code == 200
    env["c"].post(url, json={"enabled": False}, headers=H)
    env["app"].state.proxy_headers = False
    assert _from(env, PROXY, {**H, **FWD}).post(url, json=on).status_code == 200


SLOT_PULL = "/v1/foundry/secrets/bundle?project=animaluprising&slot=slot-2"


def test_the_proxys_https_is_enough_for_users_with_machines_too(env):
    from tests.test_machines import _add, _deployed
    _admin(env)
    _set(env, public="")
    url, on = "/admin/api/config/users_auth", {"enabled": True}
    page = _from(env, PROXY, {**H, **FWD})
    m = _said(_from(env, "192.168.0.50", H).post(url, json=on))
    assert "listener is not running" in m and "through your reverse proxy" in m
    _deployed(env["app"])
    code = _add(page).json()["code"]
    # no public address: the machines that need https have none
    m = _said(page.post(url, json=on))
    assert "1 machine is set up" in m and "public address" in m and "HTTPS listener" in m
    _set(env)
    # a machine on plain http, enrolled before: its key works the same after users are on
    old = _from(env, "192.168.0.60")
    key = old.post("/v1/foundry/enroll", json={"code": code, "hostname": "s2"}).json()["key"]
    assert env["c"].post("/admin/api/secrets/init", json={"passphrase": PASS}, headers=H).status_code == 200
    auth = {"Authorization": f"Bearer {key}"}
    chat = {"Authorization": "Bearer " + CHAT}

    def works():
        return [old.get(SLOT_PULL, headers=auth).status_code,
                old.post("/v1/foundry/secrets/ready", headers=auth).status_code,
                old.get("/v1/models", headers=chat).status_code]
    assert works() == [200, 200, 200]
    # still refused on the router's own address, over plain http
    assert "listener is not running" in _said(_from(env, "192.168.0.50", H).post(url, json=on))
    assert page.post(url, json=on).status_code == 200
    assert works() == [200, 200, 200]
    assert _login(_from(env, PROXY, FWD)).status_code == 200
    r = _login(_from(env, "192.168.0.50"))
    assert r.status_code == 403 and PUBLIC in r.text                    # and says where to go
    # and one that enrols now, by either address
    for name, ip, c in (("slot-3", "192.168.0.53", _from(env, PROXY, FWD)),
                        ("slot-4", "192.168.0.54", _from(env, "192.168.0.61"))):
        r = _add(page, slot=name, ip=ip)
        assert r.status_code == 200, r.text
        r = c.post("/v1/foundry/enroll", json={"code": r.json()["code"], "hostname": name})
        assert r.status_code == 200, r.text


def test_users_go_on_without_machines_and_without_a_public_address(env):
    _admin(env)
    _set(env, public="")
    assert _from(env, PROXY, {**H, **FWD}).post(
        "/admin/api/config/users_auth", json={"enabled": True}).status_code == 200


def _http(env):
    return env["svc"].config_store.config.secrets.allow_http


def test_plain_http_is_refused_without_the_listener_when_the_dns_name_works(env):
    off = {"allow_http": False}
    page = _from(env, PROXY, {**H, **FWD})
    assert "turn the HTTPS listener on" in _said(page.post(SETTINGS, json=off), 400)
    _set(env, public="")
    assert "turn the HTTPS listener on" in _said(page.post(SETTINGS, json=off), 400)
    _set(env)
    # only from the page opened through the proxy over https: that proves it works
    for who in (_from(env, "192.168.0.50", H), env["c"], _from(env, "192.168.0.50", {**H, **FWD}),
                _from(env, PROXY, {**H, **FWD, "X-Forwarded-Proto": "http"})):
        assert PUBLIC in _said(who.post(SETTINGS, json=off, headers=H), 400)
    # and not while the setting it needs is taken away or moved in the same save
    assert page.post(SETTINGS, json={**off, "public_url": ""}).status_code == 400
    assert page.post(SETTINGS, json={**off, "trusted_proxies": "192.0.2.10"}).status_code == 400
    assert _http(env) is True
    assert page.post(SETTINGS, json=off).status_code == 200 and _http(env) is False
    # from here the proxy cannot be taken away without another way; other settings still save
    for body in ({"trusted_proxies": []}, {"public_url": ""}):
        assert "turn the HTTPS listener on" in _said(page.post(SETTINGS, json=body), 400)
    lan = _from(env, "192.168.0.50", H)
    assert lan.post(SETTINGS, json={"pull_log_days": 9}).status_code == 200
    # the refusals name what is open, never the port nothing listens on
    r = lan.post("/v1/foundry/enroll", json={"code": "x"})
    assert PUBLIC in _said(r, 403) and "11436" not in _said(r, 403)
    r = lan.post("/admin/api/secrets/init", json={"passphrase": PASS})
    assert PUBLIC in _said(r, 403) and "11436" not in _said(r, 403)
    assert page.post("/admin/api/secrets/init", json={"passphrase": PASS}).status_code == 200
    # the way back is always open
    assert lan.post(SETTINGS, json={"allow_http": True}).status_code == 200 and _http(env) is True


def test_a_proxy_that_waits_for_a_restart_does_not_count_for_refusing_http(env):
    _set(env)
    env["app"].state.proxy_headers = True
    r = _from(env, PROXY, {**H, **FWD}).post(SETTINGS, json={"allow_http": False})
    assert r.status_code == 400 and _http(env) is True


def test_a_machine_that_reads_secrets_over_http_is_not_cut_off(env):
    from tests.test_machines import _add, _deployed
    _deployed(env["app"])
    env["c"].post("/admin/api/secrets/init", json={"passphrase": PASS}, headers=H)
    _set(env)
    page, off = _from(env, PROXY, {**H, **FWD}), {"allow_http": False}
    lan = _from(env, "192.168.0.60")
    key = lan.post("/v1/foundry/enroll", json={"code": _add(page).json()["code"]}).json()["key"]
    auth = {"Authorization": f"Bearer {key}"}
    assert lan.get(SLOT_PULL, headers=auth).status_code == 200
    r = page.post(SETTINGS, json=off)
    assert r.json()["error"]["code"] == "machines_on_http"
    assert "slot-2" in _said(r) and PUBLIC in _said(r) and _http(env) is True
    # moved to the DNS name: its next pull comes through the proxy
    assert _from(env, PROXY, FWD).get(SLOT_PULL, headers=auth).status_code == 200
    assert page.post(SETTINGS, json=off).status_code == 200 and _http(env) is False
    assert lan.get(SLOT_PULL, headers=auth).status_code == 403
    # with the router's own listener on, saving it is as before: no such check
    page.post(SETTINGS, json={"allow_http": True})
    assert lan.get(SLOT_PULL, headers=auth).status_code == 200
    assert page.post(SETTINGS, json={**off, "https_enabled": True}).status_code == 200


def test_the_commands_say_when_the_routers_own_port_is_off(env):
    from tests.test_machines import _add, _deployed
    _deployed(env["app"])
    _set(env)
    page = _from(env, PROXY, {**H, **FWD})
    assert page.post(SETTINGS, json={"allow_http": False}).status_code == 200
    i = _add(page).json()["install"]
    assert i["router_note"] == P.OWN_OFF and i["public"]["router_url"] == PUBLIC
    g = page.post("/admin/api/git-servers", json={"name": "git-1"}).json()["install"]
    assert g["router_note"] == P.OWN_OFF and g["public"]["router_url"] == PUBLIC


def test_without_a_proxy_the_https_rule_reads_as_before(env):
    _admin(env)
    assert _said(env["c"].post("/admin/api/config/users_auth", json={"enabled": True}, headers=H)) \
        == ("the HTTPS listener is not running: turn it on (Access → Secrets, then restart the "
            "router), or allow sign-in over HTTP")


def _events(env):
    return [e["message"] for e in env["svc"].db.query(
        "SELECT message FROM event_log WHERE source='secrets' ORDER BY id")]


def test_a_restore_and_an_import_keep_the_proxy_settings(env):
    from foundry_router import configops
    c = env["c"]
    _set(env)
    old = env["svc"].config_history.versions()[0]["id"]
    bundle = configops.export_bundle(env["svc"])
    _set(env, "192.168.0.10", "https://other.example.com")
    keep = env["svc"].config_store.config.secrets
    want = ["secrets.trusted_proxies", "secrets.public_url"]
    n = len(_events(env))
    r = c.post(f"/admin/api/config/versions/{old}/restore", headers=H).json()
    assert r["ok"] and r["access_kept"] == want
    r = c.post("/admin/api/import", json={"bundle": bundle, "sections": ["config"]}, headers=H).json()
    assert r["ok"] and r["config"]["access_kept"] == want
    assert env["svc"].config_store.config.secrets == keep and len(_events(env)) == n
    # and one from before they were set does not take them away, nor bring them back
    bundle["config"].pop("secrets", None)
    r = c.post("/admin/api/import", json={"bundle": bundle, "sections": ["config"]}, headers=H).json()
    assert r["config"]["access_kept"] == want
    assert env["svc"].config_store.config.secrets.trusted_proxies == ["192.168.0.10"]
    _set(env, [], "")
    c.post(f"/admin/api/config/versions/{old}/restore", headers=H)
    assert env["svc"].config_store.config.secrets.trusted_proxies == []
    # the same settings again: nothing to report
    now = env["svc"].config_history.versions()[0]["id"]
    assert "access_kept" not in c.post(f"/admin/api/config/versions/{now}/restore", headers=H).json()


def test_every_change_of_the_two_is_logged_once(env):
    _set(env)
    ev = _events(env)
    assert f"trusted proxy set to {PROXY} (was none) by ops" in ev
    assert f"public address set to {PUBLIC} (was none) by ops" in ev
    env["c"].post(SETTINGS, json={"pull_log_days": 9}, headers=H)
    P.note_change(env["svc"])
    assert _events(env) == ev
    env["svc"].config_store.save(lambda raw: raw["secrets"].update(public_url=""))    # any other way
    assert _events(env)[-1].startswith(f"public address set to none (was {PUBLIC})")


def test_empty_fields_are_not_written_when_never_set(env):
    body = {"pull_log_days": 9, "trusted_proxies": [], "public_url": ""}
    assert env["c"].post(SETTINGS, json=body, headers=H).status_code == 200
    assert env["svc"].config_store.raw["secrets"] == {"pull_log_days": 9}


def test_the_public_address_counts_only_while_a_proxy_is_trusted(env):
    _users_on(env, host_check=True, host_names=["testserver"])
    _set(env, [], PUBLIC)
    cfg = env["svc"].config_store.config
    assert P.public_url(cfg) == P.public_host(cfg) == ""
    assert _from(env, "192.168.0.50", HOST).get("/health").status_code == 421
    r = _login(_from(env, "192.168.0.50"))
    assert r.json()["error"]["https_url"] == "https://testserver:11436/ui/login"
    _set(env)
    assert _from(env, "192.168.0.50", HOST).get("/health").status_code == 200
    env["app"].state.proxy_headers = True                 # not in use before the restart
    assert _from(env, "192.168.0.50", HOST).get("/health").status_code == 421


def test_ipv6_tries_are_counted_by_network(env):
    assert U.limit_key("2001:db8:1:2:3::4") == U.limit_key("2001:db8:1:2::9") == "2001:db8:1:2::/64"
    for same in ("192.0.2.7", "::1", "testclient", ""):
        assert U.limit_key(same) == same
    assert U.limit_key("::ffff:192.0.2.7") == "192.0.2.7"
    # a home device's own address counts by itself
    assert U.limit_key("fe80::1%eth0") == "fe80::1" != U.limit_key("fe80::2%eth0")
    assert U.limit_key("fd12:3456::1") == "fd12:3456::1" and U.limit_key("fc00::7") == "fc00::7"
    _admin(env)
    _on(env, allow_http_login=True, allowlist_enabled=False)
    got = [_login(_from(env, f"2001:db8:1:2::{i}"), f"guess{i}", "x" * 12).status_code
           for i in range(1, 7)]
    assert got == [401] * 5 + [429]
    assert _from(env, "2001:db8:1:2::99").post(
        "/control/api/login", json={"key": KEY}).status_code == 429       # one count for both
    assert _login(_from(env, "2001:db8:1:3::1"), "guess9", "x" * 12).status_code == 401
    for home in ("fe80::", "fd12:3456::"):
        got = [_login(_from(env, home + "1"), f"{home[:2]}{i}", "x" * 12).status_code
               for i in range(6)]
        assert got == [401] * 5 + [429]
        assert _login(_from(env, home + "2")).status_code == 200      # another device signs in
    # the enrolment codes, on both doors
    for svc, err in ((env["svc"].machines, "MachineError"), (G.store_svc(env["svc"]),
                                                             "GitServerError")):
        for i in range(50):
            svc.failed(f"2001:db8:1:2::{i:x}")
        svc.fail_check("2001:db8:1:3::1")
        with pytest.raises(Exception) as e:
            svc.fail_check("2001:db8:1:2::ffff")
        assert type(e.value).__name__ == err


SENTENCE = ("does not trust it by itself", "If you gave your DNS name, stop: a trusted certificate")


def test_the_installers_say_what_a_question_means():
    for f in ("install/workstation.sh", "install/git-server.sh", "install/create-git-lxc.sh",
              "install/create-workstation-lxc.sh", "install/workstation.ps1",
              "contrib/studio-slot/proxmox/setup-host.sh",
              "contrib/studio-slot/proxmox/create-slot-lxc.sh"):
        t = (ROOT / f).read_text(encoding="utf-8")
        ask = t.index("Transport shows?")
        assert all(ask - 600 < t.rindex(x, 0, ask) for x in SENTENCE), f
    for f in ("foundry_client/setup_api.py", "foundry_client/static/client.html"):
        t = re.sub(r'"\s*\n\s*"', "", (ROOT / f).read_text(encoding="utf-8"))
        assert "a trusted certificate asks nothing" in t and "cut off" not in t, f


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("script", ["install/create-workstation-lxc.sh", "install/create-git-lxc.sh",
                                    "contrib/studio-slot/proxmox/create-slot-lxc.sh"])
def test_an_https_address_without_a_port_is_read_at_443(script):
    lines = (ROOT / script).read_text(encoding="utf-8").splitlines()
    at = next(i for i, x in enumerate(lines) if 'hp="${ROUTER#https://}"' in x)
    for url, want in (("https://a.example", "a.example:443"), ("https://a.example/x", "a.example:443"),
                      ("https://a.example:11436", "a.example:11436")):
        r = subprocess.run(["bash", "-c", f"ROUTER={url}\n" + "\n".join(lines[at:at + 2])
                            + '\nprintf %s "$hp"'], capture_output=True, text=True, timeout=60)
        assert r.stdout == want, r.stderr


# ------------------------------------------------------------------------------ the page

def _page():
    return (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")


def test_every_page_with_an_install_command_shows_the_note():
    ui = ROOT / "foundry_router" / "ui" / "static"
    # v0.181.379: one function a page, for both ways
    for f, fn, n in (("index.html", "installWays(", 3), ("account.html", "ways(", 3),
                     ("newgame.html", "", 1)):
        t = (ui / f).read_text(encoding="utf-8")
        assert len(re.findall(r"i\.router_note \?", t)) == 1, f
        assert t.count(fn) >= n and "hrough your DNS name" in t.replace("THROUGH YOUR DNS NAME", "hrough your DNS name"), f


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_page_says_what_a_restore_kept():
    fn = "function accessKept(r) {" + _page().split("function accessKept(r) {", 1)[1]
    fn = fn[:fn.index("\n}\n") + 3]
    js = fn + """console.log(JSON.stringify([{}, {access_kept: ["clients"]},
      {access_kept: ["users_auth", "secrets.public_url"]}].map(accessKept)))"""
    r = subprocess.run(["node", "-"], input=js, capture_output=True, text=True, encoding="utf-8",
                       timeout=60)
    assert json.loads(r.stdout) == ["", ". Kept as they are now: the client keys and sign-in settings",
        ". Kept as they are now: the client keys and sign-in settings, the trusted proxy and public "
        "address"], r.stderr


def test_the_page_sends_both_settings():
    save = _page().split('$("#sx-save").onclick', 1)[1][:600]
    assert "trusted_proxies:" in save and "public_url:" in save
    from foundry_router.secrets_api import SETTINGS as allowed
    assert {"trusted_proxies", "public_url"} <= set(allowed)


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_page_draws_and_saves_the_settings():
    src = _page()
    fn = "async function tabSecrets() {" + src.split("async function tabSecrets() {", 1)[1]
    fn = fn[:fn.index("\n}\n") + 3]
    d = {"status": {"state": "unlocked", "min_passphrase": 12},
         "settings": {"allow_http": True, "https_enabled": True, "https_port": 11436,
                      "pull_log_days": 1, "alert_on_new_access": True,
                      "trusted_proxies": ["172.18.0.5"], "public_url": PUBLIC},
         "secrets": [], "keys": [], "groups": ["shared"], "protect_admin": True,
         "transport": "http", "tls": None,
         "proxy": {"socket_address": "172.18.0.1", "client_address": "<b>x", "via": False,
                   "forwarded": True, "docker_gateways": ["172.18.0.1"], "socket_is_gateway": True,
                   "restart_needed": True}}
    js = fn + """
const els = {}; const mk = () => ({value: "", checked: false, set innerHTML(v) { this.html = v; }});
const $ = q => (els[q] ||= mk());
const esc = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/"/g, "&quot;");
const document = {querySelectorAll: () => []}, _tsText = String, toast = () => {}, render = () => {};
let D = %s, sent;
const api = async (p, o) => { if (o) sent = o.body; return D; };
(async () => {
  await tabSecrets(); const one = $("#main").html;
  $("#sx-proxy").value = " 192.0.2.10, 192.0.2.11 "; $("#sx-public").value = " https://a.example ";
  $("#sx-save").onclick(); const body = sent;
  D.proxy = {socket_address: "192.0.2.10", via: true, client_address: "<i>", unsure_gateways: ["10.0.0.1"]}; await tabSecrets();
  const two = $("#main").html;
  D.proxy = {hidden: true, forwarded: true}; await tabSecrets();
  console.log(JSON.stringify({one, two, three: $("#main").html, body}));
})();
""" % json.dumps(d)
    r = subprocess.run(["node", "-"], input=js, capture_output=True, text=True, encoding="utf-8",
                       timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert 'value="172.18.0.5"' in out["one"] and f'value="{PUBLIC}"' in out["one"]
    assert "trust everybody" in out["one"] and "Docker's gateway, not your proxy" in out["one"]
    assert "restart the router" in out["one"]
    assert out["body"]["trusted_proxies"] == ["192.0.2.10", "192.0.2.11"]
    assert out["body"]["public_url"] == "https://a.example"
    assert "the address to fill in" not in out["one"] and "do not fill it in" in out["one"]
    for x in ("one", "two", "three"):
        assert "Machines can be set up through it too" in out[x]
        assert out[x].index('id="sx-public"') < out[x].index('id="sx-save"')
        assert out[x].count('id="sx-save"') == 1
    assert "sx-unsure" in out["two"] and "sx-unsure" not in out["one"]
    assert "<code>&lt;i></code>" in out["two"] and "sx-docker" not in out["two"]
    assert "cannot show until it restarts" in out["three"] and "undefined" not in out["three"]
