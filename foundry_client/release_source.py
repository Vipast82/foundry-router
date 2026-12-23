"""Where this PC reads Foundry's releases from (v0.181.361, phase 8 R4).

The router says it (GET /v1/foundry/release-source, contract foundry.release-source.v1): GitHub,
a copy on the LAN's git server (Forgejo), or both. While the list is GitHub's default repository
only, the client's requests and git commands are the ones it always made (`plain`).

    SourceList.refresh()   read the router's list (an open route). Over https with the certificate
                           pinned, or trusted by this PC, this client's router key goes with it
                           (v0.181.363): the router gives the LAN copy's read account only to a
                           caller with a key. Never else
    SourceList.sources()   what to use now: client.update_repo when it is not the default, else
                           the read or saved list, else GitHub
    SourceList.note        "" or why part of the list is not used

Trust: a source other than GitHub's default repository counts only when the list came from the
router's https address with its certificate pinned (client.router_https and router_fingerprint),
an https router with a certificate this PC trusts, or an enrolment answer read over either.
Such a list is kept in release-sources.json, in the client's settings folder (this user's own),
for when the router is down. From plain http everything else is dropped with a note, a router on
this machine included: while it is down, any local account can answer on its port.

The LAN server is read only over https pinned to its certificate's SHA-256. Another certificate
raises PinMismatch, never Unreachable: the callers stop on it and change nothing. The server's
read-only account (read_user, read_token) goes only into a request header, or for git into
environment settings bound to the repository's URL: never into argv, a log, an event or an error.
"""
from __future__ import annotations

import base64
import contextlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import ssl
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional

import foundry_platform as _plat

from .slot_lanes_key import PinnedHTTPS

CONTRACT = "foundry.release-source.v1"
ROUTE = "/v1/foundry/release-source"
DEFAULT_REPO = "Vipast82/foundry-router"
GITHUB = "https://github.com"                    # tests point these two at a local server
GITHUB_API = "https://api.github.com"
SAVED_FILE = "release-sources.json"
MAX_BODY = 1 << 20                               # the router's list, a release answer, the sums
LIST_TIMEOUT = 10.0
READ_TIMEOUT = 15.0
UA = "foundry-client"
NOT_JSON = (ValueError, RecursionError)          # what json.loads raises on a hostile answer
SIGN_IN = "the LAN copy needs a sign-in to read"

_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
_HOST_RE = re.compile(r"\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_USER_RE = re.compile(r"[A-Za-z0-9._-]{1,40}")
_TOKEN_RE = re.compile(r"[A-Za-z0-9]{20,128}")


class PinMismatch(Exception):
    """The LAN server showed another certificate than the pinned one. Not an OSError, so no
    "cannot reach it" handler can take it for an unreachable server."""


class Unreachable(Exception):
    """A source that gave no usable answer; str(e) says why."""


def repo_ok(repo) -> bool:
    r = repo if isinstance(repo, str) else ""
    return bool(_REPO_RE.fullmatch(r)) and not r.endswith(".git") and ".." not in r \
        and r.split("/")[1] != "."


def host_ok(url) -> bool:
    """https://<host>[:<port>] and nothing else."""
    m = re.fullmatch(r"https://([^/?#@\s]+?)(?::(\d{1,5}))?", url if isinstance(url, str) else "")
    if not m or not _HOST_RE.fullmatch(m.group(1)):
        return False
    return m.group(2) is None or 1 <= int(m.group(2)) <= 65535


def oneline(text, n: int = 300) -> str:
    """Remote or tool text on one line, printable and cut."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", str(text or "")).strip()[:n]


@dataclass(frozen=True)
class Source:
    id: str                                      # "github" | "local"
    kind: str                                    # "github" | "forgejo"
    repo: str                                    # owner/repo
    host: str = ""                               # forgejo: https://host[:port]
    cert_sha256: str = ""
    read_user: str = field(default="", repr=False)
    read_token: str = field(default="", repr=False)
    override: bool = False                       # client.update_repo, set by hand on this PC

    @property
    def local(self) -> bool:
        return self.kind != "github"

    @property
    def label(self) -> str:
        return f"the LAN copy ({self.host})" if self.local else "GitHub"

    def _web(self) -> str:
        return f"{self.host if self.local else GITHUB}/{self.repo}"

    def git_url(self) -> str:
        return self._web() + ".git"

    def latest_api(self) -> str:
        base = f"{self.host}/api/v1" if self.local else GITHUB_API
        return f"{base}/repos/{self.repo}/releases/latest"

    def releases_page(self) -> str:
        return self._web() + "/releases"

    def asset_url(self, release: str, name: str) -> str:
        return f"{self._web()}/releases/download/v{release}/{name}"

    def auth(self) -> str:
        """The Authorization header's value for the read-only account, "" without one."""
        if not (self.read_user and self.read_token):
            return ""
        pair = f"{self.read_user}:{self.read_token}".encode("ascii")
        return "Basic " + base64.b64encode(pair).decode("ascii")

    def clean(self, text) -> str:
        """`text` without the read account's token, plain or as it stands in the header."""
        t = str(text or "")
        if self.auth():
            t = t.replace(self.auth()[6:], "[secret]").replace(self.read_token, "[secret]")
        return t

    def entry(self) -> dict:
        """The contract's shape, as the saved file keeps it."""
        e = {"id": self.id, "kind": self.kind, "repo": self.repo, "git_url": self.git_url(),
             "cert_sha256": self.cert_sha256}
        if self.read_token:
            e.update(read_user=self.read_user, read_token=self.read_token)
        return e


def github(repo: str = "", override: bool = False) -> Source:
    return Source("github", "github", repo or DEFAULT_REPO, override=override)


def override_of(cfg: dict) -> Optional[Source]:
    """client.update_repo when it is not the default: it wins over the router's list."""
    repo = str((cfg.get("client") or {}).get("update_repo") or "").strip("/")
    return github(repo, override=True) if repo and repo != DEFAULT_REPO else None


def plain(sources: list) -> bool:
    """GitHub's default repository only, or this PC's own override: everything as before R4."""
    return len(sources) == 1 and not sources[0].local and \
        (sources[0].override or sources[0].repo == DEFAULT_REPO)


def trusted_router(url: str) -> bool:
    """May this router's list name something else than the default repository: only over https."""
    try:
        u = urllib.parse.urlsplit(str(url or ""))
        return u.scheme == "https" and bool(u.hostname)
    except ValueError:
        return False


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def _entry(e, trusted: bool) -> tuple:
    """(Source or None, note) of one entry of the list."""
    if not isinstance(e, dict):
        return None, "an entry of the release source list cannot be read"
    sid, kind, repo = e.get("id"), e.get("kind"), e.get("repo")
    if (sid, kind) not in (("github", "github"), ("local", "forgejo")) or not repo_ok(repo):
        return None, "an entry of the release source list is not a source this client knows"
    if sid == "github":
        if repo != DEFAULT_REPO and not trusted:
            return None, (f"the router's list names the GitHub repository {repo}, but it was read "
                          f"over plain http: {DEFAULT_REPO} is used")
        return github(repo), ""
    url, tail = e.get("git_url"), f"/{repo}.git"
    host = url[:-len(tail)] if isinstance(url, str) and url.endswith(tail) else ""
    cert = e.get("cert_sha256")
    if not host_ok(host) or not isinstance(cert, str) or not _HEX64.fullmatch(cert):
        return None, "the LAN copy in the release source list has no usable address or certificate"
    if not trusted:
        return None, (f"the router's list names a LAN copy ({host}), but it was read over plain "
                      "http: only GitHub is used (Settings, Updates: the router's https address)")
    user, token, note = e.get("read_user") or "", e.get("read_token") or "", ""
    if (user or token) and not (isinstance(user, str) and _USER_RE.fullmatch(user)
                                and isinstance(token, str) and _TOKEN_RE.fullmatch(token)):
        user = token = ""
        note = "the LAN copy's read account in the release source list is not usable: not used"
    return Source("local", "forgejo", repo, host=host, cert_sha256=cert.lower(), read_user=user,
                  read_token=token), note


def parse(doc, trusted: bool) -> tuple:
    """(sources, notes). No sources at all = the document is not a release source list; a list
    whose every entry was dropped is GitHub's default repository."""
    rows = doc.get("sources") if isinstance(doc, dict) else None
    if not isinstance(rows, list) or doc.get("contract") != CONTRACT or not 1 <= len(rows) <= 2:
        return [], ["the router's release source list cannot be read"]
    out, notes = [], []
    for e in rows:
        src, note = _entry(e, trusted)
        if src and any(s.id == src.id for s in out):
            src, note = None, f"the release source list names {src.id} twice"
        if src:
            out.append(src)
        if note:
            notes.append(note)
    return out or [github()], notes


# ----------------------------------------------------------------------------- reads

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None                              # the 3xx answer itself comes back as an error


class _PinnedRouter(PinnedHTTPS):
    def mismatch(self, got: str) -> Exception:
        return PinMismatch(f"the router at {self.host}:{self.port} showed a certificate (SHA-256 "
                           f"{got}) that is not the one in client.router_fingerprint")


def read_list(url: str, fingerprint: str = "", key: str = "") -> tuple:
    """(status, document or None, error) of the router's list. No redirect is followed (an https
    router must not send us to plain http); status 0 = no answer. With a fingerprint the router's
    certificate must be that one, else PinMismatch; without one it must pass this PC's normal check.
    `key` is sent only over https, after that check."""
    if fingerprint:
        u = urllib.parse.urlsplit(url)
        c = _PinnedRouter(u.hostname, u.port or 443, fingerprint, LIST_TIMEOUT)
        try:
            c.request("GET", u.path, headers={"User-Agent": UA, "Accept": "application/json",
                                              **({"Authorization": "Bearer " + key} if key
                                                 else {})})
            r = c.getresponse()
            if r.status != 200:
                return r.status, None, f"HTTP {r.status}"
            return r.status, json.loads(_drain(r, time.monotonic() + LIST_TIMEOUT)), ""
        except (OSError, http.client.HTTPException, *NOT_JSON, Unreachable) as e:
            return 0, None, oneline(e) or type(e).__name__
        finally:
            c.close()
    try:
        handlers: list = [_NoRedirect()]
        if _loopback(urllib.parse.urlsplit(url).hostname or ""):
            handlers.append(urllib.request.ProxyHandler({}))  # never this machine through a proxy
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        if key and url.lower().startswith("https://"):
            req.add_header("Authorization", "Bearer " + key)
        with urllib.request.build_opener(*handlers).open(req, timeout=LIST_TIMEOUT) as r:
            raw = _drain(r, time.monotonic() + LIST_TIMEOUT)
            return r.status, json.loads(raw), ""
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, None, f"HTTP {e.code}"
    except (OSError, http.client.HTTPException, *NOT_JSON, Unreachable) as e:
        return 0, None, oneline(getattr(e, "reason", e)) or type(e).__name__


def _drain(r, deadline: float) -> bytes:
    """The body, at most MAX_BODY, before the deadline (one socket read at a time)."""
    buf = bytearray()
    while True:
        if time.monotonic() > deadline:
            raise Unreachable("no answer within the time allowed")
        chunk = r.read1(65536)
        if not chunk:
            if getattr(r, "length", None):       # read1 does not raise on a body cut short
                raise Unreachable("the answer was cut off")
            return bytes(buf)
        buf += chunk
        if len(buf) > MAX_BODY:
            raise Unreachable("the answer is too large")


class _Pinned(PinnedHTTPS):
    def mismatch(self, got: str) -> Exception:
        return PinMismatch(f"the git server {self.host}:{self.port} of the LAN copy showed a "
                           f"certificate (SHA-256 {got}) that is not the pinned one ({self.want})")


def _connection(src: Source, timeout: float) -> _Pinned:
    u = urllib.parse.urlsplit(src.host)
    return _Pinned(u.hostname, u.port or 443, src.cert_sha256, timeout)


def certificate(src: Source) -> bytes:
    """The LAN server's certificate (DER) from a pinned handshake."""
    c = _connection(src, READ_TIMEOUT)
    try:
        c.connect()
        return c.sock.getpeercert(binary_form=True)
    except (OSError, http.client.HTTPException) as e:
        raise Unreachable(oneline(e) or type(e).__name__) from None
    finally:
        c.close()


def _read_local(src: Source, url: str, accept: str) -> tuple:
    deadline = time.monotonic() + 2 * READ_TIMEOUT             # every hop and the body together
    headers = {"User-Agent": UA, "Accept": accept}
    if src.auth():
        headers["Authorization"] = src.auth()
    cur = url
    for _ in range(5):
        left = deadline - time.monotonic()
        if left <= 0:
            raise Unreachable("no answer within the time allowed")
        c = _connection(src, min(READ_TIMEOUT, left))
        try:
            c.request("GET", cur[len(src.host):], headers=headers)
            r = c.getresponse()
            if r.status in (401, 403):
                raise Unreachable(SIGN_IN)
            loc = r.getheader("Location")
            if r.status not in (301, 302, 303, 307, 308) or not loc:
                return r.status, _drain(r, deadline)
            cur = urllib.parse.urljoin(cur, loc)
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise Unreachable(src.clean(oneline(e)) or type(e).__name__) from None
        finally:
            c.close()
        if not cur.startswith(src.host + "/"):
            raise Unreachable("a redirect to another server (only the pinned one is read)")
        if cur.split("?")[0].rstrip("/").endswith("/user/login"):
            raise Unreachable(SIGN_IN)
    raise Unreachable("too many redirects")


def read(src: Source, url: str, accept: str = "*/*") -> tuple:
    """(status, bytes) of one of the source's own URLs. Raises Unreachable, or PinMismatch."""
    if src.local:
        return _read_local(src, url, accept)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    try:
        with urllib.request.urlopen(req, timeout=READ_TIMEOUT) as r:
            return r.status, _drain(r, time.monotonic() + 2 * READ_TIMEOUT)
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, b""
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise Unreachable(oneline(getattr(e, "reason", e)) or type(e).__name__) from None


# ----------------------------------------------------------------------------- git

# no prompt and no credential window: an empty GIT_ASKPASS also switches core.askPass and
# SSH_ASKPASS off. LC_ALL: git's errors are read in release_git.py
NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "GCM_INTERACTIVE": "never",
             "LC_ALL": "C",
             # a server that stalls is given up by git itself, so the next source is tried
             "GIT_HTTP_LOW_SPEED_LIMIT": "1000", "GIT_HTTP_LOW_SPEED_TIME": "60"}
# what would switch the certificate check off, point it elsewhere, or print request headers
_DROP = ("GIT_SSL_NO_VERIFY", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH", "GIT_SSL_VERSION",
         "GIT_CURL_VERBOSE", "GIT_CONFIG_PARAMETERS")


@contextlib.contextmanager
def git_env(src: Source):
    """The environment changes for one git command that reads `src` ({name: value, or None to
    remove it}). For the LAN copy git trusts exactly the pinned certificate: it is read in a
    pinned handshake and given to git as its only CA, in a private temp folder removed after."""
    if not src.local:
        yield dict(NO_PROMPT)
        return
    pem = ssl.DER_cert_to_PEM_cert(certificate(src))
    tmp = tempfile.mkdtemp(prefix="foundry-lan-")             # this user only
    try:
        ca, none = os.path.join(tmp, "ca.pem"), os.path.join(tmp, "none")
        os.mkdir(none)
        with open(ca, "x", encoding="ascii", newline="\n") as f:
            f.write(pem)
        # bound to the repository's own URL: the closest match wins, so this PC's own git
        # settings for the server cannot weaken it, and the account goes to no other address
        at = f"http.{src.git_url()}."
        kv = [("credential.helper", ""),                      # forget every helper
              (at + "sslCAInfo", ca.replace("\\", "/")),
              (at + "sslCAPath", none.replace("\\", "/")),    # not the system's folder either
              (at + "sslVerify", "true"), (at + "followRedirects", "false"),
              (at + "proxy", ""), (at + "extraHeader", "")]
        if src.auth():
            kv.append((at + "extraHeader", "Authorization: " + src.auth()))
        if _plat.is_windows():
            kv.append((at + "sslBackend", "openssl"))         # schannel ignores sslCAInfo
        env: dict = {k: None for k in (*_DROP, *(k for k in os.environ
                                                 if k.upper().startswith("GIT_TRACE")))}
        env.update(NO_PROMPT)
        try:
            n = max(0, int(os.environ.get("GIT_CONFIG_COUNT") or 0))
        except ValueError:
            n = 0
        for i, (k, v) in enumerate(kv, n):
            env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
        env["GIT_CONFIG_COUNT"] = str(n + len(kv))
        yield env
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ----------------------------------------------------------------------------- the list

class SourceList:
    def __init__(self, cfg_fn: Callable[[], dict], dir_fn: Callable[[], str],
                 get: Callable = read_list, clock: Callable[[], float] = time.time,
                 event: Optional[Callable[[str], None]] = None,
                 key_fn: Optional[Callable[[], str]] = None):
        self.cfg_fn, self.dir_fn, self.get, self.clock = cfg_fn, dir_fn, get, clock
        self.event, self.key_fn = event, key_fn
        self.lock = threading.RLock()
        self._read: tuple = ("", [])             # (router, its list) of the last refresh
        self.note = ""

    def _router(self) -> tuple:
        """(address, its certificate's SHA-256 or ""): the pinned https address when it is set."""
        c = self.cfg_fn().get("client") or {}
        at = str(c.get("router_https") or "").strip().rstrip("/")
        fp = str(c.get("router_fingerprint") or "").replace(":", "").strip().lower()
        if host_ok(at) and _HEX64.fullmatch(fp):
            return at, fp
        return str(c.get("backend_url") or "").rstrip("/"), ""

    def path(self) -> str:
        return os.path.join(self.dir_fn(), SAVED_FILE)

    def refresh(self) -> list:
        """Read the router's list once; what to use now."""
        if override_of(self.cfg_fn()):
            self._say([])
            return self.sources()
        router, pin = self._router()
        why = ""
        try:
            key = self._key() if pin or trusted_router(router) else ""
            status, doc, err = self.get(router + ROUTE, *([pin] if pin or key else []),
                                        *([key] if key else []))
            if key and status == 401:            # a key this router does not know: as without one
                status, doc, err = self.get(router + ROUTE, *([pin] if pin else []))
            if pin and status not in (200, 404):
                why = f"the router's https address {router} did not answer ({err})"
        except PinMismatch as e:
            status, doc, why = 0, None, str(e)
        trusted = trusted_router(router)
        got, notes = parse(doc, trusted) if status == 200 else ([], [])
        if status == 404:                        # an older router
            got = [github()]
        with self.lock:
            if got:
                if trusted:
                    self._save(router, got)
                self._read = (router, got)
            elif self._read[0] != router:        # no answer: what this router said before
                self._read = (router, self._load(router))
            if why:
                self._say([f"{why}: the release sources it named before are used, else GitHub"])
            elif status in (200, 404):
                self._say(notes)
        return self.sources()

    def _key(self) -> str:
        """This client's router key, when it can go into a header; "" without one."""
        try:
            key = str(self.key_fn() or "") if self.key_fn else ""
        except Exception:                                        # noqa: BLE001  a locked keyring
            return ""
        return key if re.fullmatch(r"[\x21-\x7e]{1,500}", key) else ""

    def seed(self, doc, at: str = "") -> None:
        """The enrolment answer's list, read over https at the address this client now has (its
        certificate pinned or trusted): used (with the LAN copy's read account) until the router is
        read again. `at`: where it was read; another address than this client's own is left out."""
        router, pin = self._router()
        ok = (pin or trusted_router(router)) and at.rstrip("/") in ("", router)
        got = parse(doc, True)[0] if ok else []
        if got:
            with self.lock:
                self._save(router, got)
                self._read = (router, got)

    def sources(self) -> list:
        own = override_of(self.cfg_fn())
        if own:
            return [own]
        router = self._router()[0]
        with self.lock:
            if self._read[0] == router:
                return list(self._read[1]) or [github()]
        return self._load(router) or [github()]

    def _say(self, notes: list) -> None:
        note = "; ".join(notes)
        new, self.note = note != self.note, note
        if new and note and self.event:
            self.event(note)

    def _load(self, router: str) -> list:
        """The saved list, when it is this router's and came over a trusted channel."""
        try:
            with open(self.path(), encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, *NOT_JSON):
            return []
        if not isinstance(d, dict) or d.get("router") != router or not trusted_router(router):
            return []
        return parse({"contract": CONTRACT, "sources": d.get("sources")}, True)[0]

    def _save(self, router: str, sources: list) -> None:
        """Private (it may hold the LAN copy's read account) and whole; only when it changed."""
        if self._load(router) == sources:
            return
        p = self.path()
        tmp = f"{p}.{os.getpid()}.tmp"
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with contextlib.suppress(FileNotFoundError):
                os.remove(tmp)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump({"router": router, "at": self.clock(),
                           "sources": [s.entry() for s in sources]}, f, indent=1)
            os.replace(tmp, p)
        except OSError:
            pass                                 # used from memory until the next read
