"""Access → Git servers (Roblox game factory plan 12.3, phase 5b; D32, D33, D36).

A LAN git server (Forgejo, in its own LXC) installed with install/git-server.sh enrols here with
a one-time code, the way a slot host enrols on Access → Machines:

- the admin adds a server by name and gets a code (and the install commands);
- the installer sends the code, the server's HTTPS address, its certificate fingerprint, its ssh
  port and host key, and the Forgejo admin's name and API token;
- the router checks the server before it spends the code: it calls the address with that
  certificate pinned and the token, and the token must belong to that admin;
- the token goes into the secret store, in a group no key can ever read (ROUTER_GROUP): only the
  router reads it (repos, deploy keys and mirrors are made with it in the next release);
- the server gets its own report token (stored here as a hash) and sends its status every few
  minutes: Forgejo's version, disk use, repos and its last backup.

Fleet shows each server; the hourly check raises an alert when a server's last backup is older
than the setting, failed, or never ran, when it stops reporting, or when its disk is nearly full.
Nothing here runs unless an admin adds a server.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.parse
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import proxy_trust

router = APIRouter()

A = "/admin/api/git-servers"
ENROLL_PATH = "/v1/foundry/git-server/enroll"
STATUS_PATH = "/v1/foundry/git-server/status"
ROUTER_GROUP = "router-only"          # secret group no client key can read (secrets_api)
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}\Z")
URL_RE = re.compile(r"^https://([A-Za-z0-9.-]{1,253}|\[[0-9A-Fa-f:]{2,45}\])(:[0-9]{1,5})?/?\Z")
FP_RE = re.compile(r"^[0-9A-Fa-f]{64}\Z")
ADMIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}\Z")
RESERVED_USERS = ("admin", "api", "assets", "user", "org", "explore", "login", "ghost")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{20,200}\Z")
FAIL_WINDOW_S, FAIL_MAX = 600, 10
PROBE_FAILS_MAX = 5           # failed server checks before the code is burnt (no open prober)
DISK_WARN_PCT = 85
STATUS_TEXT = ("foundry", "forgejo")
STATUS_NUM = ("disk_pct", "disk_free_gb", "repos", "uptime_s")
BACKUP_TEXT = ("detail", "dest")
BACKUP_NUM = ("last_ts", "size_mb", "daily", "weekly", "tried_ts")
MAX_TEXT = 300

SCHEMA = """
CREATE TABLE IF NOT EXISTS git_servers (
    name TEXT PRIMARY KEY, created_ts REAL NOT NULL, created_by TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    code_hash TEXT, code_expires REAL, code_made_ts REAL,
    enrolled_ts REAL, enrolled_addr TEXT NOT NULL DEFAULT '',
    hostname TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
    ssh_port INTEGER NOT NULL DEFAULT 0, host_keys TEXT NOT NULL DEFAULT '[]',
    tls_fingerprint TEXT NOT NULL DEFAULT '', admin_user TEXT NOT NULL DEFAULT '',
    token_hash TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '{}',
    last_seen REAL NOT NULL DEFAULT 0, checked TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS git_server_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, server TEXT NOT NULL DEFAULT '',
    event TEXT NOT NULL, addr TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '');
"""


class GitServerError(Exception):
    def __init__(self, message: str, code: str = "invalid", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def token_secret_name(name: str) -> str:
    """The secret (in ROUTER_GROUP) that holds a server's Forgejo admin token."""
    return "GIT_" + re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_ADMIN_TOKEN"


def norm_fp(fp: str) -> str:
    """A certificate SHA-256 as 64 upper-case hex characters ('' when it is not one)."""
    f = re.sub(r"[\s:]", "", str(fp or "")).upper()
    return f if FP_RE.match(f) else ""


def show_fp(fp: str) -> str:
    f = norm_fp(fp)
    return ":".join(f[i:i + 2] for i in range(0, len(f), 2))


def _hash(token: str) -> str:
    return hashlib.sha256(("foundry-git-report:" + str(token or "")).encode()).hexdigest()


class GitServers:
    def __init__(self, db, clock=time.time):
        self.db = db
        self.clock = clock
        self._lock = threading.Lock()
        self._fails: dict = {}
        self._probe_fails: dict = {}
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                db.execute(stmt)
        # v0.181.371: when an admin last said the weekly Proxmox backup is set up
        if "pve_backup_ts" not in {r["name"] for r in db.query("PRAGMA table_info(git_servers)")}:
            db.execute("ALTER TABLE git_servers ADD COLUMN pve_backup_ts REAL NOT NULL DEFAULT 0")

    # -- rows -----------------------------------------------------------------------

    def get(self, name: str) -> Optional[dict]:
        return self.db.query_one("SELECT * FROM git_servers WHERE name=?", (name,))

    def list(self) -> list[dict]:
        return self.db.query("SELECT * FROM git_servers ORDER BY name")

    def add(self, name: str, note: str, by: str) -> dict:
        if not NAME_RE.match(name or ""):
            raise GitServerError("name: lower-case letters, digits and dashes, starting with a "
                                 "letter (e.g. git-lan)")
        if self.get(name):
            raise GitServerError(f"there is already a git server named {name}", "exists", 409)
        self.db.execute("INSERT INTO git_servers (name, created_ts, created_by, note) VALUES "
                        "(?,?,?,?)", (name, self.clock(), by[:80], str(note or "")[:200]))
        self.event(name, "added", "", by)
        return self.get(name)

    def delete(self, name: str) -> None:
        self.db.execute("DELETE FROM git_servers WHERE name=?", (name,))

    def event(self, name: str, event: str, addr: str = "", detail: str = "") -> None:
        self.db.execute("INSERT INTO git_server_events (ts, server, event, addr, detail) VALUES "
                        "(?,?,?,?,?)", (self.clock(), name, event, addr[:80], detail[:300]))
        self.db.execute("DELETE FROM git_server_events WHERE id NOT IN (SELECT id FROM "
                        "git_server_events ORDER BY id DESC LIMIT 500)")

    def events(self, limit: int = 50) -> list[dict]:
        return self.db.query("SELECT * FROM git_server_events ORDER BY id DESC LIMIT ?",
                             (limit,))

    # -- codes ----------------------------------------------------------------------

    def mint(self, name: str, minutes: int) -> tuple[str, float]:
        from .machines import code_hash, new_code
        self.probe_ok(name)
        code = new_code()
        exp = self.clock() + max(5, int(minutes)) * 60
        self.db.execute("UPDATE git_servers SET code_hash=?, code_expires=?, code_made_ts=? "
                        "WHERE name=?", (code_hash(code), exp, self.clock(), name))
        return code, exp

    def fail_check(self, addr: str) -> None:
        from .users import limit_key
        addr, now = limit_key(addr), self.clock()
        with self._lock:
            xs = [t for t in self._fails.get(addr, []) if now - t < FAIL_WINDOW_S]
            self._fails[addr] = xs
            if len(xs) >= FAIL_MAX:
                raise GitServerError("too many wrong enrollment codes from this address: wait "
                                     "10 minutes", "rate_limited", 429)

    def failed(self, addr: str) -> None:
        from .users import limit_key
        with self._lock:
            self._fails.setdefault(limit_key(addr), []).append(self.clock())

    def peek(self, code: str) -> Optional[dict]:
        from .machines import code_hash
        row = self.db.query_one("SELECT * FROM git_servers WHERE code_hash=?", (code_hash(code),))
        if row and float(row.get("code_expires") or 0) >= self.clock():
            return row
        return None

    def spend(self, name: str, code: str) -> bool:
        from .machines import code_hash
        return self.db.execute_count("UPDATE git_servers SET code_hash=NULL WHERE name=? AND "
                                     "code_hash=? AND code_expires>=?",
                                     (name, code_hash(code), self.clock())) == 1

    def probe_failed(self, name: str) -> bool:
        """Count a failed server check against the server's code; True when the code was burnt
        (PROBE_FAILS_MAX failures: a code never becomes a way to probe the LAN)."""
        with self._lock:
            n = self._probe_fails.get(name, 0) + 1
            self._probe_fails[name] = n
        if n < PROBE_FAILS_MAX:
            return False
        self.db.execute("UPDATE git_servers SET code_hash=NULL WHERE name=?", (name,))
        with self._lock:
            self._probe_fails.pop(name, None)
        self.event(name, "code_burnt", "", f"{n} failed server checks")
        return True

    def probe_ok(self, name: str) -> None:
        with self._lock:
            self._probe_fails.pop(name, None)

    def unspend(self, name: str, created_ts: float, code: str, expires: float) -> None:
        """Give a spent code back (the token could not be stored after all), only to the row
        it was made for."""
        from .machines import code_hash
        self.db.execute("UPDATE git_servers SET code_hash=?, code_expires=? WHERE name=? AND "
                        "created_ts=? AND code_hash IS NULL",
                        (code_hash(code), expires, name, created_ts))

    # -- enrolment and reports ------------------------------------------------------

    def enrolled(self, name: str, created_ts: float, addr: str, b: dict, token: str) -> bool:
        """Record the enrolment on the row the code was made for (not a row deleted and added
        again meanwhile). False when that row is gone."""
        return self.db.execute_count(
            "UPDATE git_servers SET enrolled_ts=?, enrolled_addr=?, hostname=?, url=?, "
            "ssh_port=?, host_keys=?, tls_fingerprint=?, admin_user=?, token_hash=?, "
            "status=?, last_seen=?, pve_backup_ts=0 WHERE name=? AND created_ts=?",
            (self.clock(), addr[:80], b["hostname"], b["url"], b["ssh_port"],
             json.dumps(b["host_keys"]), b["tls_fingerprint"], b["admin_user"], _hash(token),
             json.dumps({"forgejo": b["forgejo"], "foundry": b["foundry"]}), self.clock(), name,
             created_ts)) == 1

    def by_token(self, token: str) -> Optional[dict]:
        if not token or len(token) > 200:
            return None
        h = _hash(token)
        for r in self.db.query("SELECT * FROM git_servers WHERE token_hash != ''"):
            if hmac.compare_digest(str(r["token_hash"]), h):
                return r
        return None

    def pve_backup(self, name: str, on: bool) -> None:
        self.db.execute("UPDATE git_servers SET pve_backup_ts=? WHERE name=?",
                        (self.clock() if on else 0, name))

    def report(self, name: str, status: dict) -> None:
        self.db.execute("UPDATE git_servers SET status=?, last_seen=? WHERE name=?",
                        (json.dumps(status), self.clock(), name))

    def checked(self, name: str, result: dict) -> None:
        self.db.execute("UPDATE git_servers SET checked=? WHERE name=?",
                        (json.dumps(result), name))


_SVC_LOCK = threading.Lock()


def store_svc(svc) -> GitServers:
    g = getattr(svc, "git_servers", None)
    if g is None:
        with _SVC_LOCK:
            g = getattr(svc, "git_servers", None)
            if g is None:
                g = svc.git_servers = GitServers(svc.db)
    return g


# ----------------------------------------------------------------------------- the server's API

class PinnedHTTPS(http.client.HTTPSConnection):
    """HTTPS to a self-signed server: no CA check; the certificate's SHA-256 must match."""

    def __init__(self, host, port, fingerprint: str, timeout: float):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        super().__init__(host, port, timeout=timeout, context=ctx)
        self.want = norm_fp(fingerprint)

    def connect(self):
        super().connect()
        der = self.sock.getpeercert(binary_form=True) or b""
        got = hashlib.sha256(der).hexdigest().upper()
        if not self.want or not hmac.compare_digest(got, self.want):
            self.sock.close()
            raise ssl.SSLError("the server's certificate is not the pinned one")


def call(url: str, fingerprint: str, method: str, path: str, token: str = "",
         body: Optional[dict] = None, timeout: float = 15.0) -> tuple[int, object]:
    """One call to a git server's API over HTTPS with its certificate pinned (Forgejo's
    `Authorization: token <t>`). (status, parsed JSON or text). Raises OSError / ssl.SSLError
    when the server cannot be reached or its certificate does not match."""
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or not u.hostname:
        raise GitServerError("the git server's address must be https://")
    c = PinnedHTTPS(u.hostname, u.port or 443, fingerprint, timeout)
    try:
        h = {"Accept": "application/json", "User-Agent": "foundry-router"}
        if token:
            h["Authorization"] = "token " + token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read(1_000_000)
        try:
            return r.status, json.loads(raw or b"null")
        except (ValueError, RecursionError):
            return r.status, raw.decode("utf-8", "replace")[:500]
    finally:
        c.close()


def probe(url: str, fingerprint: str, token: str, admin_user: str) -> dict:
    """The server answers at `url` with that certificate, and `token` is `admin_user`'s and an
    admin's. {"forgejo": version, "admin": login} or raises GitServerError."""
    # REQUIRE_SIGNIN_VIEW (the installer's app.ini) puts every API call behind a sign-in, so
    # both calls carry the token (only ever after the certificate matched)
    try:
        st, me = call(url, fingerprint, "GET", "/api/v1/user", token=token)
        if st in (401, 403):
            # its own reason, never the token (e.g. "You must change your password")
            why = me.get("message") if isinstance(me, dict) else me
            why = " ".join(str(why or "").replace(token, "***").split())[:200]
            raise GitServerError("the git server refused the admin token"
                                 + (f": {why}" if why and "<" not in why else ""),
                                 "bad_token", 400)
        if st != 200 or not isinstance(me, dict):
            raise GitServerError("the server did not answer as a Forgejo server", "not_forgejo",
                                 502)
        st, ver = call(url, fingerprint, "GET", "/api/v1/version", token=token)
        if st != 200 or not isinstance(ver, dict):
            raise GitServerError("the server did not answer as a Forgejo server", "not_forgejo",
                                 502)
    except ssl.SSLError:
        raise GitServerError("the server's certificate is not the one the installer sent",
                             "unreachable", 502)
    except (OSError, socket.timeout, http.client.HTTPException):
        raise GitServerError(f"the router cannot reach {url}", "unreachable", 502)
    if str(me.get("login") or "") != admin_user or me.get("is_admin") is not True:
        raise GitServerError(f"the token is not {admin_user}'s, or {admin_user} is not an admin "
                             "on the git server", "not_admin", 400)
    return {"forgejo": str(ver.get("version") or "")[:40], "admin": admin_user}


def admin_token(svc, name: str) -> Optional[str]:
    """The server's admin token from the secret store (the router's own read, recorded)."""
    st = svc.secret_store
    got = st.bundle([ROUTER_GROUP], [token_secret_name(name)])
    try:
        st.record_pull("router", "", "foundry-router", "local", ROUTER_GROUP, "", got,
                       "ok" if got else "missing", f"git server {name}")
    except Exception:                                            # noqa: BLE001
        pass
    return got[0]["value"] if got else None


# ----------------------------------------------------------------------------- views

def _settings(svc):
    return svc.config_store.config.git_servers


def _j(s, default):
    try:
        v = json.loads(s or "")
    except (TypeError, ValueError):
        return default
    return v if isinstance(v, type(default)) else default


def state(svc, row: dict, now: Optional[float] = None) -> tuple[str, list[str]]:
    """(state, problems) of one server: not installed, waiting for its installer, ok, or
    what is wrong (each problem in plain words)."""
    s, probs = graded(svc, row, now)
    return s, [p for p, _ in probs]


SEVERITY = {"note": 0, "warning": 1, "high": 2}


BACKUP_RETRY_WAIT_S = 3 * 3600   # v0.181.336: how long a requested backup is waited for


def _retries(svc) -> dict:
    return svc.__dict__.setdefault("_gs_backup_retry", {})


def backup_now(svc, name: str, status: dict, now: Optional[float] = None) -> bool:
    """v0.181.336 (gap audit): a failed backup is tried once more before it alerts: the answer
    to the server's report asks it to back up now (its helper starts the backup service). One
    request per run of failures; a good backup ends the run. Only an installer that reports
    tried_ts (v0.181.336 on) is asked: an older one ignores the request, so its failure alerts
    at once, as before. The run is kept in memory: after a router restart a failure still
    open is asked for once more."""
    now = now or time.time()
    b = status.get("backup") if isinstance(status.get("backup"), dict) else {}
    r = _retries(svc)
    if b.get("ok") is not False:
        r.pop(name, None)
        return False
    tried = b.get("tried_ts")
    if not isinstance(tried, (int, float)) or isinstance(tried, bool) or tried <= 0:
        return False                    # an older installer: it would not run the retry
    if name in r:
        return False                    # asked once already for this run of failures
    r[name] = {"for": tried, "ts": now}
    return True


PVE_GRACE_S = 86400               # a new server has a day before its card asks
PVE_ASK_AGAIN_S = 90 * 86400      # and the admin looks again after three months


def pve_problem(row: dict, now: float) -> str:
    """v0.181.371 (plan 12.3): the weekly Proxmox backup of the server's container. The router
    has no access to Proxmox and never sees one run, so an admin says that it is set up."""
    if now - float(row.get("enrolled_ts") or now) < PVE_GRACE_S:
        return ""
    said = float(row.get("pve_backup_ts") or 0)
    if not said:
        return ("nobody has said that a weekly Proxmox backup of its container is set up "
                "(Proxmox: Datacenter → Backup; then press Proxmox backup is set up on Access → "
                "Git servers). Foundry cannot see it")
    if now - said > PVE_ASK_AGAIN_S:
        return (f"its weekly Proxmox backup was last checked {(now - said) / 86400:.0f} days ago: "
                "look in Proxmox that it still runs, then press Checked again")
    return ""


def graded(svc, row: dict, now: Optional[float] = None) -> tuple[str, list[tuple[str, str]]]:
    """(state, [(problem, severity)]): "high" for backups (old, failed, none), "warning" for
    offline and a full disk, "note" for backups kept on the server itself (shown, no alert)."""
    now = now or time.time()
    cfg = _settings(svc)
    if not row.get("enrolled_ts"):
        pending = row.get("code_hash") and float(row.get("code_expires") or 0) >= now
        return ("waiting for its installer" if pending else "not installed"), []
    st = _j(row.get("status"), {})
    out: list[tuple[str, str]] = []
    seen = float(row.get("last_seen") or 0)
    if now - seen > cfg.offline_alert_hours * 3600:
        out.append((f"no report for {(now - seen) / 3600:.0f} h (is the server on?)", "warning"))
    b = st.get("backup") if isinstance(st.get("backup"), dict) else {}
    last = b.get("last_ts")
    since = float(row.get("enrolled_ts") or now)
    if not isinstance(last, (int, float)) or isinstance(last, bool) or last <= 0:
        if now - since > cfg.backup_alert_hours * 3600:
            out.append(("no backup has run yet", "high"))
    elif b.get("ok") is False:
        rt = _retries(svc).get(row["name"]) or {}
        if rt.get("for") is not None and rt.get("for") == b.get("tried_ts") and \
                now - float(rt.get("ts") or 0) < BACKUP_RETRY_WAIT_S:
            # the retry asked for has not reported yet: shown, not alerted
            out.append((f"the last backup failed ({str(b.get('detail') or '')[:100]}); a new "
                        "one was asked for and has not reported yet", "note"))
        else:
            out.append((f"the last backup failed: {str(b.get('detail') or '')[:120]}", "high"))
    elif now - float(last) > cfg.backup_alert_hours * 3600:
        out.append((f"the last backup is {(now - float(last)) / 3600:.0f} h old", "high"))
    elif str(b.get("dest") or "") == "local":
        out.append(("backups stay on the server itself (no NAS folder set)", "note"))
    d = st.get("disk_pct")
    if isinstance(d, (int, float)) and not isinstance(d, bool) and d >= DISK_WARN_PCT:
        out.append((f"its disk is {d:.0f}% full", "warning"))
    pve = pve_problem(row, now)
    if pve:
        out.append((pve, "note"))
    return ("ok" if not out else "attention"), out


def view(svc, row: dict, now: Optional[float] = None) -> dict:
    from .machines import fingerprint
    s, problems = state(svc, row, now)
    keys = _j(row.get("host_keys"), [])
    st = _j(row.get("status"), {})
    return {"name": row["name"], "note": row.get("note") or "", "state": s,
            "problems": problems, "url": row.get("url") or "",
            "pve_backup_ts": float(row.get("pve_backup_ts") or 0) or None,
            "hostname": row.get("hostname") or "", "ssh_port": int(row.get("ssh_port") or 0),
            "host_keys": [{"type": k.split()[0], "fingerprint": fingerprint(k)}
                          for k in keys if isinstance(k, str) and k.split()],
            "tls_fingerprint": show_fp(row.get("tls_fingerprint") or ""),
            "admin_user": row.get("admin_user") or "",
            "enrolled_ts": row.get("enrolled_ts"), "enrolled_addr": row.get("enrolled_addr") or "",
            "last_seen": float(row.get("last_seen") or 0) or None,
            "code_pending": bool(row.get("code_hash"))
            and float(row.get("code_expires") or 0) >= (now or time.time()),
            "code_expires": row.get("code_expires"),
            "status": st, "checked": _j(row.get("checked"), {}),
            "created_ts": row.get("created_ts"), "created_by": row.get("created_by") or ""}


def _github_source(cfg):
    """v0.181.357 (R1): the release source's GitHub entry (release_github_repo). A LAN git
    server never gets its own installer from itself (circular trust: it may be the local
    release source), so its commands stay on GitHub whatever the mode (R5 keeps it so); with
    the default config the same bytes as before."""
    from . import release_source
    return release_source.github_source(cfg)     # the GitHub entry, whatever the mode


def install_commands(request: Request, name: str, code: str) -> dict:
    from . import __version__
    cfg = request.app.state.services.config_store.config
    host = proxy_trust.machine_host(request, cfg, request.url.hostname or "")
    if ":" in host:
        host = f"[{host}]"
    url = f"https://{host}:{cfg.secrets.https_port}" if host else ""
    inst = _github_source(cfg).raw_url(__version__, "install")

    def commands(url: str) -> dict:
        return {"proxmox_host": f"curl -fsSLO {inst}/create-git-lxc.sh && bash create-git-lxc.sh",
                "inside_lxc": (f"apt-get update -qq && apt-get install -y -qq curl && "
                               f"curl -fsSLO {inst}/git-server.sh && bash git-server.sh install"
                               + (f" --router {url}" if url else ""))}
    return {"router_url": url, **commands(url),
            "code": code, "server": name, **({"router_note": proxy_trust.OWN_OFF_ONLY} if not cfg.secrets.https_enabled else
               {"router_note": proxy_trust.OWN_NOTE} if host == proxy_trust.OWN_ADDRESS else {}),
            **proxy_trust.machine_public(request, cfg, commands, https_only=True)}


# ----------------------------------------------------------------------------- the hourly check

def check(svc, now: Optional[float] = None) -> int:
    """Raise (or clear) one alert per server that needs attention. Returns how many."""
    now = now or time.time()
    try:
        rows = store_svc(svc).list()
    except Exception:                                            # noqa: BLE001
        return 0
    n = 0
    for r in rows:
        key = f"git_server:{r['name']}"
        if not r.get("enrolled_ts"):
            continue
        _, probs = graded(svc, r, now)
        alerting = [(p, sev) for p, sev in probs if sev != "note"]
        try:
            if alerting:
                n += 1
                sev = max((sv for _, sv in alerting), key=lambda x: SEVERITY[x])
                detail = "; ".join(p for p, _ in alerting) + ". See Access → Git servers."
                cur = svc.db.query_one("SELECT status, detail FROM cc_alerts WHERE "
                                       "dedupe_key=?", (key,))
                same = lambda x: re.sub(r"[0-9]+", "#", str(x or ""))  # noqa: E731  ages move
                # the detail names every problem, so it changes whenever the severity does
                if cur and cur["status"] in ("new", "acknowledged") and \
                        same(cur["detail"]) != same(detail):
                    # what is wrong changed (not only how many hours): the alert says the new
                    # thing
                    svc.control._resolve(key, "what needs attention changed")
                svc.control.raise_alert(key, "git_server", sev,
                                        f"Git server {r['name']} needs attention", detail, {})
            else:
                svc.control._resolve(key, "the git server reports again and its backup is new")
        except Exception:                                        # noqa: BLE001
            pass
    return n


# ----------------------------------------------------------------------------- routes

def _svc(request: Request):
    return request.app.state.services


def _addr(request: Request) -> str:
    return str(getattr(request.client, "host", "") or "")


def _err(e: GitServerError) -> JSONResponse:
    return JSONResponse({"error": {"message": str(e), "code": e.code}}, status_code=e.status)


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except ValueError:
        b = None
    if not isinstance(b, dict):
        raise GitServerError("send a JSON object")
    return b


def _actor(request: Request) -> str:
    from . import client_auth
    c = client_auth.current() or {}
    return str(c.get("client_id") or "admin")


@router.get(A)
async def list_servers(request: Request):
    svc = _svc(request)
    g = store_svc(svc)
    cfg = _settings(svc)
    from starlette.concurrency import run_in_threadpool
    rows = await run_in_threadpool(g.list)
    from . import git_repos as GR
    return {"servers": [view(svc, r) for r in rows],
            "repos": await run_in_threadpool(GR.repos, svc),
            "mirrors": await run_in_threadpool(GR.mirrors, svc),
            "settings": {"backup_alert_hours": cfg.backup_alert_hours,
                         "offline_alert_hours": cfg.offline_alert_hours,
                         "mirror_lag_hours": cfg.mirror_lag_hours,           # v0.181.333
                         "mirror_hosts": list(cfg.mirror_hosts),
                         "push_mirror_hours": cfg.push_mirror_hours,         # v0.181.339
                         "pull_mirror_minutes": cfg.pull_mirror_minutes,
                         "code_minutes": svc.config_store.config.machines.code_minutes},
            "secret_store": svc.secret_store.state(),
            "events": g.events(30)}


@router.post(A)
async def add_server(request: Request):
    """{name, note?}: add a LAN git server; answers its one-time enrollment code."""
    svc = _svc(request)
    try:
        b = await _body(request)
        g = store_svc(svc)
        row = g.add(str(b.get("name") or "").strip(), str(b.get("note") or ""), _actor(request))
        code, exp = g.mint(row["name"], svc.config_store.config.machines.code_minutes)
    except GitServerError as e:
        return _err(e)
    return JSONResponse({"server": view(svc, store_svc(svc).get(row["name"])), "code": code,
                         "code_expires": exp,
                         "install": install_commands(request, row["name"], code)},
                        headers={"Cache-Control": "no-store"})


@router.post(A + "/{name}/code")
async def new_code(request: Request, name: str):
    svc = _svc(request)
    g = store_svc(svc)
    if not g.get(name):
        return _err(GitServerError(f"no git server {name}", "not_found", 404))
    code, exp = g.mint(name, svc.config_store.config.machines.code_minutes)
    g.event(name, "new_code", _addr(request), _actor(request))
    return JSONResponse({"code": code, "code_expires": exp,
                         "install": install_commands(request, name, code)},
                        headers={"Cache-Control": "no-store"})


@router.post(A + "/{name}/pve-backup")
async def pve_backup_route(request: Request, name: str):
    """v0.181.371: {on}: an admin says the weekly Proxmox backup of this server's container is
    set up (or is not any more). A record only: Foundry cannot see Proxmox."""
    svc = _svc(request)
    g = store_svc(svc)
    row = g.get(name)
    if not row or not row.get("enrolled_ts"):
        return _err(GitServerError(f"{name} is not enrolled", "not_found", 404))
    try:
        b = await _body(request)
    except GitServerError as e:
        return _err(e)
    if not isinstance(b.get("on"), bool):
        return _err(GitServerError("on: true or false"))
    g.pve_backup(name, b["on"])
    g.event(name, "pve_backup_said" if b["on"] else "pve_backup_unsaid", _addr(request),
            _actor(request))
    return {"ok": True, "pve_backup_ts": (g.get(name) or {}).get("pve_backup_ts")}


@router.post(A + "/{name}/check")
async def check_now(request: Request, name: str):
    """Call the server now with its pinned certificate and the stored token."""
    import asyncio
    svc = _svc(request)
    g = store_svc(svc)
    row = g.get(name)
    if not row or not row.get("enrolled_ts"):
        return _err(GitServerError(f"{name} is not enrolled", "not_found", 404))

    def run() -> dict:
        try:
            tok = admin_token(svc, name)
        except Exception as e:                                   # noqa: BLE001
            return {"ok": False, "ts": time.time(),
                    "detail": f"the secret store could not give the admin token ({e}): unlock "
                              "it on Access → Secrets"}
        if not tok:
            return {"ok": False, "ts": time.time(),
                    "detail": "no admin token stored: enrol the server again"}
        try:
            got = probe(row["url"], row["tls_fingerprint"], tok, row["admin_user"])
        except GitServerError as e:
            return {"ok": False, "ts": time.time(), "detail": str(e)}
        return {"ok": True, "ts": time.time(), "detail": f"Forgejo {got['forgejo']}, "
                f"{row['admin_user']} is an admin"}
    res = await asyncio.to_thread(run)
    g.checked(name, res)
    g.event(name, "checked", _addr(request), res["detail"])
    return res


@router.delete(A + "/{name}")
async def delete_server(request: Request, name: str):
    svc = _svc(request)
    g = store_svc(svc)
    if not g.get(name):
        return _err(GitServerError(f"no git server {name}", "not_found", 404))
    token_left = ""
    try:
        svc.secret_store.delete(ROUTER_GROUP, token_secret_name(name))
    except Exception as e:                                       # noqa: BLE001
        if getattr(e, "code", "") != "not_found":
            token_left = (f"its admin token could not be removed from the secret store ({e}); "
                          f"remove {ROUTER_GROUP}/{token_secret_name(name)} on Access → Secrets")
    g.delete(name)
    g.event(name, "deleted", _addr(request), _actor(request))
    from . import git_repos as GR                                # v0.181.333
    GR.forget_server(svc, name)
    try:
        svc.control._resolve(f"git_server:{name}", "the git server was removed")
    except Exception:                                            # noqa: BLE001
        pass
    return {"ok": True, "warning": token_left,
            "note": "The server itself keeps running; its admin token still works on it "
                    "(remove it in Forgejo: Site administration → the admin's Applications)."}


@router.post(A + "/{name}/mirrors")
async def add_mirror_route(request: Request, name: str):
    """v0.181.333 (D34, D37): a push mirror (a LAN repo to GitHub) or a pull mirror (GitHub to
    the LAN) of any project, set up by an admin."""
    from starlette.concurrency import run_in_threadpool
    from . import git_repos as GR
    svc = _svc(request)
    try:
        b = await _body(request)
        project = str(b.get("project") or "").strip()
        m = await run_in_threadpool(
            GR.add_mirror, svc, name, project, str(b.get("kind") or ""),
            str(b.get("owner") or "").strip(), str(b.get("repo") or "").strip(),
            str(b.get("remote_url") or ""), str(b.get("token_secret") or "").strip(),
            _actor(request), False, b.get("big_ok") is True)
    except GitServerError as e:
        return _err(e)
    return {"ok": True, "mirror": m}


@router.delete(A + "/repos/{project}")
async def forget_repo_route(request: Request, project: str):
    """v0.181.333: the repo Foundry made for a game is no longer the game's (its id can be
    used again); the repo stays on the server."""
    from starlette.concurrency import run_in_threadpool
    from . import git_repos as GR
    try:
        return await run_in_threadpool(GR.forget_repo, _svc(request), project, _actor(request))
    except GitServerError as e:
        return _err(e)


@router.post(A + "/repos/{project}/rotate-key")
async def rotate_key_route(request: Request, project: str):
    """v0.181.339: a new deploy key for the repo Foundry made for a game (the old one is
    removed from the repo once the new one is stored)."""
    from starlette.concurrency import run_in_threadpool
    from . import git_repos as GR
    try:
        return await run_in_threadpool(GR.rotate_deploy_key, _svc(request), project,
                                       _actor(request))
    except GitServerError as e:
        return _err(e)


@router.post(A + "/mirrors/{mid}/sync")
async def sync_mirror_route(request: Request, mid: int):
    """v0.181.339: Sync now: the git server syncs this mirror at once."""
    from starlette.concurrency import run_in_threadpool
    from . import git_repos as GR
    svc = _svc(request)
    GR.ensure(svc.db)
    m = svc.db.query_one("SELECT * FROM git_mirrors WHERE id=?", (int(mid),))
    if not m:
        return _err(GitServerError(f"no mirror {mid}", "not_found", 404))
    why = await run_in_threadpool(GR.sync_mirror, svc, m)
    if why:
        return _err(GitServerError(why, "server", 502))
    svc.db.log_event("info", "git_mirror", f"{m['kind']} mirror {mid} of {m['project']}: "
                                           f"Sync now by {_actor(request)[:40]}")
    return {"ok": True}


@router.delete(A + "/mirrors/{mid}")
async def remove_mirror_route(request: Request, mid: int):
    from starlette.concurrency import run_in_threadpool
    from . import git_repos as GR
    try:
        return await run_in_threadpool(GR.remove_mirror, _svc(request), mid, _actor(request))
    except GitServerError as e:
        return _err(e)


SETTINGS = {"backup_alert_hours": int, "offline_alert_hours": int,
            "mirror_lag_hours": int, "mirror_hosts": list,         # the last two: v0.181.333
            "push_mirror_hours": int, "pull_mirror_minutes": int}  # v0.181.339


@router.post("/admin/api/config/git_servers")
async def set_settings(request: Request):
    """Git server and mirror settings, only the fields given: {mirror_hosts?: [hosts], ...}
    (GET /admin/api/git-servers shows them)."""
    from .config import GitServersConfig
    svc = _svc(request)
    try:
        b = await _body(request)
    except GitServerError as e:
        return _err(e)
    unknown = sorted(k for k in b if k not in SETTINGS)
    if unknown:
        return _err(GitServerError(f"unknown setting: {', '.join(unknown)}"))
    cur = svc.config_store.config.git_servers.model_dump()
    cur.update({k: b[k] for k in SETTINGS if k in b})
    try:
        new = GitServersConfig.model_validate(cur)
    except Exception as e:                                       # noqa: BLE001
        return _err(GitServerError(f"invalid settings: {e}"))
    if "mirror_hosts" in b and isinstance(b["mirror_hosts"], list):
        # v0.181.339: the config leaves out a public suffix or LAN name (an older config still
        # loads); a save names it and is refused
        gone = [str(h) for h in b["mirror_hosts"]
                if str(h).strip().lower() not in new.mirror_hosts]
        if gone:
            return _err(GitServerError(
                f"not a mirror host: {', '.join(gone)[:200]} (a public suffix such as co.uk or "
                "github.io, or a LAN name): name the host itself, e.g. git.example.co.uk"))
    dflt = GitServersConfig().model_dump()
    keep = {k: v for k, v in new.model_dump().items() if v != dflt[k]}

    def mutate(raw):
        if keep:
            raw["git_servers"] = keep
        else:
            raw.pop("git_servers", None)
    was = svc.config_store.config.git_servers.pull_mirror_minutes
    svc.config_store.save(mutate)
    out = {"ok": True, "settings": new.model_dump()}
    if new.pull_mirror_minutes != was:
        # v0.181.339: the pull mirrors Foundry watches take the new interval now
        from starlette.concurrency import run_in_threadpool
        from . import git_repos as GR
        out["intervals"] = await run_in_threadpool(GR.apply_intervals, svc, _actor(request))
    return out


def _check_enrol(b: dict) -> dict:
    """The installer's fields, checked; raises GitServerError."""
    from .machines import check_pubkey
    url = str(b.get("url") or "").strip().rstrip("/")
    if not URL_RE.match(url + "/"):
        raise GitServerError("url: the server's https:// address (https://<LAN address>:<port>)")
    try:
        port = urllib.parse.urlsplit(url).port
    except ValueError:
        port = 0
    if port is not None and not 1 <= port <= 65535:
        raise GitServerError("url: a port 1-65535")
    try:
        ip = ipaddress.ip_address(urllib.parse.urlsplit(url).hostname or "")
    except ValueError:
        raise GitServerError("url: the server's LAN address as numbers (https://192.168.0.60:3000)")
    if not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified \
            or ip.is_multicast:
        raise GitServerError("url: a LAN address (10.x, 172.16-31.x, 192.168.x or an IPv6 ULA)")
    fp = norm_fp(str(b.get("tls_fingerprint") or ""))
    if not fp:
        raise GitServerError("tls_fingerprint: the certificate's SHA-256 (64 hex characters)")
    try:
        port = int(b.get("ssh_port"))
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        raise GitServerError("ssh_port: 1-65535")
    keys = b.get("host_keys")
    if not isinstance(keys, list) or not 1 <= len(keys) <= 5:
        raise GitServerError("host_keys: the server's ssh host keys (1-5 public keys)")
    from .machines import MachineError
    try:
        keys = [" ".join(check_pubkey(str(k), "host_keys").split()[:2]) for k in keys]
    except MachineError as e:
        raise GitServerError(str(e))
    admin = str(b.get("admin_user") or "").strip()
    if not ADMIN_RE.match(admin) or admin.lower() in RESERVED_USERS:
        raise GitServerError("admin_user: the Forgejo admin's user name")
    tok = str(b.get("admin_token") or "").strip()
    if not TOKEN_RE.match(tok):
        raise GitServerError("admin_token: the Forgejo admin's API token")
    return {"url": url, "tls_fingerprint": fp, "ssh_port": port, "host_keys": keys,
            "admin_user": admin, "admin_token": tok,
            "hostname": re.sub(r"[^A-Za-z0-9_.-]", "", str(b.get("hostname") or ""))[:64],
            "forgejo": re.sub(r"[^A-Za-z0-9_.+-]", "", str(b.get("forgejo_version") or ""))[:40],
            "foundry": re.sub(r"[^0-9.]", "", str(b.get("foundry_version") or ""))[:20]}


@router.post(ENROLL_PATH)
async def enroll(request: Request):
    """The installer trades its one-time code for a report token. The code is spent only once
    the server checked out (it answers at its address with the certificate it sent, and the
    token is its admin's) and the token is in the secret store."""
    import asyncio
    svc = _svc(request)
    cfg = svc.config_store.config
    g = store_svc(svc)
    addr = _addr(request)
    try:
        g.fail_check(addr)
        if not proxy_trust.is_https(request) and not cfg.secrets.allow_http:
            raise GitServerError("this router takes a git server's admin token only over HTTPS: "
                                 f"use {proxy_trust.machine_where(cfg, request.app)}", "https_only", 403)
        b = await _body(request)
        code = str(b.get("code") or "")
        row = g.peek(code)
        if not row:
            g.failed(addr)
            g.event("", "enroll_refused", addr, "bad or expired code")
            raise GitServerError("unknown, used or expired enrollment code: make a new one on "
                                 "Access → Git servers", "bad_code", 403)
        f = _check_enrol(b)
        if svc.secret_store.state() != "unlocked":
            try:
                # v0.181.336 (gap audit): the installer's error was the only trace
                svc.control.raise_alert(
                    "secrets_locked", "secrets_locked", "high",
                    "Secret store is locked: a git server could not enrol",
                    f"Git server {row['name']} tried to enrol from {addr}, but the secret store "
                    "is locked (or has no passphrase yet). Unlock it on Access → Secrets, then "
                    "run the installer again (the code still works).", {})
            except Exception:                                    # noqa: BLE001
                pass
            raise GitServerError("the router's secret store is locked (or has no passphrase "
                                 "yet): unlock it on Access → Secrets, then run the installer "
                                 "again (the code still works)", "secrets_locked", 503)
        name = row["name"]
        try:
            got = await asyncio.to_thread(probe, f["url"], f["tls_fingerprint"],
                                          f["admin_token"], f["admin_user"])
        except GitServerError as e:
            burnt = g.probe_failed(name)
            g.event(name, "enroll_refused", addr, e.code)
            if burnt:
                raise GitServerError(f"{e} — and that was the code's last try: make a new one "
                                     "on Access → Git servers", e.code, e.status)
            raise
        g.probe_ok(name)
        f["forgejo"] = got["forgejo"] or f["forgejo"]
        tok_name = token_secret_name(name)
        st = svc.secret_store
        if not g.spend(name, code):
            g.failed(addr)
            raise GitServerError("unknown, used or expired enrollment code", "bad_code", 403)
        report = secrets.token_urlsafe(32)
        try:
            try:
                st.meta(ROUTER_GROUP, tok_name)
            except Exception:                                    # noqa: BLE001
                st.define(ROUTER_GROUP, tok_name, "",
                          f"Forgejo admin token of git server {name} (read only by the router)")
            st.set_value(ROUTER_GROUP, tok_name, f["admin_token"], f"git server {name}")
            landed = g.enrolled(name, float(row["created_ts"]), addr, f, report)
        except Exception:
            g.unspend(name, float(row["created_ts"]), code, float(row.get("code_expires") or 0))
            raise
        if not landed:
            # removed (or removed and added again) while it enrolled: no token left behind
            try:
                st.delete(ROUTER_GROUP, tok_name)
            except Exception:                                    # noqa: BLE001
                pass
            # the code belonged to the removed row: it is never given to a new one
            raise GitServerError(f"{name} was removed on Access → Git servers while it enrolled",
                                 "gone", 409)
    except GitServerError as e:
        return _err(e)
    except Exception as e:                                       # noqa: BLE001
        code_ = getattr(e, "code", "") or "unavailable"
        return _err(GitServerError(f"the enrolment could not be finished ({e})", code_, 503))
    g.event(name, "enrolled", addr, f"{f['hostname']} {f['url']}")
    try:
        svc.control.raise_alert(
            f"git_server_enrolled:{name}:{int(time.time())}", "machine_enrolled", "info",
            f"Git server {name} enrolled",
            f"Git server {name} ({f['url']}, admin {f['admin_user']}) enrolled from "
            f"{f['hostname'] or '?'} at {addr or '?'}. If you didn't run its installer, delete "
            "it on Access → Git servers.", {})
    except Exception:                                            # noqa: BLE001
        pass
    from . import __version__
    from .releases import effective
    return JSONResponse({"server": name, "report_token": report, "router_version": __version__,
                         "backup_alert_hours": cfg.git_servers.backup_alert_hours,
                         # v0.181.357 (R1): the open route's answer. git-server.sh reads GitHub
                         # only, so a git server gets no read account (v0.181.363)
                         "release_sources": effective(request.app.state.services, request)},
                        headers={"Cache-Control": "no-store"})


def _clip_status(b: dict) -> dict:
    def num(v):
        ok = isinstance(v, (int, float)) and not isinstance(v, bool)
        return ok and v == v and abs(v) < 1e12                  # never NaN or infinity

    def text(v, n):
        return re.sub(r"[\x00-\x1f]", "", v)[:n] if isinstance(v, str) else None
    out: dict = {}
    for k in STATUS_NUM:
        if num(b.get(k)):
            v = b[k]
            out[k] = round(float(v), 2) if isinstance(v, float) else int(v)
    for k in STATUS_TEXT:
        if text(b.get(k), 40) is not None:
            out[k] = text(b[k], 40)
    bk = b.get("backup")
    if isinstance(bk, dict):
        kb: dict = {}
        if isinstance(bk.get("ok"), bool):
            kb["ok"] = bk["ok"]
        for k in BACKUP_NUM:
            if num(bk.get(k)):
                kb[k] = float(bk[k]) if k in ("last_ts", "size_mb", "tried_ts") else int(bk[k])
        for k in BACKUP_TEXT:
            if text(bk.get(k), MAX_TEXT) is not None:
                kb[k] = text(bk[k], MAX_TEXT)
        out["backup"] = kb
    return out


@router.post(STATUS_PATH)
async def report_status(request: Request):
    """The server's status every few minutes, with its own report token (no client key)."""
    svc = _svc(request)
    g = store_svc(svc)
    auth = request.headers.get("authorization") or ""
    tok = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    row = g.by_token(tok)
    if not row:
        return _err(GitServerError("unknown git server token: enrol the server again",
                                   "bad_token", 401))
    try:
        b = await _body(request)
    except GitServerError as e:
        return _err(e)
    st = _clip_status(b)
    g.report(row["name"], st)
    return {"ok": True, "server": row["name"],
            "backup_alert_hours": _settings(svc).backup_alert_hours,
            **({"backup_now": True} if backup_now(svc, row["name"], st) else {})}


# ----------------------------------------------------------------------------- Fleet rows

def fleet_rows(svc, now: float) -> list[dict]:
    """One Fleet row per git server (fleet.build adds them)."""
    out = []
    try:
        rows = store_svc(svc).list()
    except Exception:                                            # noqa: BLE001
        return out
    for r in rows:
        v = view(svc, r, now)
        st = v["status"]
        b = st.get("backup") if isinstance(st.get("backup"), dict) else {}
        out.append({"name": r["name"], "state": v["state"], "problems": v["problems"],
                    "last_seen": v["last_seen"], "version": str(st.get("foundry") or ""),
                    "forgejo": str(st.get("forgejo") or ""), "disk_pct": st.get("disk_pct"),
                    "repos": st.get("repos"), "last_backup": b.get("last_ts"),
                    "backup_ok": b.get("ok"), "url": v["url"]})
    return out
