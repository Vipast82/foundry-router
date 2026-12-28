"""The release copy job (phase 8 R3, v0.181.359; D38): the router copies Foundry-Router's GitHub
releases to the LAN git server the Releases card's local fields name. It copies and never
rebuilds. Machines read the LAN copy only while Both is in effect (release_source.py).

    ready(svc)            (ok, code, text): the three local fields saved and valid, the URL an
                          enrolled git server's with the same fingerprint, its admin token readable
    start(svc, tags, by)  one copy at a time, in a daemon thread ({"started": True} or a refusal)
    auto(svc)             the hourly check (release_copy_auto on): copies what the LAN lacks
    view(svc)             the `copy` part of GET /admin/api/releases

One tag T (vX.Y.Z): GitHub's release (from v0.181.358 on, one without ASSETS.SHA256SUMS is still
being built: `waiting`, nothing uploaded, tried again next hour) and the tag's commit; the sums
files checked before the git server is touched (both .sig files, their @release / @file lines,
the signed @commit equal to the tag's, every client file listed in ASSETS.SHA256SUMS, a .sig
required from sshsig.SIGS_FROM on); the LAN code mirror of
https://github.com/<repo> (made as a pull mirror under the local repository's owner, an org made
when the owner does not exist; a repository that is not that mirror is never touched); its sync
until the LAN tag is GitHub's commit; the LAN release (made when missing, never edited); then the
assets: every other asset by name, then ASSETS.SHA256SUMS.sig, ASSETS.SHA256SUMS, SHA256SUMS.sig
and SHA256SUMS last, so a LAN release with GitHub's SHA256SUMS is a complete copy. An asset the
LAN has with the same size (the four sums files: the same bytes) is skipped; one of another size
is deleted and uploaded again. Every download comes from GitHub hosts only (https, at most 5
redirects, 1 GiB, the size GitHub gives) into a private temp folder under the router's data dir,
removed afterwards; every LAN call goes over HTTPS pinned to the git server's certificate with
the router-held admin token, which never leaves the calls (no event, alert, kv, answer or log).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import math
import re
import shutil
import ssl
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Optional

from . import git_repos as GR
from . import git_servers as GS
from . import release_source as RS
from .git_servers import GitServerError

log = logging.getLogger(__name__)

AUTO_KEY = "release_copy_auto"
STATE_KV = "release_copy_state"
LAST_KV = "release_copy_last"
BEHIND_KV = "release_copy_behind"          # the tag the behind alert names
AUTO_LAST_KV = "release_copy_auto_last"    # the hourly check's last outcome {at, outcome}
EV_STARTED, EV_DONE, EV_FAILED = "release_copy_started", "release_copy_done", "release_copy_failed"
EV_WAITING = "release_copy_waiting"
ASSETS_FROM = (0, 181, 358)                 # from this release GitHub publishes ASSETS.SHA256SUMS
ALERT_KIND = "release_copy"
ALERT_FAILED = "release_copy_failed:"      # + tag
ALERT_BEHIND = "release_copy_behind"
TAG_RE = re.compile(r"^v[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$")
NAME_RE = re.compile(r"^[A-Za-z0-9._+-]{1,200}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SUMS_ORDER = ("ASSETS.SHA256SUMS.sig", "ASSETS.SHA256SUMS", "SHA256SUMS.sig", "SHA256SUMS")
GH_API = "https://api.github.com"
GH_HOSTS = ("github.com", "api.github.com", "objects.githubusercontent.com",
            "release-assets.githubusercontent.com")
MAX_REDIRECTS = 5
SMALL_CAP = 1_000_000                       # a sums file, a .sig, an API answer
ASSET_CAP = 1 << 30                         # 1 GiB per asset
DISK_SPARE = 1 << 30                        # free space kept beyond the asset's size
ASSET_DEADLINE = 1800.0                     # one asset's download, and its upload's timeout
API_TIMEOUT = 60.0
MIGRATE_TIMEOUT = 1800.0
SYNC_POLL = 10.0
SYNC_WAIT = 600.0
FAIL_WAIT = 6 * 3600                        # auto: a failed tag waits this long
BEHIND_AFTER = 24 * 3600
BIG_MB = 100                                # a 500 or a broken upload above this names MAX_SIZE
MAX_LAST = 20
START_WAIT = 3.0                            # start() waits this long for the lock
AUTO_BOUND = 900.0                          # the hourly loop waits this long for auto()
MAX_RUN = 4 * 3600                          # one copy stops at the next asset after this
STOPPED = "stopped part way (the router restarted)"
PIN_TEXT = "not the pinned one"             # git_servers.PinnedHTTPS's own error
NOT_READY_STATUS = {"no_local_source": 409, "not_enrolled": 409, "fingerprint_differs": 409,
                    "secrets_locked": 503, "no_token": 503}

_LOCK = threading.Lock()                    # one copy at a time (non-blocking)
_THREAD: Optional[threading.Thread] = None


class CopyError(Exception):
    """`missing`: GitHub has no such release (404); `waiting`: GitHub is still building it."""

    def __init__(self, message: str, step: str = "", missing: bool = False,
                 waiting: bool = False):
        super().__init__(message)
        self.step = step
        self.missing = missing
        self.waiting = waiting


def _ver(tag) -> Optional[tuple]:
    """(x, y, z) of "vX.Y.Z" or "X.Y.Z"; None for anything else."""
    t = str(tag or "")
    t = t[1:] if t.startswith("v") else t
    if not re.fullmatch(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", t):
        return None
    return tuple(int(x) for x in t.split("."))


def _q(s: str) -> str:
    return urllib.parse.quote(str(s), safe="")


def _show(s, cap: int = 120) -> str:
    """Remote text shown back: printable, cut."""
    return "".join(ch for ch in str(s or "") if ch.isprintable())[:cap]


def _mb(n: int) -> int:
    return max(1, math.ceil(int(n) / 1048576))


def _size_text(n: int) -> str:
    return f"{_mb(n)} MB" if int(n) >= 1048576 else f"{int(n)} bytes"


def auto_on(cfg) -> bool:
    return getattr(getattr(cfg, "releases", None), AUTO_KEY, False) is True


# ----------------------------------------------------------------------------- ready

def _enrolled_row(svc, url: str) -> Optional[dict]:
    want = str(url or "").rstrip("/").lower()
    try:
        rows = GS.store_svc(svc).list()
    except Exception:                                            # noqa: BLE001
        return None
    for r in rows:
        if r.get("enrolled_ts") and str(r.get("url") or "").rstrip("/").lower() == want:
            return r
    return None


def _target(svc) -> tuple:
    """(local source, enrolled row) or raises CopyError(code) without touching the token."""
    cfg = svc.config_store.config
    lo = RS._local(RS.selected(cfg))
    if lo is None:
        raise CopyError("save the local source (URL, repository, fingerprint) first",
                        "no_local_source")
    row = _enrolled_row(svc, lo.host)
    if row is None:
        raise CopyError(f"enrol the git server at {lo.host} on Access → Git servers first (the "
                        "copy uses its router-held admin token)", "not_enrolled")
    if GS.norm_fp(row.get("tls_fingerprint")).lower() != lo.cert_sha256:
        raise CopyError(f"the saved local certificate SHA-256 differs from the record of git "
                        f"server {row['name']} ({lo.host}): fill the local fields from it again",
                        "fingerprint_differs")
    return lo, row


def _token_state(svc, row: dict) -> tuple:
    """(code, text) of the admin token without reading its value ("" when it is there)."""
    st = svc.secret_store
    try:
        if st.state() != "unlocked":
            return "secrets_locked", ("the secret store is locked: unlock it on Access → Secrets "
                                      "(the copy uses the git server's admin token)")
        m = st.meta(GS.ROUTER_GROUP, GS.token_secret_name(row["name"]))
        if not m.get("set"):
            raise ValueError
    except Exception:                                            # noqa: BLE001
        return "no_token", f"no admin token is stored for {row['name']}: enrol it again"
    return "", ""


def ready(svc, read_token: bool = True) -> tuple:
    """(ok, code, text). With read_token the admin token is read (git_repos._admin_token; the
    copy itself); without it (the card's view) only whether it is there."""
    try:
        lo, row = _target(svc)
    except CopyError as e:
        return False, e.step, str(e)
    if read_token:
        try:
            GR._admin_token(svc, row["name"])
        except GitServerError as e:
            return False, e.code, str(e)
    else:
        code, text = _token_state(svc, row)
        if code:
            return False, code, text
    return True, "", f"copies to {lo.repo} on git server {row['name']} ({lo.host})"


# ----------------------------------------------------------------------------- GitHub reader

def _gh_host_ok(host: str) -> bool:
    h = str(host or "").lower().rstrip(".")
    return h in GH_HOSTS or h.endswith(".githubusercontent.com")


def _gh_connect(host: str, port: int, timeout: float):
    """An HTTPS connection to a GitHub host, certificates checked (tests replace this)."""
    return http.client.HTTPSConnection(host, port, timeout=timeout,
                                       context=ssl.create_default_context())


def _gh_open(url: str, accept: str, deadline: float, step: str = "github"):
    """(response, connection) for url, following at most MAX_REDIRECTS redirects to GitHub hosts
    only, https only. The caller reads the body and closes the connection."""
    cur = url
    for _hop in range(MAX_REDIRECTS + 1):
        try:
            u = urllib.parse.urlsplit(cur)
            port = u.port or 443
        except ValueError:
            raise CopyError("GitHub sent a redirect to a bad address", step) from None
        if u.scheme != "https" or not u.hostname or u.username or u.password \
                or not _gh_host_ok(u.hostname):
            raise CopyError(f"GitHub sent a redirect to {_show(u.hostname or cur, 100)}, a host "
                            "the copy does not read (only github.com and its download hosts)",
                            step)
        left = deadline - time.monotonic()
        if left <= 0:
            raise CopyError("GitHub did not answer within the time allowed", step)
        c = _gh_connect(u.hostname, port, min(API_TIMEOUT, left))
        try:
            c.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""),
                      headers={"Host": u.hostname if port == 443 else f"{u.hostname}:{port}",
                               "Accept": accept, "User-Agent": "foundry-router"})
            r = c.getresponse()
        except (OSError, http.client.HTTPException) as e:
            c.close()
            raise CopyError(f"GitHub could not be reached ({type(e).__name__})", step) from None
        if r.status in (301, 302, 303, 307, 308):
            loc = r.getheader("Location")
            c.close()
            if not loc:
                raise CopyError(f"GitHub sent HTTP {r.status} with no address", step)
            cur = urllib.parse.urljoin(cur, loc)
            continue
        return r, c
    raise CopyError(f"GitHub sent more than {MAX_REDIRECTS} redirects", step)


def _read_capped(r, cap: int, deadline: float, step: str, what: str, out=None) -> bytes:
    """The body, one socket read at a time, within the deadline and the cap (into `out` when
    given, then b"")."""
    buf = bytearray()
    n = 0
    while True:
        if time.monotonic() > deadline:
            raise CopyError(f"{what}: no answer within the time allowed", step)
        try:
            chunk = r.read1(1 << 20)
        except (OSError, http.client.HTTPException) as e:
            raise CopyError(f"{what}: the download broke ({type(e).__name__})", step) from None
        if not chunk:
            break
        n += len(chunk)
        if n > cap:
            raise CopyError(f"{what}: more than {_size_text(cap)}, over the limit", step)
        if out is not None:
            out.write(chunk)
        else:
            buf += chunk
    return bytes(buf)


def _gh_bytes(url: str, accept: str = "application/octet-stream", cap: int = SMALL_CAP,
              timeout: float = API_TIMEOUT, step: str = "github") -> tuple:
    """(status, body) of a small GitHub read (an API answer, a sums file, a .sig)."""
    deadline = time.monotonic() + timeout
    r, c = _gh_open(url, accept, deadline, step)
    try:
        if r.status != 200:
            return r.status, b""
        return 200, _read_capped(r, cap, deadline, step, "GitHub's answer")
    finally:
        c.close()


def _gh_json(path: str) -> tuple:
    st, body = _gh_bytes(GH_API + path, "application/vnd.github+json")
    if st != 200:
        return st, None
    try:
        return 200, json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise CopyError("GitHub's answer is not JSON", "github") from None


def _gh_refused(st: int, what: str) -> CopyError:
    hint = " (a rate limit?)" if st in (403, 429) else ""
    return CopyError(f"GitHub answered HTTP {st} for {what}{hint}", "github")


def _release_of(data, tag: str) -> dict:
    """A GitHub release answer checked: {tag, name, prerelease, published_at, html_url,
    assets: [{name, size, url}]}. A draft is no release; a bad asset name fails the tag."""
    if not isinstance(data, dict) or data.get("draft") is True:
        raise CopyError(f"GitHub has no release {tag}", "github")
    if str(data.get("tag_name") or "") != tag:
        raise CopyError(f"GitHub answered another release for {tag}", "github")
    assets = []
    for a in data.get("assets") or []:
        name = a.get("name") if isinstance(a, dict) else None
        # only dots, or a trailing dot (Windows trims it), is no name either
        if not isinstance(name, str) or not NAME_RE.fullmatch(name) or name.endswith("."):
            raise CopyError(f"GitHub release {tag} has an asset name the copy refuses "
                            f"({_show(name, 60)!r}): nothing is uploaded", "github")
        size, url = a.get("size"), a.get("browser_download_url")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0 \
                or not isinstance(url, str) or not url.startswith("https://"):
            raise CopyError(f"GitHub release {tag}: asset {name} has no size or download address",
                            "github")
        assets.append({"name": name, "size": size, "url": url})
    if len({a["name"] for a in assets}) != len(assets):
        raise CopyError(f"GitHub release {tag} names an asset twice", "github")
    return {"tag": tag, "name": _show(data.get("name") or tag, 200),
            "prerelease": data.get("prerelease") is True,
            "published_at": str(data.get("published_at") or ""),
            "html_url": _show(data.get("html_url") or "", 300), "assets": assets}


def gh_release(repo: str, tag: str) -> dict:
    st, data = _gh_json(f"/repos/{repo}/releases/tags/{_q(tag)}")
    if st == 404:
        raise CopyError(f"not on GitHub yet: GitHub has no release {tag}", "github",
                        missing=True)
    if st != 200:
        raise _gh_refused(st, f"release {tag}")
    return _release_of(data, tag)


def gh_latest(repo: str) -> dict:
    st, data = _gh_json(f"/repos/{repo}/releases/latest")
    if st != 200:
        raise _gh_refused(st, "the newest release") if st != 404 else \
            CopyError("GitHub has no release yet", "github")
    tag = str((data or {}).get("tag_name") or "") if isinstance(data, dict) else ""
    if not TAG_RE.fullmatch(tag):
        raise CopyError(f"GitHub's newest release has a tag that is not vX.Y.Z "
                        f"({_show(tag, 40)!r})", "github")
    return _release_of(data, tag)


def gh_commit(repo: str, tag: str) -> str:
    st, body = _gh_bytes(f"{GH_API}/repos/{repo}/commits/{_q(tag)}",
                         "application/vnd.github.sha", cap=200)
    sha = body.decode("ascii", "replace").strip().lower()
    if st != 200 or not SHA_RE.fullmatch(sha):
        raise CopyError(f"GitHub did not give the commit of {tag}"
                        + (f" (HTTP {st})" if st != 200 else ""), "github")
    return sha


def gh_download(url: str, dest: Path, size: int, step: str, name: str = "") -> str:
    """Stream one asset into dest (1 GiB at most, the size GitHub gives); its SHA-256 hex.
    `name` is the asset's name for the texts (dest is a fixed temp name, never the remote one)."""
    name = name or dest.name
    if size > ASSET_CAP:
        raise CopyError(f"{name} is {_size_text(size)}, over the {_size_text(ASSET_CAP)} "
                        "limit", step)
    deadline = time.monotonic() + ASSET_DEADLINE
    r, c = _gh_open(url, "application/octet-stream", deadline, step)
    h = hashlib.sha256()

    class _W:
        def __init__(self, f):
            self.f, self.n = f, 0

        def write(self, b):
            self.f.write(b)
            h.update(b)
            self.n += len(b)
    try:
        if r.status != 200:
            raise CopyError(f"GitHub answered HTTP {r.status} for {name}", step)
        with open(dest, "wb") as f:
            w = _W(f)
            _read_capped(r, min(ASSET_CAP, size), deadline, step, name, out=w)
    finally:
        c.close()
    if w.n != size:
        raise CopyError(f"{name}: {w.n} bytes downloaded, GitHub gives {size}", step)
    return h.hexdigest()


# ----------------------------------------------------------------------------- the git server

class _Ctx:
    """One copy's target: the enrolled row, the admin token (never shown), the repositories."""

    def __init__(self, svc, row: dict, token: str, lo, gh_repo: str):
        self.svc, self.row, self.token, self.gh_repo = svc, row, token, gh_repo
        self.server = row["name"]
        self.owner, self.repo = lo.repo.split("/", 1)
        self.base = f"/api/v1/repos/{_q(self.owner)}/{_q(self.repo)}"
        self.gh_git = f"https://github.com/{gh_repo}.git"
        self.said = ""                       # the git server's own text of the last refusal
        self.tried: set = set()              # the tags this run copies (or tried to)
        self.deadline = time.monotonic() + MAX_RUN
        self.hide: set = set()               # release_read's own token: never shown either

    def clean(self, text: str) -> str:
        t = str(text or "")
        for s in sorted({self.token, *self.hide}, key=len, reverse=True):
            if len(s) >= 6:
                t = t.replace(s, "[secret]")
        return t

    def api(self, method: str, path: str, body: Optional[dict] = None,
            timeout: float = API_TIMEOUT, step: str = "") -> tuple:
        try:
            return GR.api(self.svc, self.row, method, path, body=body, token=self.token,
                          timeout=timeout)
        except GitServerError as e:
            raise CopyError(self.clean(str(e)), step) from None

    def why(self, st: int, data) -> str:
        """"HTTP <st>"; the server's own message is kept apart (self.said), so the alert can
        quote it last as the server's text."""
        msg = GR._why(st, data, self.token)
        head = f"HTTP {st}"
        self.said = _show(self.clean(msg[len(head) + 2:]), 200) if msg.startswith(head + ": ") \
            else ""
        return head

    def _conn(self, timeout: float):
        u = urllib.parse.urlsplit(self.row["url"])
        return u, GS.PinnedHTTPS(u.hostname, u.port or 443, self.row["tls_fingerprint"], timeout)

    def _connect(self, c, step: str) -> None:
        """Open the pinned connection. Only the pin's own error reads as a certificate problem;
        any other failure here is "cannot reach"."""
        try:
            c.connect()
        except ssl.SSLError as e:
            if PIN_TEXT in str(e):
                raise CopyError(f"{self.server}'s certificate is not the pinned one: enrol it "
                                "again if it was reinstalled", step) from None
            raise CopyError(f"cannot reach {self.server} ({type(e).__name__})", step) from None
        except OSError as e:
            raise CopyError(f"cannot reach {self.server} ({type(e).__name__})", step) from None

    def get_bytes(self, path: str, cap: int, step: str) -> tuple:
        """(status, body) of a raw read (a release asset), redirects only on the same host and
        port, over the pinned connection with the token."""
        base = urllib.parse.urlsplit(self.row["url"])
        cur = path
        for _hop in range(MAX_REDIRECTS + 1):
            u, c = self._conn(API_TIMEOUT)
            try:
                self._connect(c, step)
                c.request("GET", cur, headers={"Authorization": "token " + self.token,
                                               "Accept": "*/*", "User-Agent": "foundry-router"})
                r = c.getresponse()
                loc = r.getheader("Location")
                if r.status in (301, 302, 303, 307, 308) and loc:
                    nxt = urllib.parse.urlsplit(urllib.parse.urljoin(self.row["url"] + cur, loc))
                    if nxt.scheme != "https" or nxt.hostname != base.hostname \
                            or (nxt.port or 443) != (base.port or 443):
                        raise CopyError(f"{self.server} sent a redirect to another host for "
                                        "a release file", step)
                    cur = (nxt.path or "/") + (f"?{nxt.query}" if nxt.query else "")
                    continue
                if r.status != 200:
                    return r.status, b""
                return 200, _read_capped(r, cap, time.monotonic() + API_TIMEOUT, step,
                                         f"{self.server}'s copy")
            except (OSError, http.client.HTTPException) as e:
                # an SSLError after the connect (a closed or broken TLS stream) is no
                # certificate problem: the pin is checked in _connect only
                raise CopyError(f"cannot reach {self.server} ({type(e).__name__})",
                                step) from None
            finally:
                c.close()
        raise CopyError(f"{self.server} sent more than {MAX_REDIRECTS} redirects", step)

    def upload(self, path: str, src: Path, size: int) -> tuple:
        """(status, parsed answer) of a raw-body upload streamed from src. Raises
        ConnectionError on a connection that breaks after it opened (the caller names it; a
        Forgejo refusing a body over MAX_SIZE can close it mid-body, an ssl.SSLEOFError)."""
        u, c = self._conn(ASSET_DEADLINE)
        try:
            self._connect(c, "assets")
            c.putrequest("POST", path)
            for k, v in (("Authorization", "token " + self.token),
                         ("Accept", "application/json"), ("User-Agent", "foundry-router"),
                         ("Content-Type", "application/octet-stream"),
                         ("Content-Length", str(size))):
                c.putheader(k, v)
            c.endheaders()
            with open(src, "rb") as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    c.send(chunk)
            r = c.getresponse()
            raw = r.read(SMALL_CAP)
            try:
                return r.status, json.loads(raw or b"null")
            except (ValueError, RecursionError):
                return r.status, raw.decode("utf-8", "replace")[:300]
        except (OSError, http.client.HTTPException) as e:
            raise ConnectionError(type(e).__name__) from None
        finally:
            c.close()


def _prepare(svc) -> _Ctx:
    lo, row = _target(svc)
    try:
        token = GR._admin_token(svc, row["name"])
    except GitServerError as e:
        raise CopyError(str(e), e.code) from None
    return _Ctx(svc, row, token, lo, RS.github_source(svc.config_store.config).repo)


def _ensure_mirror(ctx: _Ctx) -> bool:
    """The LAN code mirror of the GitHub repository; True when this copy made it."""
    s, d = ctx.api("GET", ctx.base, step="mirror")
    who = f"{ctx.owner}/{ctx.repo} on {ctx.server}"
    if s == 200 and isinstance(d, dict):
        if d.get("mirror") is not True or not GR._same_remote(d.get("original_url"), ctx.gh_git):
            raise CopyError(f"{who} exists and is not a mirror of "
                            f"https://github.com/{ctx.gh_repo}: choose another local repository",
                            "mirror")
        return False
    if s != 404:
        raise CopyError(f"{ctx.server} did not answer for {ctx.owner}/{ctx.repo} "
                        f"({ctx.why(s, d)})", "mirror")
    s, u = ctx.api("GET", f"/api/v1/users/{_q(ctx.owner)}", step="mirror")
    if s == 404:
        s2, o = ctx.api("POST", "/api/v1/orgs", body={"username": ctx.owner,
                                                      "visibility": "public"}, step="mirror")
        if s2 not in (200, 201):
            raise CopyError(f"{ctx.server} did not make the org {ctx.owner} ({ctx.why(s2, o)})",
                            "mirror")
    elif s != 200:
        raise CopyError(f"{ctx.server} could not look up {ctx.owner} ({ctx.why(s, u)})", "mirror")
    body = {"clone_addr": ctx.gh_git, "repo_owner": ctx.owner, "repo_name": ctx.repo,
            "mirror": True, "mirror_interval": GR.intervals(ctx.svc)[1], "private": False,
            "service": "git",
            "description": f"Foundry-Router releases, a mirror of GitHub {ctx.gh_repo}"[:250]}
    try:
        s, m = GR.api(ctx.svc, ctx.row, "POST", "/api/v1/repos/migrate", body=body,
                      token=ctx.token, timeout=MIGRATE_TIMEOUT)
    except GitServerError as e:
        if e.code != "unreachable":
            raise CopyError(ctx.clean(str(e)), "mirror") from None
        # the copy may have gone on after the wait ended: adopt the mirror it made
        s, m = ctx.api("GET", ctx.base, step="mirror")
        if not (s == 200 and isinstance(m, dict) and m.get("mirror") is True
                and GR._same_remote(m.get("original_url"), ctx.gh_git)):
            raise CopyError(ctx.clean(str(e)), "mirror") from None
        s = 201
    if s not in (200, 201):
        raise CopyError(f"{ctx.server} did not make the mirror {ctx.owner}/{ctx.repo} "
                        f"({ctx.why(s, m)})", "mirror")
    return True


def _sleep(s: float) -> None:
    time.sleep(s)


def _lan_tag(ctx: _Ctx, tag: str) -> str:
    s, t = ctx.api("GET", f"{ctx.base}/tags/{_q(tag)}", step="sync")
    if s == 200 and isinstance(t, dict) and isinstance(t.get("commit"), dict):
        return str(t["commit"].get("sha") or "").lower()
    return ""


def _sync(ctx: _Ctx, tag: str, commit: str) -> None:
    if _lan_tag(ctx, tag) == commit:
        return
    s, d = ctx.api("POST", f"{ctx.base}/mirror-sync", timeout=30, step="sync")
    if s not in (200, 202, 204):
        raise CopyError(f"{ctx.server} refused the mirror sync ({ctx.why(s, d)})", "sync")
    deadline = time.monotonic() + SYNC_WAIT
    seen = ""
    while True:
        seen = _lan_tag(ctx, tag)
        if seen == commit:
            return
        if time.monotonic() >= deadline:
            break
        _sleep(SYNC_POLL)
    mins = max(1, round(SYNC_WAIT / 60))
    after = f"{mins} minute" + ("s" if mins != 1 else "")
    if seen:
        raise CopyError(f"the LAN mirror's tag {tag} is commit {seen[:40]}, GitHub's is "
                        f"{commit}: they differ after {after}", "sync")
    raise CopyError(f"the LAN mirror has no tag {tag} after {after}", "sync")


def _lan_release(ctx: _Ctx, tag: str, gh: dict) -> dict:
    from . import __version__
    s, rel = ctx.api("GET", f"{ctx.base}/releases/tags/{_q(tag)}", step="release")
    if s == 404:
        s, rel = ctx.api("POST", f"{ctx.base}/releases", step="release", body={
            "tag_name": tag, "name": gh["name"],
            "body": (f"Copied from GitHub {gh['html_url']} by Foundry-Router v{__version__}. "
                     "Do not edit or add files here: the copy job replaces files that differ."),
            "draft": False, "prerelease": gh["prerelease"]})
        if s not in (200, 201):
            raise CopyError(f"{ctx.server} did not make the release {tag} ({ctx.why(s, rel)})",
                            "release")
    elif s != 200:
        raise CopyError(f"{ctx.server} did not answer for the release {tag} "
                        f"({ctx.why(s, rel)})", "release")
    if not isinstance(rel, dict) or not isinstance(rel.get("id"), int):
        raise CopyError(f"{ctx.server}'s answer for the release {tag} has no id", "release")
    return rel


def _lan_assets(rel: dict) -> dict:
    """{name: [assets of that name]} (a hand-edited LAN release can hold a name twice)."""
    out: dict = {}
    for a in rel.get("assets") or []:
        if isinstance(a, dict) and isinstance(a.get("name"), str):
            out.setdefault(a["name"], []).append(a)
    return out


def _one(lan: dict, name: str) -> Optional[dict]:
    """The LAN asset of that name when there is exactly one."""
    have = lan.get(name) or []
    return have[0] if len(have) == 1 else None


def _reread(ctx: _Ctx, rid: int, step: str) -> dict:
    s, rel = ctx.api("GET", f"{ctx.base}/releases/{rid}", step=step)
    if s != 200 or not isinstance(rel, dict):
        raise CopyError(f"{ctx.server} did not answer for the release ({ctx.why(s, rel)})", step)
    return _lan_assets(rel)


def _lan_file(ctx: _Ctx, tag: str, name: str) -> Optional[bytes]:
    s, b = ctx.get_bytes(f"/{_q(ctx.owner)}/{_q(ctx.repo)}/releases/download/{_q(tag)}/"
                         f"{_q(name)}", SMALL_CAP, "assets")
    return b if s == 200 else None


def _size(a) -> int:
    v = a.get("size") if isinstance(a, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) else -1


def _verify_sig(sums: bytes, sig: Optional[bytes], release: str,
                file: str = "SHA256SUMS") -> dict:
    """{sig, sig_key, sig_reason} of one of GitHub's sums files (SHA256SUMS or
    ASSETS.SHA256SUMS) and its .sig: sshsig over the exact bytes, and the signed @release /
    @file lines, once each (release_source's rule)."""
    from foundry_platform import sshsig
    if sig is None:
        return {"sig": "none", "sig_key": "", "sig_reason": f"no {file}.sig in the release"}
    v = sshsig.verify(sums, sig.decode("utf-8", "replace"))
    out = {"sig": v["status"], "sig_key": v["key"], "sig_reason": _show(v["reason"], 300)}
    if v["status"] in ("valid", "unpinned"):
        at = RS._at_lines(sums.decode("utf-8", "replace"))
        if at.get("@release") != [release] or at.get("@file") != [file]:
            out.update(sig="invalid", sig_reason=RS.SIGNED_FOR_OTHER)
    return out


def _sigs_required(tag: str) -> bool:
    """Once sshsig.SIGS_FROM names a release (R2b), a release from it on must be signed."""
    from foundry_platform import sshsig
    since = _ver(sshsig.SIGS_FROM)
    have = _ver(tag)
    return since is not None and have is not None and have >= since


def _verify(tag: str, gh: dict, small: dict, commit: str, res: dict) -> None:
    """Before anything reaches the git server: both sums files' signatures (a .sig that does
    not verify, or names another release or file, fails; from SIGS_FROM on a missing one fails
    too), the signed @commit equal to GitHub's tag commit, and every client file listed in
    ASSETS.SHA256SUMS."""
    release = tag[1:]
    must = _sigs_required(tag)
    names = {a["name"] for a in gh["assets"]}
    res["sig"] = res["assets_sig"] = "none"
    if must and "SHA256SUMS" not in names:
        raise CopyError(f"GitHub release {tag} has no SHA256SUMS, and releases from "
                        "v" + _sigs_from() + " on must be signed: nothing is copied", "verify")
    for file, key in (("SHA256SUMS", "sig"), ("ASSETS.SHA256SUMS", "assets_sig")):
        if file not in small:
            continue
        v = _verify_sig(small[file], small.get(file + ".sig"), release, file)
        res[key] = v["sig"]
        if key == "sig":
            res["sig_key"] = v["sig_key"]
        if v["sig"] in RS.SIG_PROBLEMS:
            raise CopyError(f"GitHub's {file}.sig for {tag} is {v['sig']} ({v['sig_reason']}): "
                            "nothing is copied", "verify")
        if v["sig"] == "none" and must:
            raise CopyError(f"GitHub release {tag} has no {file}.sig, and releases from "
                            "v" + _sigs_from() + " on must be signed: nothing is copied", "verify")
    if "SHA256SUMS" in small:
        named = RS._at_lines(small["SHA256SUMS"].decode("utf-8", "replace")).get("@commit") or []
        if must and not named:
            raise CopyError(f"GitHub's SHA256SUMS for {tag} has no @commit line, and releases "
                            "from v" + _sigs_from() + " on must name their commit: nothing is "
                            "copied", "verify")
        wrong = [c for c in named if c.lower() != commit]
        if wrong:
            raise CopyError(f"GitHub's SHA256SUMS for {tag} names commit {_show(wrong[0], 64)}, "
                            f"but the tag is commit {commit}: nothing is copied", "verify")
    if "ASSETS.SHA256SUMS" in small:
        acommit = RS._at_lines(small["ASSETS.SHA256SUMS"].decode("utf-8", "replace")) \
            .get("@commit") or []
        wrong = [c for c in acommit if c.lower() != commit]
        if wrong:
            raise CopyError(f"GitHub's ASSETS.SHA256SUMS for {tag} names commit "
                            f"{_show(wrong[0], 64)}, but the tag is commit {commit}: nothing is "
                            "copied", "verify")
        listed = {k for k in RS.parse_sums(small["ASSETS.SHA256SUMS"].decode("utf-8", "replace"))
                  if not k.startswith("@")}
        missing = sorted(n for n in names if n not in SUMS_ORDER and n not in listed)
        if missing:
            raise CopyError(f"GitHub release {tag} has file(s) ASSETS.SHA256SUMS does not list "
                            f"({', '.join(missing[:5])}): nothing is copied", "verify")


def _sigs_from() -> str:
    from foundry_platform import sshsig
    return _show(sshsig.SIGS_FROM, 40)


def _small(gh: dict) -> dict:
    """GitHub's four sums files present in the release, their bytes (1 MB each)."""
    out = {}
    for a in gh["assets"]:
        if a["name"] in SUMS_ORDER:
            if a["size"] > SMALL_CAP:
                raise CopyError(f"{a['name']} is over {_size_text(SMALL_CAP)}", "verify")
            st, b = _gh_bytes(a["url"], step="verify")
            if st != 200:
                raise CopyError(f"GitHub answered HTTP {st} for {a['name']}", "verify")
            if len(b) != a["size"]:
                raise CopyError(f"{a['name']}: {len(b)} bytes downloaded, GitHub gives "
                                f"{a['size']}", "verify")
            out[a["name"]] = b
    return out


def _upload_refused(ctx: _Ctx, name: str, size: int, st: int, data) -> CopyError:
    if st == 413 or (st == 500 and size > BIG_MB * 1048576) or (st == 0 and
                                                                size > BIG_MB * 1048576):
        if st:
            ctx.why(st, data)                  # keeps the server's own text for the alert
        return CopyError(f"{ctx.server} refused {name} ({_mb(size)} MB): Forgejo's [attachment] "
                         "MAX_SIZE may be too low: run `git-server.sh update` on the git server "
                         "(twice if its git-server.sh is older than v0.181.359: the first run "
                         "updates the script)", "assets")
    if st == 0:
        return CopyError(f"the upload of {name} to {ctx.server} broke ({_show(data, 60)})",
                         "assets")
    return CopyError(f"{ctx.server} refused {name} ({ctx.why(st, data)})", "assets")


def _tmp_root(svc) -> Path:
    from . import storage
    return storage.data_dir(svc) / "release-copy"


def _clean_tmp(svc) -> None:
    """Temp folders an earlier copy left (the router stopped mid-copy). Only one copy runs at a
    time, and this runs under its lock."""
    root = _tmp_root(svc)
    try:
        olds = [p for p in root.glob("copy-*") if p.is_dir()]
    except OSError:
        return
    for p in olds:
        shutil.rmtree(p, ignore_errors=True)


def _assets(ctx: _Ctx, tag: str, gh: dict, rel: dict, res: dict, small: dict) -> None:
    rid = rel["id"]
    lan = _lan_assets(rel)
    hashes = {k: v for k, v in RS.parse_sums(small.get("ASSETS.SHA256SUMS", b"")
                                             .decode("utf-8", "replace")).items()
              if not k.startswith("@")}
    by_name = {a["name"]: a for a in gh["assets"]}
    order = sorted(n for n in by_name if n not in SUMS_ORDER) + \
        [n for n in SUMS_ORDER if n in by_name]
    root = _tmp_root(ctx.svc)
    root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="copy-", dir=str(root)))
    try:
        for i, name in enumerate(order):
            if time.monotonic() > ctx.deadline:
                raise CopyError("the copy ran for 4 hours: it stops here, the next copy goes "
                                "on from the files already there", "assets")
            a = by_name[name]
            _state(ctx.svc, step=f"assets: {name}")
            haves = lan.get(name) or []
            have = _one(lan, name)
            if have is not None and _size(have) == a["size"]:
                if name not in small or _lan_file(ctx, tag, name) == small[name]:
                    res["skipped"] += 1
                    continue
            # a fixed name in the private folder: the remote name is never a file name
            dest = tmp / f"asset-{i}.bin"
            if name in small:
                dest.write_bytes(small[name])
            else:
                free = shutil.disk_usage(str(tmp)).free
                if free < a["size"] + DISK_SPARE:
                    raise CopyError(f"the router's disk has {_mb(free)} MB free, {name} needs "
                                    f"{_mb(a['size'] + DISK_SPARE)} MB (its size and 1 GiB to "
                                    "spare)", "assets")
                got = gh_download(a["url"], dest, a["size"], "assets", name)
                if name in hashes and hashes[name] != got:
                    raise CopyError(f"{name}'s SHA-256 is {got}, ASSETS.SHA256SUMS names "
                                    f"{hashes[name]}: nothing more is copied", "assets")
            # every LAN asset of that name goes (a hand-edited release can hold it twice)
            for old in haves:
                if not isinstance(old.get("id"), int) or isinstance(old.get("id"), bool):
                    continue
                s, d = ctx.api("DELETE", f"{ctx.base}/releases/{rid}/assets/{old['id']}",
                               step="assets")
                if s not in (200, 204, 404):
                    raise CopyError(f"{ctx.server} did not delete the old {name} "
                                    f"({ctx.why(s, d)})", "assets")
            try:
                s, d = ctx.upload(f"{ctx.base}/releases/{rid}/assets?name={_q(name)}", dest,
                                  a["size"])
            except ConnectionError as e:
                raise _upload_refused(ctx, name, a["size"], 0, str(e)) from None
            finally:
                try:
                    dest.unlink()
                except OSError:
                    pass
            if s not in (200, 201):
                raise _upload_refused(ctx, name, a["size"], s, d)
            lan = _reread(ctx, rid, "assets")
            if len(lan.get(name) or []) != 1:
                raise CopyError(f"{ctx.server} holds {len(lan.get(name) or [])} files named "
                                f"{name} after the upload, not one", "assets")
            if _size(_one(lan, name)) != a["size"]:
                raise CopyError(f"{ctx.server} holds {name} with {_size(_one(lan, name))} bytes "
                                f"after the upload, GitHub gives {a['size']}", "assets")
            if name in small and _lan_file(ctx, tag, name) != small[name]:
                raise CopyError(f"{ctx.server}'s {name} differs from GitHub's after the upload",
                                "assets")
            res["copied"] += 1
            res["bytes"] += a["size"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def building(tag: str, gh: dict) -> bool:
    """GitHub is still building the release: from v0.181.358 on, ASSETS.SHA256SUMS comes last
    (after the client files, which come after SHA256SUMS), so a release without it is not done."""
    v = _ver(tag)
    return v is not None and v >= ASSETS_FROM and \
        not any(a["name"] == "ASSETS.SHA256SUMS" for a in gh["assets"])


def complete(ctx: _Ctx, tag: str, gh: dict) -> bool:
    """The LAN release has every one of GitHub's assets, once, by name and size, and SHA256SUMS
    with GitHub's bytes. A release GitHub is still building is never complete."""
    if building(tag, gh):
        return False
    s, rel = ctx.api("GET", f"{ctx.base}/releases/tags/{_q(tag)}", step="check")
    if s != 200 or not isinstance(rel, dict):
        return False
    lan = _lan_assets(rel)
    by_name = {a["name"]: a for a in gh["assets"]}
    if not all(_size(_one(lan, n)) == a["size"] for n, a in by_name.items()):
        return False
    if "SHA256SUMS" in by_name:
        st, theirs = _gh_bytes(by_name["SHA256SUMS"]["url"], step="check")
        return st == 200 and _lan_file(ctx, tag, "SHA256SUMS") == theirs
    return True


# ----------------------------------------------------------------------------- state and results

def _kv(svc, key: str, default):
    try:
        raw = svc.db.kv_get(key)
        v = json.loads(raw) if raw else default
    except Exception:                                            # noqa: BLE001
        return default
    return v if isinstance(v, type(default)) else default


def _state(svc, **kw) -> None:
    try:
        cur = _kv(svc, STATE_KV, {})
        cur.update(kw)
        svc.db.kv_set(STATE_KV, json.dumps(cur))
    except Exception:                                            # noqa: BLE001
        log.exception("release copy state")


def _stale(svc) -> None:
    """A kept `running` with no copy in this process: the router restarted mid-copy. Once: an
    event (step "restart") and a failed result for the tag it was copying; the state then reads
    failed. Under the copy lock, so a copy that starts meanwhile is never taken for one. The
    lock is taken only when the kept state says running (the card's reads never hold it)."""
    if _kv(svc, STATE_KV, {}).get("state") != "running":
        return
    if not _LOCK.acquire(blocking=False):
        return
    try:
        st = _kv(svc, STATE_KV, {})
        if st.get("state") != "running":
            return
        tag = str(st.get("tag") or "")
        now = time.time()
        _event(svc, "warning", EV_FAILED, f"the release copy {STOPPED}"
               + (f" while it copied {tag}" if TAG_RE.fullmatch(tag) else ""),
               {"tag": tag if TAG_RE.fullmatch(tag) else "", "why": STOPPED, "step": "restart"})
        if TAG_RE.fullmatch(tag):
            _record(svc, tag, {"result": "failed", "why": STOPPED, "step": "restart", "at": now,
                               "by": str(st.get("by") or ""), "copied": 0, "skipped": 0,
                               "bytes": 0, "commit": "", "sig": ""})
        try:
            svc.db.kv_set(STATE_KV, json.dumps({**st, "state": "failed", "why": STOPPED}))
        except Exception:                                        # noqa: BLE001
            log.exception("release copy state")
    finally:
        _LOCK.release()


def state(svc) -> dict:
    """{state: idle|running|failed, since, tag, step, by[, why]}; a kept `running` with no copy
    thread in this process (the router restarted mid-copy) is recorded once and reads as failed,
    blocking nothing."""
    _stale(svc)
    st = _kv(svc, STATE_KV, {})
    if not st:
        return {"state": "idle"}
    return {k: st.get(k) for k in ("state", "since", "tag", "step", "by", "why") if k in st}


def running() -> bool:
    return _LOCK.locked()


def last(svc) -> dict:
    return _kv(svc, LAST_KV, {})


def _record(svc, tag: str, res: dict) -> None:
    allr = last(svc)
    allr[tag] = res
    if len(allr) > MAX_LAST:
        keep = sorted(allr, key=lambda t: float((allr[t] or {}).get("at") or 0))[-MAX_LAST:]
        allr = {t: allr[t] for t in keep}
    try:
        svc.db.kv_set(LAST_KV, json.dumps(allr))
    except Exception:                                            # noqa: BLE001
        log.exception("release copy result")


def _event(svc, level: str, source: str, text: str, detail: dict) -> None:
    try:
        svc.db.log_event(level, source, text[:500], json.dumps({"event": source, **detail}))
    except Exception:                                            # noqa: BLE001
        log.exception("%s event", source)


def _raise(svc, key: str, title: str, detail: str) -> None:
    """One alert per key, through the alert API (its seq and notify reach the bell). A new
    reason for an open alert resolves it and raises it again with the new text (git_repos'
    rule); a dismissed one stays dismissed until its condition clears."""
    title, detail = title[:300], detail[:2000]
    try:
        row = svc.db.query_one("SELECT status, title, detail FROM cc_alerts WHERE dedupe_key=?",
                               (key,))
        if row and row["status"] in ("new", "acknowledged") and \
                (row["title"] != title or row["detail"] != detail):
            svc.control._resolve(key, "the reason changed")
        svc.control.raise_alert(key, ALERT_KIND, "warning", title, detail, {})
    except Exception:                                            # noqa: BLE001
        log.exception("release copy alert")


def _resolve(svc, key: str, why: str) -> None:
    try:
        svc.control._resolve(key, why)
    except Exception:                                            # noqa: BLE001
        log.exception("release copy alert")


def _resolve_older(svc, tag: str, server: str, skip=()) -> None:
    """An ok copy of `tag` also clears the failed alerts of every older tag, except a tag this
    same run tried (the router's own release that failed beside GitHub's newest)."""
    v = _ver(tag)
    try:
        rows = svc.db.query("SELECT dedupe_key FROM cc_alerts WHERE dedupe_key LIKE ? AND status "
                            "IN ('new','acknowledged','dismissed')", (ALERT_FAILED + "%",))
    except Exception:                                            # noqa: BLE001
        log.exception("release copy alerts")
        return
    for r in rows:
        old = _ver(r["dedupe_key"][len(ALERT_FAILED):])
        if r["dedupe_key"][len(ALERT_FAILED):] in skip:
            continue
        if v is not None and old is not None and old < v:
            _resolve(svc, r["dedupe_key"], f"{server} has a complete copy of the newer {tag}")


def _copy_tag(svc, ctx: _Ctx, tag: str, by: str, gh: Optional[dict] = None) -> dict:
    res = {"result": "failed", "why": "", "said": "", "step": "", "at": time.time(), "by": by,
           "copied": 0, "skipped": 0, "bytes": 0, "commit": "", "sig": "", "assets_sig": ""}
    step = "github"
    ctx.said = ""
    ctx.tried.add(tag)
    try:
        if not TAG_RE.fullmatch(tag):
            raise CopyError(f"{_show(tag, 40)!r} is not a release tag (vX.Y.Z)", "github")
        if time.monotonic() > ctx.deadline:
            raise CopyError("the copy ran for 4 hours: it stops here, the next copy goes on "
                            "from the files already there", "github")
        _state(svc, tag=tag, step="github")
        gh = gh or gh_release(ctx.gh_repo, tag)
        if building(tag, gh):
            raise CopyError(f"GitHub is still building {tag} (its client files come after "
                            "SHA256SUMS): the copy tries again later", "github", waiting=True)
        res["commit"] = gh_commit(ctx.gh_repo, tag)
        step = "verify"
        _state(svc, step="verify")
        small = _small(gh)
        _verify(tag, gh, small, res["commit"], res)
        step = "mirror"
        _state(svc, step="mirror")
        _ensure_mirror(ctx)
        step = "sync"
        _state(svc, step="sync")
        _sync(ctx, tag, res["commit"])
        step = "release"
        _state(svc, step="release")
        rel = _lan_release(ctx, tag, gh)
        step = "assets"
        _assets(ctx, tag, gh, rel, res, small)
        res.update(result="ok", step="", at=time.time())
    except CopyError as e:
        res.update(why=ctx.clean(str(e))[:500], step=e.step or step, at=time.time(),
                   said=ctx.said)
        if e.waiting:
            res["result"] = "waiting"
        elif e.missing:
            res["result"] = "missing"
    except Exception as e:                                       # noqa: BLE001
        log.exception("release copy of %s", tag)
        res.update(why=ctx.clean(f"{type(e).__name__}: {e}")[:300], step=step, at=time.time())
    was = (last(svc).get(tag) or {}).get("result")
    _record(svc, tag, res)
    if res["result"] == "ok":
        _event(svc, "info", EV_DONE, f"release {tag} copied to {ctx.server}: {res['copied']} "
               f"file(s) copied, {res['skipped']} already there (signature {res['sig']})",
               {"tag": tag, "copied": res["copied"], "skipped": res["skipped"],
                "commit": res["commit"], "sig": res["sig"], "assets_sig": res["assets_sig"]})
        _resolve(svc, ALERT_FAILED + tag, f"a later copy of {tag} worked")
        _resolve_older(svc, tag, ctx.server, ctx.tried - {tag})
        if _kv(svc, BEHIND_KV, "") == tag:
            _resolve(svc, ALERT_BEHIND, f"{ctx.server} has a complete copy of {tag}")
    elif res["result"] == "waiting":
        # no alert and no 6-hour wait: the next hourly check tries again (the behind alert
        # after 24 hours covers a release whose assets job never finished); one event per
        # wait, not one an hour
        if was != "waiting":
            _event(svc, "info", EV_WAITING, f"the copy of release {tag} waits: "
                   f"{res['why']}",
                   {"tag": tag, "why": res["why"]})
    elif res["result"] == "missing":
        pass                                   # not on GitHub yet: as auto, no alert
    else:
        _event(svc, "warning", EV_FAILED, f"the copy of release {tag} to {ctx.server} failed "
               f"({res['step']}): {res['why']}", {"tag": tag, "why": res["why"],
                                                  "step": res["step"], "said": res["said"]})
        said = f" The server said: {res['said']}" if res["said"] else ""
        _raise(svc, ALERT_FAILED + tag, f"Release copy of {tag} failed: {res['why']}",
               f"The copy of Foundry-Router release {tag} from GitHub to git server "
               f"{ctx.server} failed at the {res['step']} step: {res['why']}. Machines still "
               "install from GitHub. See Fleet → Setup → Releases (Copy to the git server)."
               + said)
    return res


def _worker(svc, tags: Optional[list], by: str) -> None:
    from . import __version__
    ctx = None
    try:
        _clean_tmp(svc)
        try:
            ctx = _prepare(svc)
        except CopyError as e:
            _event(svc, "warning", EV_FAILED, f"the release copy could not start: {e}",
                   {"tag": "", "why": str(e), "step": "ready"})
            return
        pre: dict = {}
        if tags is None:
            tags = [f"v{__version__}"]
            try:
                latest = gh_latest(ctx.gh_repo)
                if latest["tag"] not in tags:
                    tags.append(latest["tag"])
                pre[latest["tag"]] = latest
            except CopyError as e:
                _event(svc, "warning", EV_FAILED, f"GitHub's newest release could not be read: "
                       f"{e}", {"tag": "", "why": str(e), "step": "github"})
        _event(svc, "info", EV_STARTED, f"release copy to {ctx.server} started by {by}: "
               + ", ".join(tags), {"tags": tags, "by": by})
        for t in tags:
            _copy_tag(svc, ctx, t, by, pre.get(t))
    except Exception:                                            # noqa: BLE001
        log.exception("release copy")
    finally:
        if ctx is not None:
            ctx.token = ""
        try:
            svc.db.kv_set(STATE_KV, json.dumps({"state": "idle", "since": time.time(),
                                                "tag": "", "step": "", "by": by}))
        except Exception:                                        # noqa: BLE001
            log.exception("release copy state")
        _LOCK.release()


def start(svc, tags: Optional[list] = None, by: str = "") -> dict:
    """Start one copy (the router's own release and GitHub's newest when tags is None).
    {"started": True} | {"code": "running", since, tag, step} | {"code", "text", "status"}."""
    global _THREAD
    _stale(svc)
    if not _LOCK.acquire(timeout=START_WAIT):    # a moment for a stale check that holds it
        st = _kv(svc, STATE_KV, {})
        if st.get("state") == "idle":            # an account step holds it: no copy to name
            st = {}
        return {"code": "running", "status": 409, "since": st.get("since"),
                "tag": st.get("tag") or "", "step": st.get("step") or "",
                "text": "a release copy or a read-only account step runs: wait for it to end"}
    started = marked = False
    prev = None
    try:
        ok, code, text = ready(svc)
        if not ok:
            return {"code": code, "text": text, "status": NOT_READY_STATUS.get(code, 409)}
        prev = svc.db.kv_get(STATE_KV)
        svc.db.kv_set(STATE_KV, json.dumps({"state": "running", "since": time.time(),
                                            "tag": "", "step": "starting", "by": by}))
        marked = True
        t = threading.Thread(target=_worker, args=(svc, list(tags) if tags else None, by),
                             name="release-copy", daemon=True)
        t.start()
        started = True                         # from here the worker releases the lock
        _THREAD = t
    finally:
        if not started:
            if marked:                         # no copy runs: never leave a false `running`
                try:
                    svc.db.kv_set(STATE_KV, prev or json.dumps({"state": "idle"}))
                except Exception:                                # noqa: BLE001
                    log.exception("release copy state")
            _LOCK.release()
    return {"started": True}


def wait(timeout: float = 60.0) -> bool:
    """Join the copy thread (tests); True when none runs any more."""
    t = _THREAD
    if t is not None:
        t.join(timeout)
    return not running()


# ----------------------------------------------------------------------------- auto, view

def _auto_last(svc, outcome: str, now: float) -> None:
    try:
        svc.db.kv_set(AUTO_LAST_KV, json.dumps({"at": now, "outcome": outcome[:300]}))
    except Exception:                                            # noqa: BLE001
        log.exception("release copy check")


def _clear_behind(svc, why: str) -> None:
    if _kv(svc, BEHIND_KV, ""):
        _resolve(svc, ALERT_BEHIND, why)
        try:
            svc.db.kv_set(BEHIND_KV, json.dumps(""))
        except Exception:                                        # noqa: BLE001
            log.exception("release copy check")


def auto(svc, now: Optional[float] = None) -> str:
    """The hourly check. With release_copy_auto on: for GitHub's newest release and the router's
    own, a copy of each tag the LAN lacks a complete copy of (a tag that failed less than 6 hours
    ago waits; one GitHub is still building does not); the behind alert. Off, or a router that is
    not ready, copies nothing and clears the behind alert. Its outcome is kept for the card.
    First the read-only release account's own re-check (release_read.hourly), when there is one
    and whatever release_copy_auto says."""
    now = now or time.time()
    try:
        from . import release_read                               # v0.181.362 (R5a)
        release_read.hourly(svc, now)
    except Exception as e:                                       # noqa: BLE001
        log.error("release read account check: %s", type(e).__name__)
    code, outcome = _auto(svc, now)
    _auto_last(svc, outcome, now)
    return code


def _auto(svc, now: float) -> tuple:
    from . import __version__
    if not auto_on(svc.config_store.config):
        _clear_behind(svc, "the hourly copy is off")
        return "off", "off: the hourly copy is off"
    if running():
        return "running", "a copy or a read-only account step was running"
    try:
        ctx = _prepare(svc)
    except CopyError as e:
        _clear_behind(svc, "the release copy is not ready")
        return "not_ready", f"not ready: {e}"
    try:
        try:
            latest = gh_latest(ctx.gh_repo)
        except CopyError as e:
            log.info("release copy check: %s", e)
            return "github", f"GitHub could not be read: {e}"
        own = f"v{__version__}"
        cands = [(latest["tag"], latest)]
        if own != latest["tag"]:
            try:
                cands.insert(0, (own, gh_release(ctx.gh_repo, own)))
            except CopyError:
                pass                       # the router's own release is not on GitHub
        done = {}
        for tag, gh in cands:
            try:
                done[tag] = complete(ctx, tag, gh)
            except CopyError:
                done[tag] = False
        pub = GR._ts(latest["published_at"])
        lt = latest["tag"]
        if done.get(lt):
            _clear_behind(svc, f"{ctx.server} has a complete copy of {lt}")
        elif pub is not None and now - pub > BEHIND_AFTER:
            prev = _kv(svc, BEHIND_KV, "")
            if prev and prev != lt:
                _resolve(svc, ALERT_BEHIND, "a newer release is behind instead")
            try:
                svc.db.kv_set(BEHIND_KV, json.dumps(lt))
            except Exception:                                    # noqa: BLE001
                pass
            _raise(svc, ALERT_BEHIND, f"The git server has no complete copy of {lt}",
                   f"GitHub published Foundry-Router {lt} more than 24 hours ago, and git server "
                   f"{ctx.server} still has no complete copy of it. If the last copy says GitHub "
                   "is still building it, the release's assets job never finished on GitHub "
                   "(no ASSETS.SHA256SUMS): run it again there. Machines still install from "
                   "GitHub. See Fleet → Setup → Releases (Copy to the git server).")
        results = last(svc)
        todo, waits = [], []
        for tag, _gh in cands:
            if done.get(tag):
                continue
            r = results.get(tag) or {}
            # a failed tag waits 6 hours; one GitHub is still building (waiting) or one the
            # router restarted in the middle of tries again next hour
            if r.get("result") == "failed" and r.get("step") != "restart" \
                    and now - float(r.get("at") or 0) < FAIL_WAIT:
                waits.append(tag)
                continue
            todo.append(tag)
    finally:
        ctx.token = ""
    if not todo:
        if waits:
            return "nothing", (f"{', '.join(waits)} failed less than 6 hours ago: tried again "
                               "after that")
        return "nothing", "nothing to copy: the git server has a complete copy of " + \
            ", ".join(t for t, _g in cands)
    out = start(svc, todo, "auto")
    if out.get("started"):
        return "started", "started a copy of " + ", ".join(todo)
    return str(out.get("code") or "refused"), f"not started: {out.get('text') or out.get('code')}"


def view(svc) -> dict:
    """The `copy` part of GET /admin/api/releases (no token read: only whether it is there)."""
    ok, code, text = ready(svc, read_token=False)
    rows = []
    for tag, r in last(svc).items():
        if isinstance(r, dict):
            rows.append({"tag": tag, **{k: r.get(k) for k in ("result", "why", "said", "step",
                                                               "at", "by", "copied", "skipped",
                                                               "sig")}})
    rows.sort(key=lambda x: float(x.get("at") or 0), reverse=True)
    st = state(svc)
    al = _kv(svc, AUTO_LAST_KV, {})
    return {"ready": ok, "code": code, "text": text, "auto": auto_on(svc.config_store.config),
            "state": st, "last": rows,
            "auto_last": {"at": al.get("at"), "outcome": str(al.get("outcome") or "")}
            if al else {}}
