"""A reverse proxy in front of the router (Access → Secrets → Transport).

The owner's proxy ends TLS and forwards plain http with X-Forwarded-Proto and
X-Forwarded-For. Those headers count only when the socket's own peer is one of
`secrets.trusted_proxies`; from anybody else they change nothing.

ProxyTrustMiddleware is the outermost middleware. For a request that came through a trusted
proxy it puts the browser's scheme and address into the ASGI scope, so every later reader
(request.url, request.client, the sign-in limits, the allow-list, the logs) sees them.
`is_https` is the one answer to "is this request over https"; ask it, never the scope.

With no trusted proxy set nothing here touches a request.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
from typing import Optional
from urllib.parse import urlsplit

log = logging.getLogger("foundry_router")

KEY = "foundry.proxy"                # scope[KEY]: set on every request while a proxy is trusted
ASKED = "foundry.asked"              # scope[ASKED]: the request a call inside the router is made for
MAX_PROXIES = 8
MIN_PREFIX = {4: 24, 6: 64}
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*")


# ------------------------------------------------------------------------------ the settings

def _plain(ip):
    """An IPv4 address written inside IPv6 (::ffff:a.b.c.d) as the IPv4 address it is."""
    return ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip


def parse_proxy(text) -> str:
    """One trusted proxy as stored (an address, or a network no wider than /24 or /64).
    Raises ValueError with what to write instead."""
    t = str(text or "").strip()
    shown = repr(t[:60])
    try:
        if "%" in t:
            raise ValueError
        net = ipaddress.ip_network(t, strict=False)
        first = ipaddress.ip_address(t.split("/", 1)[0])
    except ValueError:
        raise ValueError(f"{shown} is not an IP address or network. Write the proxy's own "
                         "address, e.g. 192.0.2.10 (no host name, port or zone)") from None
    if first != net.network_address:
        raise ValueError(f"{shown} is not a network's first address: write {net} for the whole "
                         f"network, or {first} for one address")
    if net.version == 6 and first.ipv4_mapped and net.prefixlen >= 96:
        net = ipaddress.ip_network(f"{first.ipv4_mapped}/{net.prefixlen - 96}")
    if net.prefixlen < MIN_PREFIX[net.version]:
        raise ValueError(f"{shown} is too wide: every machine in it could say it is anybody. "
                         f"/{MIN_PREFIX[net.version]} is the widest allowed; the proxy's own "
                         "address is best")
    a = net.network_address
    one = net.num_addresses == 1
    if a.is_unspecified or a.is_multicast or str(a) == "255.255.255.255":
        raise ValueError(f"{shown} is not the address of a machine")
    if not one and any(ipaddress.ip_address(x) in net for x in ("127.0.0.1", "::1")) \
            or not one and a.is_loopback:
        raise ValueError(f"{shown}: write this machine's own address as 127.0.0.1 or ::1, "
                         "not as a network")
    return str(a) if one else str(net)


def parse_proxies(v) -> list:
    """The trusted proxies as stored, from a list or a comma-separated text."""
    if isinstance(v, str):
        v = re.split(r"[,\s]+", v)
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValueError("the trusted proxy is an address, or a list of addresses")
    out = []
    for x in v:
        if x.strip():
            p = parse_proxy(x)
            if p not in out:
                out.append(p)
    if len(out) > MAX_PROXIES:
        raise ValueError(f"at most {MAX_PROXIES} trusted proxies")
    return out


def parse_public_url(v) -> str:
    """The router's public address as stored: https://host[:port], or ""."""
    if v is None:
        return ""
    if not isinstance(v, str):
        raise ValueError("the public address is a text")
    t = v.strip()
    if not t:
        return ""
    want = "write the public address as https://foundry.example.com or https://<host>:<port>"
    if any(ord(c) < 33 or ord(c) > 126 for c in t) or "\\" in t:
        raise ValueError(want)
    try:
        u = urlsplit(t)
        port = u.port
    except ValueError:
        raise ValueError(want) from None
    if u.scheme != "https":
        raise ValueError(f"the public address starts with https://: {want}")
    if "@" in u.netloc or "?" in t or "#" in t or u.path not in ("", "/"):
        raise ValueError(f"no path, user name, ? or # in the public address: {want}")
    host = (u.hostname or "").lower()
    try:
        ip = ipaddress.ip_address(host)
        shown = f"[{ip}]" if ip.version == 6 else str(ip)
        bad = ip.is_unspecified or ip.is_multicast or "%" in host
    except ValueError:
        shown, bad = host, len(host) > 253 or not _HOST_RE.fullmatch(host)
    if bad or port == 0 or u.netloc.endswith(":"):
        raise ValueError(want)
    return f"https://{shown}" + (f":{port}" if port and port != 443 else "")


# ------------------------------------------------------------------------------ Docker's gateway

def _read(path: str) -> str:
    try:
        with open(path, encoding="ascii", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _links() -> list:
    try:
        return os.listdir("/sys/class/net")
    except OSError:
        return []


def _in_docker_network() -> bool:
    """In a container with its own network. With the host's network (Docker's bridges are in
    sight) every client keeps its own address."""
    return (os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")) \
        and not any(n == "docker0" or n.startswith("br-") for n in _links())


def _driver(link: str) -> str:
    """The driver of a network link ("veth" on a Docker bridge network, "macvlan" or "ipvlan" on
    one that gives the container its own LAN address), or "" when it cannot be read."""
    import ctypes
    import socket
    import struct
    try:
        import fcntl
        info = ctypes.create_string_buffer(struct.pack("I", 3), 196)       # ETHTOOL_GDRVINFO
        req = struct.pack("16sP16x", link.encode()[:15], ctypes.addressof(info))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            fcntl.ioctl(s, 0x8946, req)                                    # SIOCETHTOOL
        return info.raw[4:36].split(b"\0")[0].decode("ascii", "replace")
    except (ImportError, OSError, ValueError, struct.error):
        return ""


def _is_bridge(link: str) -> Optional[bool]:
    """Is this link on a Docker bridge network? None when that cannot be told."""
    d = _driver(link)
    if d == "veth":
        return True
    if d in ("macvlan", "ipvlan") or os.path.exists(f"/sys/class/net/{link}/device"):
        return False
    return None


_GATEWAYS: Optional[tuple] = None


def _gateways() -> tuple:
    """(Docker's gateways, those that may be one) of the router's container; both empty outside
    one. On a macvlan or ipvlan network the gateway is the LAN's own router and is in neither."""
    global _GATEWAYS
    if _GATEWAYS is None:
        out: dict = {}
        if _in_docker_network():
            for line in _read("/proc/net/route").splitlines()[1:]:
                f = line.split()
                try:
                    dest, gw, mask = (int.from_bytes(bytes.fromhex(f[i]), "little")
                                      for i in (1, 2, 7))
                except (IndexError, ValueError):
                    continue
                if gw:
                    out.setdefault(str(ipaddress.IPv4Address(gw)), f[0])
                elif dest and mask:            # a network it is on: Docker takes the first address
                    out.setdefault(str(ipaddress.IPv4Address(dest + 1)), f[0])
            for line in _read("/proc/net/ipv6_route").splitlines():
                f = line.split()
                try:
                    gw = ipaddress.IPv6Address(int(f[4], 16))
                except (IndexError, ValueError):
                    continue
                if int(gw) and not gw.is_link_local:
                    out.setdefault(str(gw), f[-1])
        kind = {link: _is_bridge(link) for link in set(out.values())}
        _GATEWAYS = (tuple(g for g, n in out.items() if kind[n]),
                     tuple(g for g, n in out.items() if kind[n] is None))
    return _GATEWAYS


def docker_gateways() -> tuple:
    """The addresses of Docker's bridge gateways. Through a published port Docker can show the
    router every client as one, so it is never a proxy, and never a client's address."""
    return _gateways()[0]


def unsure_gateways() -> tuple:
    """Gateways of which the router cannot tell whether they are Docker's."""
    return _gateways()[1]


def gateway_in(proxies) -> str:
    """The Docker gateway address the given proxies would trust, or ""."""
    nets = [ipaddress.ip_network(p) for p in proxies]
    return next((g for g in docker_gateways()
                 if any(ipaddress.ip_address(g) in n for n in nets)), "")


def gateway_of(address) -> str:
    """The Docker gateway this socket address is, or ""."""
    ip = _ip(address)
    return str(ip) if ip is not None and str(ip) in docker_gateways() else ""


def gateway_refusal(gateway: str) -> str:
    return (f"{gateway} is this container's Docker gateway: Docker can show every client as that "
            "address, so trusting it would trust everybody. Put the proxy on the router's Docker "
            "network and use the proxy container's own address, or run the router with the host's "
            "network")


_NETS: dict = {}


def networks(cfg) -> list:
    """The trusted proxies of a config, as networks. What would be refused on the page (a hand
    edit of config.yaml) is left out here too."""
    raw = tuple(str(x) for x in getattr(getattr(cfg, "secrets", None), "trusted_proxies", None)
                or ())
    if not raw:
        return []
    if raw not in _NETS:
        out = []
        for x in raw:
            try:
                p = parse_proxy(x)
                g = gateway_in([p])
                if g:
                    raise ValueError(gateway_refusal(g))
                out.append(ipaddress.ip_network(p))
            except ValueError as e:
                log.warning("secrets.trusted_proxies: left out: %s", e)
        if len(_NETS) > 50:
            _NETS.clear()
        _NETS[raw] = out
    return _NETS[raw]


def public_url(cfg, app=None) -> str:
    """The router's public https address, or "" while no trusted proxy is in use (`app`: this
    running router; without it, as it will be after a restart)."""
    if not networks(cfg) or rewritten_by_server(app):
        return ""
    return str(cfg.secrets.public_url or "")


def public_host(cfg, app=None) -> str:
    return urlsplit(public_url(cfg, app)).hostname or ""


# in a command: the reader puts the router's address there; .invalid is a name nobody can have
OWN_ADDRESS = "ROUTER-ADDRESS.invalid"
OWN_NOTE = ("This page is open through your reverse proxy, so the router cannot see its own address "
            f"here. In these commands, write the router's own address on your network in place of "
            f"{OWN_ADDRESS}, not your DNS name: they use the router's own port.")


OWN_OFF = ("This router's HTTPS port is off and it hands out keys over HTTPS only, so this way does not "
           "work now: use your DNS name, or turn the HTTPS listener on (Access → Secrets → "
           "Transport, then restart the router).")


# the same for a git server on a router without a public address
OWN_OFF_ONLY = ("This router's HTTPS port is off and a git server enrols over HTTPS only: turn the HTTPS "
                "listener on first (Access → Secrets → Transport, then restart the router).")


def machine_where(cfg, app=None) -> str:
    """Where a machine refused over plain HTTP should go: the router's own HTTPS port, or the
    public address while that port is off (what is open, never a port nothing listens on)."""
    url = "" if cfg.secrets.https_enabled else public_url(cfg, app)
    return url or f"the HTTPS port {cfg.secrets.https_port}"


def machine_host(request, cfg, host: str) -> str:
    """The host in the commands for the router's own port: `host`, which this page came in on, or
    OWN_ADDRESS when that is the proxy's."""
    public = urlsplit(str(cfg.secrets.public_url or "")).hostname or ""
    return OWN_ADDRESS if via_proxy(request) or (public and host.lower() == public) else host


def machine_public(request, cfg, commands, https_only: bool = False) -> dict:
    """{"public": the commands through the public address, "first": is this page open through
    it}; {} while no proxy is in use or no public address is set. `commands(url)`: the set for
    that address. No fingerprint goes with it: the proxy's certificate is renewed, and the
    installers check it the normal way (chain, name, dates). `https_only`: these machines never use
    plain http, whatever the settings allow."""
    url = public_url(cfg, request.app)
    if not url:
        return {}
    out = {"public": {"router_url": url, **commands(url), "first": own_origin(request) == url}}
    if not cfg.secrets.https_enabled and (https_only or not cfg.secrets.allow_http):
        out["router_note"] = OWN_OFF
    return out


# ------------------------------------------------------------------------------ one request

def _ip(text) -> Optional[ipaddress._BaseAddress]:
    try:
        return _plain(ipaddress.ip_address(str(text or "").split("%")[0]))
    except ValueError:
        return None


def _entry(text: str):
    """One X-Forwarded-For entry as an address (a port and brackets left off), or None."""
    t = text.strip().strip('"').strip()
    if t.startswith("["):
        host, sep, rest = t[1:].partition("]")
        if not sep or not re.fullmatch(r"(:\d{1,5})?", rest):
            return None
        t = host
    elif t.count(":") == 1:
        t, _, port = t.partition(":")
        if not port.isdigit():
            return None
    ip = _ip(t)
    return None if ip is None or ip.is_unspecified or ip.is_multicast else ip


def is_forwarding(name: str) -> bool:
    """A header a proxy adds (lower-case name)."""
    return name in ("forwarded", "via", "x-real-ip") or name.startswith("x-forwarded-")


def _values(headers, name: bytes) -> list:
    """A list header's entries, over every header of that name, in order."""
    return [x.strip() for k, v in headers if k.lower() == name
            for x in v.decode("latin-1").split(",") if x.strip()]


def resolve(scope, nets) -> Optional[dict]:
    """What a trusted proxy says about a request: {client, https}, or None when the request did
    not come through one (another peer, or a program on the proxy's machine calling by itself).

    client  the last X-Forwarded-For entry that is not a trusted proxy. "" when there is none, or
            when the entry there cannot be read, is a loopback address or is Docker's gateway
            (which stands for anybody): those left of it are only the caller's word.
    https   True or False as X-Forwarded-Proto says (each entry must be https), None without it."""
    peer = _ip((scope.get("client") or ("",))[0])
    if peer is None or not any(peer in n for n in nets):
        return None
    headers = scope.get("headers") or []
    if not any(is_forwarding(k.decode("latin-1").lower()) for k, _ in headers):
        return None
    client = ""
    for e in reversed(_values(headers, b"x-forwarded-for")):
        ip = _entry(e)
        if ip is not None and any(ip in n for n in nets):
            continue
        if ip is not None and not ip.is_loopback and str(ip) not in docker_gateways():
            client = str(ip)
        break
    protos = [p.lower() for p in _values(headers, b"x-forwarded-proto")]
    return {"client": client, "https": all(p in ("https", "wss") for p in protos)
            if protos else None}


class ProxyTrustMiddleware:
    """Outermost. Writes what a trusted proxy says into the scope. While one is set, everybody
    else's X-Forwarded-Host and X-Forwarded-Proto are taken out."""

    def __init__(self, app, get_config):
        self.app, self.get_config = app, get_config

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            cfg = self.get_config()
            nets = networks(cfg)
            # a router started before the setting was made still lets uvicorn rewrite the peer
            # address from a header, so nothing is believed until its restart
            if nets and not rewritten_by_server(scope.get("app")):
                self.apply(scope, nets, cfg)
        await self.app(scope, receive, send)

    @staticmethod
    def apply(scope, nets, cfg) -> None:
        src = scope.get(ASKED) or scope
        socket = str((src.get("client") or ("",))[0] or "")
        got = resolve(src, nets)
        scope[KEY] = {"socket": socket, "via": got is not None,
                      "client": got["client"] if got else "", "https": got and got["https"],
                      "public": public_url(cfg), "scheme": src.get("scheme") or "",
                      "headers": src.get("headers") or []}
        if not got:
            # only the caller's word: taken out here, so that no later reader goes by it
            scope["headers"] = [(k, v) for k, v in scope.get("headers") or [] if k.lower()
                                not in (b"x-forwarded-host", b"x-forwarded-proto")]
            return
        if got["client"]:
            scope["client"] = (got["client"], 0)       # in place: the access log shows it too
        if got["https"] is not None:
            ws = scope["type"] == "websocket"
            scope["scheme"] = ("ws" if ws else "http") + ("s" if got["https"] else "")


def rewritten_by_server(app) -> bool:
    return bool(getattr(getattr(app, "state", None), "proxy_headers", False))


def _scope(request_or_scope) -> dict:
    s = getattr(request_or_scope, "scope", request_or_scope)
    return s if isinstance(s, dict) else {}


def _info(request_or_scope) -> dict:
    return _scope(request_or_scope).get(KEY) or {}


def _headers(request_or_scope) -> list:
    """The headers as they came, before apply() took any out."""
    s = _scope(request_or_scope)
    return _info(s).get("headers") or s.get("headers") or []


def is_https(request_or_scope) -> bool:
    """Is this request over https: the router's own TLS, or a trusted proxy that says so."""
    return _scope(request_or_scope).get("scheme") in ("https", "wss")


def scheme_of(request_or_scope) -> str:
    return "https" if is_https(request_or_scope) else "http"


def trusting(request_or_scope) -> bool:
    """A trusted proxy is set and in use (whether or not this request came through it)."""
    return bool(_info(request_or_scope))


def via_proxy(request_or_scope) -> bool:
    return bool(_info(request_or_scope).get("via"))


def said_https(request_or_scope) -> bool:
    """It came through a trusted proxy, and that proxy says https."""
    return via_proxy(request_or_scope) and _info(request_or_scope).get("https") is True


def own_tls(request_or_scope) -> bool:
    """It came in on the router's own HTTPS port, whatever a proxy said: a trusted proxy may call
    that port as well, and then needs it just like a machine that does."""
    return asked(request_or_scope)["scheme"] in ("https", "wss")


def client_unknown(request_or_scope) -> bool:
    """It came through a trusted proxy that did not say for whom: the address is the proxy's."""
    i = _info(request_or_scope)
    return bool(i.get("via")) and not i.get("client")


def socket_peer(request_or_scope) -> str:
    """The socket's own peer address, whatever a proxy said."""
    i = _info(request_or_scope)
    return i["socket"] if i else str((_scope(request_or_scope).get("client") or ("",))[0] or "")


def server_rewrote(request_or_scope) -> bool:
    """uvicorn already put a header's address in the socket's place (__main__.py): port 0."""
    s = _scope(request_or_scope)
    return rewritten_by_server(s.get("app")) and (s.get("client") or (0, 1))[1] == 0


def asked(request_or_scope) -> dict:
    """{client, scheme, headers} of a request as it reached the router, whatever apply() made of
    it; of the headers only those that say where it came from. The operator chat puts it on the
    calls it makes for an admin (scope[ASKED]), so they are taken as the admin's own request."""
    s = _scope(request_or_scope)
    i, src = _info(s), s.get(ASKED) or s
    return {"client": (i["socket"], 1) if i else tuple(src.get("client") or ("", 0)),
            "scheme": (i or src).get("scheme") or "http",
            "headers": [(k, v) for k, v in (i or src).get("headers") or []
                        if k.lower() in (b"host", b"origin", b"sec-fetch-site")
                        or is_forwarding(k.decode("latin-1").lower())]}


def seen_as(request, cfg) -> dict:
    """How the router takes this same request once `cfg` is saved and in use (after the restart it
    may need): {client, unknown, https, via}. Read from the socket and the headers, never from what
    today's settings made of them."""
    a = asked(request)
    socket, scheme = a["client"][0], a["scheme"]
    if server_rewrote(request):            # uvicorn believes programs on this machine only
        socket, scheme = "127.0.0.1", "http"
    got = resolve({"client": (socket, 0), "headers": a["headers"]}, networks(cfg))
    https = scheme in ("https", "wss")
    if got and got["https"] is not None:
        https = got["https"]
    return {"client": got["client"] if got else socket, "via": got is not None,
            "unknown": got is not None and not got["client"], "https": https}


def has_forwarding(request_or_scope) -> bool:
    """The request carried a header a proxy adds, whoever wrote it."""
    return any(is_forwarding(k.decode("latin-1").lower()) for k, _ in _headers(request_or_scope))


def other_proxy(request_or_scope, cfg) -> bool:
    """The request came through a proxy that is not a trusted one, so its address says nothing about
    who called."""
    # a proxy's headers on a request that no trusted proxy brought: the address is the proxy's own
    # (the headers as they came, before a trusted proxy's were taken out)
    came = _headers(request_or_scope)
    if not via_proxy(request_or_scope):
        return any(is_forwarding(k.decode("latin-1").lower()) for k, _ in came)
    # ... and behind a trusted one: the caller's own address is the only entry it adds. A second one
    # that is no trusted proxy is another proxy in front of it (a tunnel on the home network), and
    # the address is that one's.
    nets = networks(cfg)
    hops = [_entry(e) for e in _values(came, b"x-forwarded-for")]
    return sum(1 for ip in hops if ip is None or not any(ip in n for n in nets)) > 1


def own_origin(request_or_scope) -> str:
    """The public address, for a request that came in on it (through the trusted proxy); else ""."""
    return _info(request_or_scope).get("public") or "" if via_proxy(request_or_scope) else ""


def base_url(request) -> str:
    """The address this request reached the router on, for links to it (no trailing slash)."""
    return own_origin(request) or str(request.base_url).rstrip("/")


# ------------------------------------------------------------------------------ the log

def note_change(svc, by: str = "") -> None:
    """Log a trusted proxy or public address that is not the one last logged, whatever changed it
    (the page, a restore, an edit of config.yaml: called at the start and after every save)."""
    sec = svc.config_store.config.secrets
    now = {"trusted proxy": ", ".join(sec.trusted_proxies), "public address": sec.public_url}
    old = json.loads(svc.db.kv_get("proxy_settings") or "{}")
    changed = [k for k in now if now[k] != (old.get(k) or "")]
    for k in changed:
        svc.db.log_event("warning", "secrets", f"{k} set to {now[k] or 'none'} (was "
                         f"{old.get(k) or 'none'}) by {by or 'an edit of config.yaml'}")
    if changed:
        svc.db.kv_set("proxy_settings", json.dumps(now))


def watch(svc) -> None:
    """Note every change of the two settings."""
    def saved(_before, _after):
        from .client_auth import current
        note_change(svc, str(current().get("client_id") or "the router"))
    try:
        note_change(svc)
    except Exception:                                            # noqa: BLE001
        log.exception("noting the reverse proxy settings")
    svc.config_store.on_saved = getattr(svc.config_store, "on_saved", [])
    svc.config_store.on_saved.append(saved)
