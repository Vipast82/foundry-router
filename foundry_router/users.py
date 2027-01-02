"""Users and signing in (Roblox game factory plan 10.1-10.2, phase 4 item 4.1, v0.181.315).

A user is a name, a role (`admin` or `user`), a password (scrypt hash, never shown), enabled,
`roblox_user_id` (the Roblox account their slots sign in to, D23) and "include in training
exports" (D15). Users live in the router database (`users`), never in the config file.

`users_auth.enabled` (Access → Users, off by default) turns signing in on:

  * every /admin path needs a session or an admin-scoped key (client_auth.protect_admin is
    implied), and the web pages show a sign-in page (/ui/login) instead of asking for a key;
  * a session is an HttpOnly, SameSite=Strict cookie (`fr_ui`, path /) plus a readable CSRF
    cookie (`fr_csrf`) the pages echo in `X-Foundry-CSRF` on every write; a write that comes
    with the session cookie needs that header and a same-origin request. One session works
    for /ui, the Automation and Setup pages and the control center;
  * sign-in goes over the HTTPS listener (secrets.https_enabled, 11436) unless "allow sign-in
    over HTTP" is on (off by default, D12). Five wrong tries in a row (per name and per
    address) make each further try wait 30 s, as the secret store's unlock does;
  * a client address allow-list (D13): only private ranges (and loopback) reach the router,
    or the ranges the admin lists; the address of the admin who saved the list is always kept,
    so the admin can never lock themselves out. The socket's own peer address counts, never
    X-Forwarded-For (a header anyone can send), unless a trusted proxy wrote it (proxy_trust.py).

Only an admin user may use the admin pages. A `user` gets their own pages (My account, the New
Roblox game page) and the control center for the projects they own (owners and data filters,
v0.181.316 onward).

Turning users on needs an enabled admin user with a password, and the HTTPS listener, a trusted
reverse proxy this page is open through over https, or the HTTP switch. Turning the HTTPS listener on is a router restart, an owner step.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
import weakref
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from . import proxy_trust

COOKIE = "fr_ui"
CSRF_COOKIE = "fr_csrf"
CSRF_HEADER = "x-foundry-csrf"
ROLES = ("admin", "user")
NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,31}\Z")
MIN_PASSWORD = 10
TRY_LIMIT = 5                       # wrong tries in a row before each further try waits
TRY_WAIT_S = 30
log = logging.getLogger(__name__)
TRY_FORGET_S = 900                      # a key's count starts again after 15 min
MAX_PINS = 8
MAX_LOGIN_BODY = 4096
HOST_PREFIX = "__Host-"
KDF = {"n": 2 ** 14, "r": 8, "p": 1}
PRIVATE = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16",
           "::1/128", "fc00::/7", "fe80::/10")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS users (
      name TEXT PRIMARY KEY, role TEXT NOT NULL, pw_hash TEXT, enabled INTEGER NOT NULL DEFAULT 1,
      roblox_user_id INTEGER, training_include INTEGER NOT NULL DEFAULT 0,
      created_ts REAL, updated_ts REAL)""",
    "CREATE TABLE IF NOT EXISTS users_meta (key TEXT PRIMARY KEY, value TEXT)",
    """CREATE TABLE IF NOT EXISTS ui_sessions (
      token_hash TEXT PRIMARY KEY, user TEXT NOT NULL, role TEXT NOT NULL, csrf TEXT NOT NULL,
      created_ts REAL, expires_ts REAL, last_seen REAL, addr TEXT, via TEXT)""",
)


class UserError(Exception):
    def __init__(self, message: str, code: str = "bad_request", status: int = 400, **extra):
        super().__init__(message)
        self.code, self.status, self.extra = code, status, extra


# ------------------------------------------------------------------------------ personas
MAX_PERSONAS = 100
NO_PERSONA = "\x00none"           # a limit that leaves nothing (key and user lists disjoint)


def clean_personas(v) -> Optional[str]:
    """v0.181.338 (D45): the Users page's allowed personas as stored: a JSON list of persona
    names, or None for every persona (an empty list)."""
    if v in (None, ""):
        return None
    if isinstance(v, str):
        v = [x.strip() for x in v.split(",")]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise UserError("personas is a list of persona names", "bad_personas")
    out = []
    for x in v:
        x = x.strip()
        if not x:
            continue
        if len(x) > 80 or any(ord(ch) < 32 for ch in x):
            raise UserError(f"not a persona name: {x[:40]!r}", "bad_personas")
        if x not in out:
            out.append(x)
    if len(out) > MAX_PERSONAS:
        raise UserError(f"at most {MAX_PERSONAS} personas", "bad_personas")
    return json.dumps(out) if out else None


def personas_of_row(r) -> list:
    try:
        v = json.loads((r or {}).get("personas") or "[]")
    except (TypeError, ValueError):
        return [NO_PERSONA]                 # unreadable: allows nothing (fail closed)
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else [NO_PERSONA]


def limit_personas(key_list, user_list) -> list:
    """The personas a user's key may use: the key's own list within the user's (either empty
    = no limit from that side). Disjoint lists leave nothing."""
    key_list, user_list = list(key_list or []), list(user_list or [])
    if not user_list:
        return key_list
    if not key_list:
        return user_list
    both = [p for p in key_list if p in user_list or p.split(":")[0] in user_list]
    return both or [NO_PERSONA]


def user_personas(svc, name: str) -> list:
    """The personas user `name` is allowed ([] = every persona)."""
    store_svc(svc)
    return personas_of_row(svc.db.query_one("SELECT personas FROM users WHERE name=?",
                                            (str(name or ""),)))


# ------------------------------------------------------------------------------ passwords

def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=KDF["n"], r=KDF["r"], p=KDF["p"],
                       dklen=32, maxmem=64 * 1024 * 1024)
    b = base64.b64encode
    return f"scrypt${KDF['n']}${KDF['r']}${KDF['p']}${b(salt).decode()}${b(h).decode()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        alg, n, r, p, salt, h = str(stored or "").split("$")
        if alg != "scrypt":
            return False
        want = base64.b64decode(h)
        got = hashlib.scrypt(pw.encode("utf-8"), salt=base64.b64decode(salt), n=int(n),
                             r=int(r), p=int(p), dklen=len(want), maxmem=64 * 1024 * 1024)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


# a fixed hash to spend the same time on an unknown name as on a wrong password
_DUMMY = hash_password(secrets.token_urlsafe(12))


def _th(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


# ------------------------------------------------------------------------------ addresses

def networks(ranges) -> list:
    out = []
    for r in ranges or ():
        try:
            out.append(ipaddress.ip_network(str(r).strip(), strict=False))
        except ValueError:
            continue
    return out


def address_allowed(addr: str, cfg_ua, pinned=()) -> bool:
    """Whether a peer address may reach the router while users are on. `pinned`: the
    addresses of the admins who saved the settings (Users.pinned), always allowed."""
    if not getattr(cfg_ua, "allowlist_enabled", True):
        return True
    try:
        ip = ipaddress.ip_address((addr or "").split("%")[0])
    except ValueError:
        return False                    # no socket address (a test client, a unix socket)
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True
    ranges = list(getattr(cfg_ua, "allowlist", None) or []) or list(PRIVATE)
    return any(ip in n for n in networks(ranges + list(pinned or ())) if n.version == ip.version)


# ------------------------------------------------------------------------------ host names
HOST_RE = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9-]{0,62})(\.[a-z0-9]([a-z0-9-]{0,62}))*\.?\Z")
MAX_HOST_NAMES = 50
_OWN_NAMES: dict = {}


def host_only(h) -> str:
    """The name or address of a Host header, lower case, without port or brackets."""
    h = str(h or "").strip().lower()
    if h.startswith("["):
        return h[1:h.find("]")] if "]" in h else h[1:]
    if h.count(":") == 1:
        h = h.split(":", 1)[0]
    return h.rstrip(".")


def clean_host_names(v) -> list:
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise UserError("host_names is a list of names", "bad_host")
    out = []
    for x in v:
        x = x.strip().lower().rstrip(".")
        if not x:
            continue
        if len(x) > 253 or not HOST_RE.match(x) or x == "*":
            raise UserError(f"not a host name: {x[:60]!r}", "bad_host")
        if x.startswith("*.") and x[2:].count(".") < 1:
            # "*.com" or "*.lan" would let nearly any name in
            raise UserError(f"{x}: a wildcard needs at least two labels after '*.' "
                            "(e.g. *.home.lan)", "bad_host")
        if x not in out:
            out.append(x)
    if len(out) > MAX_HOST_NAMES:
        raise UserError(f"at most {MAX_HOST_NAMES} host names", "bad_host")
    return out


def _read_own_names(slow: bool) -> list:
    import socket
    names = {"localhost"}
    for f in ((socket.gethostname, socket.getfqdn) if slow else (socket.gethostname,)):
        try:
            n = str(f() or "").lower().rstrip(".")
            if n:
                names.add(n)
                names.add(n.split(".")[0])
        except Exception:                                        # noqa: BLE001
            pass
    try:
        from .config import data_dir
        from .tls import cert_names, paths
        names |= set(cert_names(paths(data_dir())[0]))
    except Exception:                                            # noqa: BLE001
        pass
    return sorted(names)


def _refresh_own_names() -> None:
    try:
        _OWN_NAMES.update(names=_read_own_names(True), at=time.time())
    finally:
        _OWN_NAMES["busy"] = False


def own_host_names() -> list:
    """localhost, this machine's names and the HTTPS certificate's names. The full read (the
    machine's DNS name, a reverse lookup that can take seconds) runs on a thread once a
    minute, never on the request; until the first one finishes, the fast names are used."""
    now = time.time()
    if "names" not in _OWN_NAMES:
        _OWN_NAMES.update(names=_read_own_names(False), at=0)
    if _OWN_NAMES.get("at", 0) <= now - 60 and not _OWN_NAMES.get("busy"):
        _OWN_NAMES["busy"] = True
        threading.Thread(target=_refresh_own_names, daemon=True,
                         name="own-host-names").start()
    return list(_OWN_NAMES["names"])


_HOSTS_SEEN: dict = {}            # host -> (last ts, client), while users are on
MAX_HOSTS_SEEN = 200


def note_host(header, client: str) -> None:
    """The host names clients reached the router by (for the check's "would refuse" list)."""
    h = host_only(str(header or "")[:300])[:253]
    if not h:
        return
    if len(_HOSTS_SEEN) >= MAX_HOSTS_SEEN and h not in _HOSTS_SEEN:
        oldest = min(_HOSTS_SEEN, key=lambda k: _HOSTS_SEEN[k][0])
        _HOSTS_SEEN.pop(oldest, None)
    _HOSTS_SEEN[h] = (time.time(), str(client or "")[:80])


def hosts_refused(ua, names=None, public: str = "") -> list:
    """Host names clients used in the last day that the check would refuse."""
    probe = type("UA", (), {"host_check": True,
                            "host_names": list(names if names is not None else
                                               getattr(ua, "host_names", None) or [])})()
    now = time.time()
    return [{"host": h, "client": c} for h, (t, c) in sorted(_HOSTS_SEEN.items())
            if now - t < 86400 and not host_allowed(h, probe, public)][:20]


def host_allowed(header, ua, public: str = "") -> bool:
    """The Host header passes the host name check (or the check is off). An address is always
    allowed (rebinding needs a name), and so is a request without a Host header, and `public`,
    the name in the router's public address (proxy_trust.public_host)."""
    if not getattr(ua, "host_check", False):
        return True
    h = host_only(header)
    if not h:
        return True
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        pass
    if h == "localhost" or h.endswith(".localhost"):
        return True
    names = set(own_host_names()) | set(getattr(ua, "host_names", None) or [])
    if h in names or (public and h == public):
        return True
    return any(n.startswith("*.") and h.endswith(n[1:]) and len(h) > len(n) - 1
               for n in names)


# ------------------------------------------------------------------------------ the store

class Users:
    """Users and their sessions in the router database. Thread-safe (the db is)."""

    def __init__(self, db, clock=time.time):
        self.db, self.clock = db, clock
        for s in SCHEMA:
            self.db.execute(s)
        cols = {r["name"] for r in self.db.query("PRAGMA table_info(users)")}
        if "personas" not in cols:
            # v0.181.338 (D45): the personas an admin allows this user (JSON list; NULL = all)
            self.db.execute("ALTER TABLE users ADD COLUMN personas TEXT")
        self._tries: dict[str, list] = {}           # key -> [fails in a row, last fail ts]
        self._tlock = threading.Lock()
        self._wlock = threading.RLock()             # the last-admin check and its write
        self._pinned: Optional[list] = None
        self.get_cfg = None                         # () -> AppConfig (store() sets it)

    # --- the admins' own addresses (never locked out by the allow-list)
    def pinned(self) -> list:
        if self._pinned is None:
            import json
            r = self.db.query_one("SELECT value FROM users_meta WHERE key='pinned'")
            try:
                v = json.loads(r["value"]) if r else []
            except (ValueError, TypeError):
                v = []
            self._pinned = [str(x) for x in v if networks([x])] if isinstance(v, list) else []
        return list(self._pinned)

    def _save_pins(self, cur: list) -> list:
        import json
        self.db.execute("INSERT OR REPLACE INTO users_meta (key, value) VALUES ('pinned', ?)",
                        (json.dumps(cur),))
        self._pinned = list(cur)
        return list(cur)

    def pin(self, addr: str) -> list:
        with self._wlock:                 # v0.181.335: never between a removal's check and write
            return self._pin(addr)

    def _pin(self, addr: str) -> list:
        if not addr or not networks([addr]):
            return self.pinned()
        cur = self.pinned()
        if addr in cur:
            return cur
        if len(cur) >= MAX_PINS:
            raise UserError(f"{MAX_PINS} addresses are kept already: remove one under "
                            "Access → Users first", "too_many_pins", 409)
        return self._save_pins(cur + [addr])

    def unpin(self, addr: str) -> list:
        with self._wlock:
            cur = self.pinned()
            if addr not in cur:
                raise UserError(f"{addr} is not a kept address", "not_found", 404)
            return self._save_pins([p for p in cur if p != addr])

    # --- users
    def list(self) -> list[dict]:
        rows = self.db.query("SELECT * FROM users ORDER BY name")
        return [self._out(r) for r in rows]

    def get(self, name: str) -> Optional[dict]:
        r = self.db.query_one("SELECT * FROM users WHERE name=?", (name,))
        return self._out(r) if r else None

    @staticmethod
    def _out(r: dict) -> dict:
        return {"name": r["name"], "role": r["role"], "enabled": bool(r["enabled"]),
                "has_password": bool(r.get("pw_hash")),
                "roblox_user_id": r.get("roblox_user_id"),
                "training_include": bool(r.get("training_include")),
                "personas": personas_of_row(r),
                "created_ts": r.get("created_ts"), "updated_ts": r.get("updated_ts")}

    def admins_with_password(self, but: str = "") -> int:
        r = self.db.query_one("SELECT COUNT(*) AS n FROM users WHERE role='admin' AND enabled=1 "
                              "AND pw_hash IS NOT NULL AND pw_hash != '' AND name != ?", (but,))
        return int((r or {}).get("n") or 0)

    @staticmethod
    def _rid(rid):
        if rid in ("", None):
            return None
        try:
            rid = int(rid)
        except (TypeError, ValueError):
            raise UserError("roblox_user_id is a number (the Roblox account's user id)",
                            "bad_roblox_user_id") from None
        if rid <= 0:
            raise UserError("roblox_user_id is a positive number", "bad_roblox_user_id")
        return rid

    def save(self, body: dict, users_on: bool) -> dict:
        """Create or update one user from the Users page (the allow-listed fields only).
        v0.181.319: the stored row is read inside the write lock, so a field the body leaves
        out keeps the value it has at the moment of the write (a save running beside an
        admin's change never writes an older role or enabled flag back)."""
        name = str(body.get("name") or "").strip().lower()
        if not NAME_RE.match(name):
            raise UserError("a user name is 2-32 characters: lower-case letters, digits, "
                            "'.', '_' or '-', starting with a letter", "bad_name")
        if "role" in body and str(body.get("role") or "") not in ROLES:
            raise UserError("role is admin or user", "bad_role")
        rid_in = self._rid(body["roblox_user_id"]) if "roblox_user_id" in body else None
        personas_in = clean_personas(body["personas"]) if "personas" in body else None
        pw = body.get("password")
        new_hash = None
        if pw not in (None, ""):
            pw = str(pw)
            if len(pw) < MIN_PASSWORD:
                raise UserError(f"a password has at least {MIN_PASSWORD} characters",
                                "weak_password")
            new_hash = hash_password(pw)          # slow: outside the lock
        # read before the lock only to tell "make a new user" from "change this one": a user
        # of this name made meanwhile is refused (409), never overwritten
        was = self.db.query_one("SELECT name FROM users WHERE name=?", (name,))
        with self._wlock:
            cur = self.db.query_one("SELECT * FROM users WHERE name=?", (name,))
            role = str(body.get("role") or (cur or {}).get("role") or "user")
            enabled = bool(body["enabled"]) if "enabled" in body \
                else bool((cur or {"enabled": 1})["enabled"])
            rid = rid_in if "roblox_user_id" in body else (cur or {}).get("roblox_user_id")
            train = bool(body["training_include"]) if "training_include" in body \
                else bool((cur or {}).get("training_include"))
            pw_hash = new_hash or (cur or {}).get("pw_hash")
            per = personas_in if "personas" in body else (cur or {}).get("personas")
            out = self._write(name, was, role, pw, pw_hash, enabled, rid, train, users_on,
                              per)
        _clear_owner_cache()                      # after the write (owners.key_refused)
        return out

    def set_own_password(self, name: str, role: str, new: str) -> None:
        """My account (v0.181.319): only the password, only while the user is still enabled
        with the role their session has; every session of theirs ends."""
        if len(str(new or "")) < MIN_PASSWORD:
            raise UserError(f"a password has at least {MIN_PASSWORD} characters", "weak_password")
        h = hash_password(str(new))
        with self._wlock:
            cur = self.db.query_one("SELECT * FROM users WHERE name=?", (name,))
            n = self.db.execute_count("UPDATE users SET pw_hash=?, updated_ts=? WHERE name=? AND "
                                      "enabled=1 AND role=?", (h, self.clock(), name, role))
            if not n:
                raise UserError("your account changed: sign in again", "login_required", 401)
            self._saved(name, cur)
            self.end_sessions(name)
        _clear_owner_cache()

    def _saved(self, name: str, before) -> None:
        for h in list(getattr(self, "saved_hooks", None) or []):
            h(name, before)                        # who made or changed it (key_makers.py)

    def set_own_rid(self, name: str, rid) -> dict:
        """My account (v0.181.319): only the Roblox user id, only while the user is enabled."""
        rid = self._rid(rid)
        with self._wlock:
            n = self.db.execute_count("UPDATE users SET roblox_user_id=?, updated_ts=? WHERE "
                                      "name=? AND enabled=1", (rid, self.clock(), name))
            if not n:
                raise UserError("your account changed: sign in again", "login_required", 401)
        return self.get(name)

    def new_session_if(self, user: str, role: str, addr: str, hours: float, via: str) -> dict:
        """A session only while the user is still enabled with that role (one lock with the
        writes above and the admin's saves)."""
        with self._wlock:
            r = self.db.query_one("SELECT role, enabled FROM users WHERE name=?", (user,))
            if not r or not r["enabled"] or r["role"] != role:
                raise UserError("your account changed: sign in again", "login_required", 401)
            return self._new_session(user, role, addr, hours, via)

    def _write(self, name, cur, role, pw, pw_hash, enabled, rid, train, users_on,
               personas=None) -> dict:
        was = cur
        cur = self.db.query_one("SELECT * FROM users WHERE name=?", (name,))
        if cur and not was:
            raise UserError(f"a user named {name!r} was just made: reload the page", "exists", 409)
        if not cur:
            # v0.181.339 (gap audit item 30): a user's machines are named <user>-<name> and
            # their keys <user>.<name>: a name inside another user's, or holding one, would
            # share them ("son" and "son-pc")
            for r in self.db.query("SELECT name FROM users"):
                o = str(r["name"])
                if any(name.startswith(o + s) or o.startswith(name + s) for s in ("-", ".")):
                    raise UserError(f"{name!r} overlaps the user {o!r} (their machines and keys "
                                    f"are named {o}-… and {o}.…): pick another name",
                                    "name_overlap", 409)
        if users_on and cur and cur["role"] == "admin" and cur["enabled"] and cur.get("pw_hash") \
                and (role != "admin" or not enabled or not pw_hash) \
                and not self.admins_with_password(but=name):
            raise UserError("this is the last admin who can sign in: make another admin first",
                            "last_admin", 409)
        now = self.clock()
        if cur:
            self.db.execute("UPDATE users SET role=?, pw_hash=?, enabled=?, roblox_user_id=?, "
                            "training_include=?, personas=?, updated_ts=? WHERE name=?",
                            (role, pw_hash, int(enabled), rid, int(train), personas, now, name))
            if not enabled or role != cur["role"] or (pw not in (None, "")):
                self.end_sessions(name)            # a changed role or password signs out
            if role != cur["role"] or bool(enabled) != bool(cur["enabled"]):
                for h in list(getattr(self, "changed_hooks", None) or []):
                    h(name)                        # v0.181.331: training spans follow it
        else:
            self.db.execute("INSERT INTO users (name, role, pw_hash, enabled, roblox_user_id, "
                            "training_include, personas, created_ts, updated_ts) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (name, role, pw_hash, int(enabled), rid, int(train), personas,
                             now, now))
        self._saved(name, cur)
        return self.get(name)

    def delete(self, name: str, users_on: bool) -> None:
        with self._wlock:
            cur = self.db.query_one("SELECT * FROM users WHERE name=?", (name,))
            if not cur:
                raise UserError(f"no user {name!r}", "not_found", 404)
            if users_on and cur["role"] == "admin" and cur["enabled"] and cur.get("pw_hash") \
                    and not self.admins_with_password(but=name):
                raise UserError("this is the last admin who can sign in: make another admin "
                                "first", "last_admin", 409)
            from .user_access import user_gone
            user_gone(self.db, name)       # v0.181.426: their own connections: closed to all
            self.db.execute("DELETE FROM users WHERE name=?", (name,))
            self._saved(name, cur)
            from .history import forget_person
            forget_person(self.db, name)
            self.end_sessions(name)
            from .owner_chat import user_gone as chat_gone
            chat_gone(self.db, name)       # v0.181.428: their name on what they wrote to an Owner
        _clear_owner_cache()

    # --- tries
    def _begin(self, keys) -> None:
        """One sign-in try: refused while any key has to wait, else counted as a failure
        BEFORE the password is checked (so a burst of tries at once is counted as it
        arrives), and taken back by _ok when it succeeds. A key's count starts again after
        TRY_FORGET_S without a failure."""
        now = self.clock()
        with self._tlock:
            w = 0.0
            for k in keys:
                fails, last = self._tries.get(k, [0, 0.0])
                if now - last > TRY_FORGET_S:
                    fails = 0
                if fails >= TRY_LIMIT:
                    w = max(w, TRY_WAIT_S - (now - last))
            if w > 0:
                raise UserError(f"too many wrong tries: wait {int(w) + 1} s and try again",
                                "try_later", 429, retry_after=int(w) + 1)
            prev = {}
            for k in keys:
                fails, last = self._tries.get(k, [0, 0.0])
                if now - last > TRY_FORGET_S:
                    fails, last = 0, 0.0
                prev[k] = last
                self._tries[k] = [fails + 1, now]
            if len(self._tries) > 5000:                    # never grows without end
                # entries that make nobody wait go first, the oldest of them first
                order = sorted(self._tries, key=lambda x: (self._tries[x][0] >= TRY_LIMIT,
                                                           self._tries[x][1]))
                for k in [k for k in order if k not in keys][:1000]:
                    self._tries.pop(k, None)
            return {"ts": now, "prev": prev}

    def _ok(self, keys, mark: Optional[dict] = None) -> None:
        """A try that succeeded is not a failure: take back the count _begin added, and the
        time it set when no failure came after it (so a sign-in that works never makes the
        address wait longer)."""
        with self._tlock:
            for k in keys:
                cur = self._tries.get(k)
                if cur:
                    cur[0] = max(0, cur[0] - 1)
                    if mark and cur[1] == mark["ts"] and k in mark["prev"]:
                        cur[1] = mark["prev"][k]
                    if not cur[0]:
                        self._tries.pop(k, None)

    @staticmethod
    def name_key(name: str) -> str:
        """The try-limit key of a name: a real name as it is, anything else one fixed key
        (never a raw string of any length kept in memory)."""
        return f"n:{name}" if NAME_RE.match(name) else "n:?"

    # --- sessions
    def login(self, name: str, password: str, addr: str, hours: float) -> dict:
        name = str(name or "").strip().lower()[:64]
        keys = (self.name_key(name), f"a:{limit_key(addr)}")
        mark = self._begin(keys)
        r = self.db.query_one("SELECT * FROM users WHERE name=?", (name,)) \
            if NAME_RE.match(name) else None
        good = check_password(str(password or "")[:1024], (r or {}).get("pw_hash") or _DUMMY)
        if not r or not good or not r["enabled"] or not r.get("pw_hash"):
            raise UserError("wrong name or password", "bad_login", 401)
        out = self._new_session(r["name"], r["role"], addr, hours, "password")
        self._ok(keys, mark)   # takes back this try only: earlier failures stay counted
        return out

    def again(self, name: str, password: str, addr: str) -> None:
        """The password of an admin who is signed in, asked for again for one step. Wrong ones
        count as wrong tries to sign in."""
        keys = (self.name_key(name), f"a:{limit_key(addr)}")
        mark = self._begin(keys)
        r = self.db.query_one("SELECT * FROM users WHERE name=?", (name,))
        good = check_password(str(password or "")[:1024], (r or {}).get("pw_hash") or _DUMMY)
        if not r or not good or not r["enabled"] or not r.get("pw_hash") or r["role"] != "admin":
            raise UserError("that is not your password", "wrong_password", 403)
        self._ok(keys, mark)

    def key_session(self, client: dict, addr: str, hours: float) -> dict:
        """A sign-in with an admin-scoped client key (plan 10.2: a name and password, or an
        API key). Keys have no owner before 4.2, so the session is the key's own."""
        if "admin" not in (client.get("scopes") or []) or "owner" in client["scopes"]:
            raise UserError("sign in with a key needs an admin-scoped key", "admin_key_required", 403)
        fp = self._key_fp(client["client_id"])
        if not fp:
            raise UserError("sign in with a key needs a saved client key", "admin_key_required", 403)
        if self._users_key(self._client(client["client_id"])):
            raise UserError("this key belongs to a user who is not an admin: it never signs in "
                            "as an admin", "admin_key_required", 403)
        return self._new_session(f"key:{client['client_id']}", "admin", addr, hours, "key:" + fp)

    def _users_key(self, c) -> bool:
        """v0.181.317: a key given to a user who is not an enabled admin never acts as an
        admin (plan 10.3), whatever its scopes say."""
        own = str(getattr(c, "owner", "") or "") if c is not None else ""
        if not own:
            return False
        u = self.db.query_one("SELECT role, enabled FROM users WHERE name=?", (own,))
        return bool(u) and not (u["role"] == "admin" and u["enabled"])

    def _client(self, name: str):
        cfg = self.get_cfg() if self.get_cfg else None
        for c in getattr(cfg, "clients", None) or []:
            if c.name == name:
                return c
        return None

    def _key_fp(self, name: str) -> str:
        """A short fingerprint of a client's current key (rotating it ends its sessions)."""
        c = self._client(name)
        k = (getattr(c, "key_hash", None) or getattr(c, "key", None)) if c else None
        if not k:
            return ""
        return hmac.new(self._secret(), str(k).encode(), hashlib.sha256).hexdigest()[:16]

    def _secret(self) -> bytes:
        if getattr(self, "_fp_secret", None) is None:
            r = self.db.query_one("SELECT value FROM users_meta WHERE key='fp_secret'")
            if not r:
                self.db.execute("INSERT OR IGNORE INTO users_meta (key, value) VALUES "
                                "('fp_secret', ?)", (secrets.token_hex(32),))
                r = self.db.query_one("SELECT value FROM users_meta WHERE key='fp_secret'")
            self._fp_secret = str(r["value"]).encode()
        return self._fp_secret

    # --- when users were last turned on: a session made before that never counts
    def on_since(self) -> float:
        if getattr(self, "_on_since", None) is None:
            r = self.db.query_one("SELECT value FROM users_meta WHERE key='on_since'")
            try:
                self._on_since = float(r["value"]) if r else 0.0
            except (TypeError, ValueError):
                self._on_since = 0.0
        return self._on_since

    def mark_on(self) -> None:
        now = self.clock()
        self.db.execute("INSERT OR REPLACE INTO users_meta (key, value) VALUES ('on_since', ?)",
                        (repr(now),))
        self._on_since = now

    def _new_session(self, user: str, role: str, addr: str, hours: float, via: str) -> dict:
        token, csrf, now = secrets.token_urlsafe(32), secrets.token_urlsafe(24), self.clock()
        exp = now + max(0.25, float(hours or 12)) * 3600
        self.db.execute("INSERT INTO ui_sessions (token_hash, user, role, csrf, created_ts, "
                        "expires_ts, last_seen, addr, via) VALUES (?,?,?,?,?,?,?,?,?)",
                        (_th(token), user, role, csrf, now, exp, now, (addr or "")[:64], via))
        self.db.execute("DELETE FROM ui_sessions WHERE expires_ts < ?", (now,))
        return {"token": token, "csrf": csrf, "user": user, "role": role, "expires_ts": exp}

    def session(self, token: str) -> Optional[dict]:
        """The live session for a cookie, or None (expired, ended, user gone or disabled)."""
        if not token:
            return None
        r = self.db.query_one("SELECT * FROM ui_sessions WHERE token_hash=?", (_th(token),))
        now = self.clock()
        if not r or (r.get("expires_ts") or 0) < now \
                or float(r.get("created_ts") or 0) < self.on_since():
            return None
        r = dict(r)
        if str(r["user"]).startswith("key:"):
            # a key's session lasts while that key does: same key, enabled, admin scope
            name = str(r["user"])[4:]
            c = self._client(name)
            if c is None or not c.enabled or "admin" not in (c.scopes or []) \
                    or self._users_key(c) \
                    or not hmac.compare_digest(("key:" + self._key_fp(name)).encode(),
                                               str(r.get("via") or "").encode()):
                return None
            r["projects"] = list(getattr(c, "projects", None) or [])
        else:
            u = self.db.query_one("SELECT role, enabled FROM users WHERE name=?", (r["user"],))
            if not u or not u["enabled"] or u["role"] != r["role"]:
                return None
            r["projects"] = []
        if now - float(r.get("last_seen") or 0) > 60:
            self.db.execute("UPDATE ui_sessions SET last_seen=? WHERE token_hash=?",
                            (now, r["token_hash"]))
        return r

    def logout(self, token: str) -> None:
        self.db.execute("DELETE FROM ui_sessions WHERE token_hash=?", (_th(token),))

    def end_sessions(self, user: str) -> int:
        return self.db.execute_count("DELETE FROM ui_sessions WHERE user=?", (user,))

    def end_all(self) -> int:
        return self.db.execute_count("DELETE FROM ui_sessions", ())

    def end_session(self, sid: str) -> int:
        if not re.fullmatch(r"[0-9a-f]{12}", sid or ""):
            raise UserError("a session id is 12 hex characters", "bad_session")
        return self.db.execute_count("DELETE FROM ui_sessions WHERE substr(token_hash,1,12)=?",
                                     (sid,))

    def sessions(self) -> list[dict]:
        now = self.clock()
        rows = self.db.query("SELECT * FROM ui_sessions WHERE expires_ts >= ? ORDER BY last_seen "
                             "DESC LIMIT 200", (now,))
        return [{"id": r["token_hash"][:12], "user": r["user"], "role": r["role"],
                 "created_ts": r["created_ts"], "expires_ts": r["expires_ts"],
                 "last_seen": r["last_seen"], "addr": r.get("addr") or "",
                 "via": str(r.get("via") or "").split(":")[0]} for r in rows]


# ------------------------------------------------------------------------------ helpers

def _clear_owner_cache() -> None:
    from .owners import clear_cache
    clear_cache()


def _file_too(svc) -> None:
    """v0.181.426: whose key is a user's may have changed: config.yaml says it for an older version."""
    from .access_kept import sync
    sync(svc)


def store(request_or_app) -> Users:
    app = getattr(request_or_app, "app", request_or_app)
    return store_svc(app.state.services)


def store_svc(svc) -> Users:
    u = getattr(svc, "users", None)
    if u is None:
        u = svc.users = Users(svc.db)
        u.get_cfg = lambda: svc.config_store.config
    return u


def cookie_names(scheme: str) -> tuple:
    """(session cookie, CSRF cookie) for a request's scheme: over HTTPS the __Host- names
    (Secure, this host and path / only, so a plain-HTTP page cannot plant one)."""
    return (HOST_PREFIX + COOKIE, HOST_PREFIX + CSRF_COOKIE) if scheme == "https" \
        else (COOKIE, CSRF_COOKIE)


def token_of(cookies, scheme: str) -> str:
    """The session cookie a request sent (the one its scheme uses)."""
    try:
        return str(cookies.get(cookie_names(scheme)[0]) or "")
    except Exception:                                            # noqa: BLE001
        return ""


def peer(scope_or_request) -> str:
    """The client's address: the socket's own peer, or the one a trusted proxy reported
    (proxy_trust.py). Never a header somebody else wrote."""
    scope = getattr(scope_or_request, "scope", scope_or_request)
    c = scope.get("client") if isinstance(scope, dict) else None
    return str((c or ("", 0))[0] or "")


_UNIQUE_LOCAL = ipaddress.ip_network("fc00::/7")


def limit_key(addr: str) -> str:
    """The address wrong tries are counted under. For a global IPv6 address its /64, any address of
    which one caller can take; a home device's own (fe80::/10, fc00::/7) each by itself."""
    try:
        ip = ipaddress.ip_address(str(addr or "").split("%")[0])
    except ValueError:
        return str(addr or "")
    if ip.version == 4 or ip.is_loopback:
        return str(addr)
    if ip.ipv4_mapped:
        return str(ip.ipv4_mapped)
    if ip.is_link_local or ip in _UNIQUE_LOCAL:
        return str(ip).split("%")[0]
    return str(ipaddress.ip_network(f"{ip}/64", strict=False))


def known_peer(scope_or_request) -> str:
    """peer(), but "" for a request through a trusted proxy that did not say for whom: the
    proxy's own address is no reason to let a stranger in."""
    return "" if proxy_trust.client_unknown(scope_or_request) else peer(scope_or_request)


def _cfg(request: Request):
    return request.app.state.services.config_store.config


def _ua(request: Request):
    from .config import UsersAuthConfig
    return getattr(_cfg(request), "users_auth", None) or UsersAuthConfig()


def _err(e: UserError) -> JSONResponse:
    headers = {"Retry-After": str(e.extra["retry_after"])} if "retry_after" in e.extra else None
    return JSONResponse({"error": {"message": str(e), "code": e.code, **e.extra}},
                        status_code=e.status, headers=headers)


def _secure(request: Request) -> bool:
    return proxy_trust.is_https(request)


def _set_cookies(resp, request: Request, out: dict) -> None:
    age = max(60, int(out["expires_ts"] - time.time()))
    sec = _secure(request)
    ck, cc = cookie_names(proxy_trust.scheme_of(request))
    resp.set_cookie(ck, out["token"], httponly=True, samesite="strict", secure=sec,
                    path="/", max_age=age)
    resp.set_cookie(cc, out["csrf"], httponly=False, samesite="strict", secure=sec,
                    path="/", max_age=age)
    if sec:                       # an older plain-HTTP pair never shadows the new one
        resp.delete_cookie(COOKIE, path="/")
        resp.delete_cookie(CSRF_COOKIE, path="/")


def _token(request: Request) -> str:
    return token_of(request.cookies, proxy_trust.scheme_of(request))


def _admin(request: Request) -> dict:
    """The caller. The middleware already applied the admin rule every /admin route has
    (client_auth.protect_admin, or always while users are on); a caller it let through
    with a key or a session must have the admin scope."""
    from .client_auth import current
    c = current()
    if c.get("client_id") not in (None, "anonymous") and "admin" not in (c.get("scopes") or []):
        raise UserError("the Users page is for admins", "admin_required", 403)
    return c


def _keyed_admin(c: dict) -> bool:
    return c.get("client_id") not in (None, "anonymous") and "admin" in (c.get("scopes") or [])


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except ValueError:
        raise UserError("body must be JSON") from None
    if not isinstance(b, dict):
        raise UserError("body must be a JSON object")
    return b


# ------------------------------------------------------------------------------ routes

router = APIRouter()
LOGIN_PAGE = __import__("pathlib").Path(__file__).resolve().parent / "ui" / "static" / "login.html"


@router.get("/ui/login")
async def login_page():
    return FileResponse(LOGIN_PAGE, media_type="text/html", headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                   "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                                   "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin"})


@router.post("/auth/login")
async def login(request: Request):
    from .admin_origin import cross_site
    from starlette.concurrency import run_in_threadpool as run_sync
    ua = _ua(request)
    try:
        if not ua.enabled:
            raise UserError("users are off on this router: the pages use an admin key",
                            "users_off", 409)
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        why = cross_site("POST", hdrs, proxy_trust.own_origin(request))
        if why:
            raise UserError(why, "csrf", 403)
        if not _secure(request) and not ua.allow_http_login:
            sec = _cfg(request).secrets
            host = (request.headers.get("host") or "").rsplit(":", 1)[0]
            base = proxy_trust.public_url(_cfg(request), request.app) \
                or (f"https://{host}:{sec.https_port}" if host else "")
            raise UserError("sign in over HTTPS: this router does not take passwords over plain "
                            "HTTP", "https_only", 403,
                            https_url=f"{base}/ui/login" if base else "")
        try:
            size = int(request.headers.get("content-length") or 0)
        except ValueError:
            size = 0
        if size > MAX_LOGIN_BODY:
            raise UserError("that sign-in is too large", "too_large", 413)
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_LOGIN_BODY:
                raise UserError("that sign-in is too large", "too_large", 413)
        try:
            b = __import__("json").loads(raw or b"null")
        except ValueError:
            raise UserError("body must be JSON") from None
        if not isinstance(b, dict):
            raise UserError("body must be a JSON object")
        users = store(request)
        addr = peer(request)
        if b.get("key"):
            from .client_auth import identify
            tries = (f"a:{limit_key(addr)}",)
            mark = users._begin(tries)
            client, _ = identify(_cfg(request),
                                 {"authorization": f"Bearer {str(b['key']).strip()[:512]}"})
            if not client:
                raise UserError("that key matches no client", "bad_login", 401)
            out = users.key_session(client, addr, ua.session_hours)
            users._ok(tries, mark)   # this try only: never clears earlier ones
        else:
            async with _login_slots():
                out = await run_sync(users.login, b.get("username") or b.get("name") or "",
                                     b.get("password") or "", addr, ua.session_hours)
    except UserError as e:
        if e.code in ("bad_login", "try_later", "admin_key_required"):
            _event(request, "warning", f"sign-in refused from {peer(request) or '?'}: {e.code}")
        return _err(e)
    _event(request, "info", f"{out['user']} signed in from {addr or '?'}")
    resp = JSONResponse({k: v for k, v in out.items() if k != "token"})
    _set_cookies(resp, request, out)
    return resp


_SLOTS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _login_slots():
    """At most 4 password checks at once (each scrypt takes 16 MB and a thread), one
    semaphore per event loop (kept only while that loop lives)."""
    import asyncio
    loop = asyncio.get_running_loop()
    sem = _SLOTS.get(loop)
    if sem is None:
        sem = _SLOTS[loop] = asyncio.Semaphore(4)
    return sem


def _event(request: Request, level: str, msg: str) -> None:
    try:
        request.app.state.services.db.log_event(level, "users", msg[:300])
    except Exception:                                            # noqa: BLE001
        log.debug("users event not written", exc_info=True)


@router.get("/auth/session")
async def session_info(request: Request):
    ua = _ua(request)
    s = store(request).session(_token(request)) if ua.enabled else None
    if not s:
        return JSONResponse({"error": {"message": "not signed in", "code": "login_required"},
                             "users_enabled": bool(ua.enabled)}, status_code=401)
    return {"user": s["user"], "role": s["role"], "expires_ts": s["expires_ts"],
            "users_enabled": True}


@router.post("/auth/logout")
async def logout(request: Request):
    from .admin_origin import cross_site
    why = cross_site("POST", {k.lower(): v for k, v in request.headers.items()},
                     proxy_trust.own_origin(request))
    if why:
        return _err(UserError(why, "csrf", 403))
    tok = _token(request)
    users = store(request)
    s = users.session(tok)
    if s and not hmac.compare_digest((request.headers.get(CSRF_HEADER) or "").encode(),
                                     (s["csrf"] or "").encode()):
        return _err(UserError("missing or wrong CSRF token", "csrf", 403))
    if tok:
        users.logout(tok)
    resp = JSONResponse({"ok": True})
    for name in (COOKIE, CSRF_COOKIE):
        resp.delete_cookie(name, path="/")
        resp.delete_cookie(HOST_PREFIX + name, path="/", secure=True)
    return resp


def _settings_out(request: Request) -> dict:
    ua = _ua(request)
    sec = _cfg(request).secrets
    return {"enabled": ua.enabled, "allow_http_login": ua.allow_http_login,
            "session_hours": ua.session_hours, "allowlist_enabled": ua.allowlist_enabled,
            "allowlist": list(ua.allowlist), "pinned": store(request).pinned(),
            "host_check": bool(ua.host_check), "host_names": list(ua.host_names),
            "own_host_names": own_host_names(), "your_host": host_only(request.headers.get("host")),
            "hosts_refused": hosts_refused(ua, public=proxy_trust.public_host(_cfg(request), request.app)),
            "private_ranges": list(PRIVATE), "https_enabled": bool(sec.https_enabled),
            "https_running": _tls_running(request),
            "restart_needed": bool(ua.enabled and getattr(request.app.state, "proxy_headers",
                                                          False)),
            "admins": [{"name": u["name"], "updated_ts": u["updated_ts"]}
                       for u in store(request).list() if u["role"] == "admin" and u["enabled"]],
            "https_port": sec.https_port, "your_address": peer(request),
            "would_refuse": _would_refuse(request, ua),
            "keyless_personas": list(ua.keyless_personas),
            "keyless_media": bool(ua.keyless_media),
            "keyless_seen": keyless_seen(request.app.state.services)}


def keyless_seen(svc) -> list:
    """v0.181.371: the programs that called without a key in the last week, newest first, so
    turning users on does not cut one off unseen: {addr, program, personas, calls, last, kinds}.
    Text calls come from the request log. Pictures, speech, video and transcriptions have no
    row there: those come from what the middleware saw since the router started."""
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    try:
        rows = svc.db.ro_query(
            "SELECT client_addr, user_agent, persona, COUNT(*) AS n, MAX(ts) AS last FROM "
            "request_log WHERE ts >= ? AND (client_id IS NULL OR client_id IN ('', 'anonymous')) "
            "GROUP BY client_addr, user_agent, persona ORDER BY last DESC", (since,))
    except Exception:                                            # noqa: BLE001
        return []
    out: dict = {}
    for r in rows:
        if not r["client_addr"] and not r["user_agent"]:
            continue                                     # the router's own work, no request
        k = (r["client_addr"] or "", r["user_agent"] or "")
        x = out.setdefault(k, {"addr": k[0], "program": k[1][:80], "personas": [], "calls": 0,
                               "last": r["last"], "kinds": ["inference"]})
        x["calls"] += int(r["n"])
        if r["persona"] and r["persona"] not in x["personas"]:
            x["personas"].append(r["persona"])
    from .client_keys import activity
    for m in activity.keyless_media():
        k = (m["addr"], m["agent"])
        x = out.setdefault(k, {"addr": k[0], "program": k[1][:80], "personas": [], "calls": 0,
                               "last": datetime.fromtimestamp(m["last_ts"],
                                                              timezone.utc).isoformat(),
                               "kinds": []})
        x["calls"] += int(m["count"])
        x["kinds"].append("media")
    return sorted(out.values(), key=lambda x: str(x["last"]), reverse=True)[:20]


def _machine_count(svc) -> int:
    """Workstations, slots and git servers on this router, those with an open code included."""
    from .git_servers import store_svc
    ms = getattr(svc, "machines", None)
    return (len(ms.list()) if ms else 0) + len(store_svc(svc).list())


OTHER_SITE = "this page could then change nothing: the router would take it for another site"


def lockout(request: Request, new) -> str:
    """Why the admin who sends this request could not come back the same way once the config `new`
    is in use, or "". (Access → Secrets asks before it saves the reverse proxy.)"""
    ua = new.users_auth
    seen = proxy_trust.seen_as(request, new)
    # the origin check of every page, with users off too
    from .admin_origin import cross_site
    hdrs = {k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in proxy_trust.asked(request)["headers"]}
    if not seen["via"] and proxy_trust.networks(new):
        hdrs.pop("x-forwarded-host", None)
    foreign = cross_site("POST", hdrs, proxy_trust.public_url(new) if seen["via"] else "")
    if foreign and not ua.enabled:
        return OTHER_SITE
    if not ua.enabled:
        return ""
    if ua.allowlist_enabled and not address_allowed("" if seen["unknown"] else seen["client"], ua,
                                                    store(request).pinned()):
        return ("this proxy does not say which address you come from (X-Forwarded-For), so the "
                "address allow-list (Access → Users) would refuse everybody behind it: set that "
                "header on the proxy first" if seen["unknown"] else
                f"you would come from {seen['client']}, which the address allow-list (Access → "
                "Users) does not let in: add it there first")
    host = request.headers.get("host")
    if not host_allowed(host, ua, proxy_trust.public_host(new)):
        return (f"this page is open as {host_only(host)!r}, which the host name check (Access → "
                "Users) would then refuse: add it to the host names there first")
    if foreign:
        return OTHER_SITE
    if not ua.allow_http_login and proxy_trust.is_https(request) and not seen["https"]:
        return ("this page would then count as plain HTTP, and signing in over HTTP is off, so you "
                "could not sign in here again")
    return ""


def _tls_running(request: Request) -> bool:
    return bool(getattr(request.app.state, "tls", None))


def _would_refuse(request: Request, ua) -> list:
    """Clients seen in the last day whose address the allow-list would refuse (so turning
    users on does not silently cut off a fleet machine on Tailscale or IPv6)."""
    from .client_keys import activity
    now, out = time.time(), []
    pins = store(request).pinned()
    for name, s in (activity.snapshot().get("seen") or {}).items():
        a = str(s.get("addr") or "")
        if a and now - float(s.get("last_ts") or 0) < 86400 and not address_allowed(a, ua, pins):
            out.append({"client": name, "addr": a})
    return out[:20]


@router.get("/admin/api/users")
async def users_view(request: Request):
    try:
        _admin(request)
    except UserError as e:
        return _err(e)
    u = store(request)
    from starlette.concurrency import run_in_threadpool
    return {"settings": await run_in_threadpool(_settings_out, request), "users": u.list(),
            "sessions": u.sessions(),
            "roles": list(ROLES), "min_password": MIN_PASSWORD}


@router.post("/admin/api/users")
async def users_save(request: Request):
    """{name, role?: admin|user, enabled?, password?, personas?: [names]|null, roblox_user_id?,
    training_include?}: add a user or change the fields given."""
    from starlette.concurrency import run_in_threadpool as run_sync
    try:
        actor = _admin(request)
        b = await _body(request)
        allowed = {"name", "role", "enabled", "roblox_user_id", "training_include", "password",
                   "personas"}
        extra = sorted(set(b) - allowed)
        if extra:
            raise UserError(f"unknown field(s): {', '.join(extra)}", "unknown_field")
        svc = request.app.state.services
        users = store(request)
        from .usage_stop import by_program, proof_need, the_owner, who_may
        about_admin = b.get("role") == "admin" or any(
            u["name"] == str(b.get("name") or "").strip().lower() and u["role"] == "admin"
            for u in users.list())
        if about_admin and svc.usage_guard.stops() and not the_owner() \
                and users.admins_with_password():
            # v0.181.403: no key makes itself the sign-in that lets Claude or ChatGPT go on
            who = who_may(svc.config_store.config)
            raise UserError(f"while Claude or ChatGPT is stopped: {who['need']}", who["code"], 403)
        if about_admin and not the_owner() and by_program(svc.config_store.config) \
                and not svc.usage_guard.keys_open():
            raise UserError(proof_need("an admin's account"), "own_key_needed", 403)
        if b.get("role") == "admin" and not the_owner() and users.admins_with_password() and not any(
                u["name"] == str(b.get("name") or "").strip().lower() and u["role"] == "admin"
                for u in users.list()):
            from .user_access import needs_admin       # v0.181.426
            if no := needs_admin(svc, "a new admin"):
                raise UserError(no[0], no[1], 403)
        before: dict = {}

        def _save():
            from .owners import first_admin, forget
            from . import slot_pool as SP
            # the slot pool's lock first, then the users' lock (the order set_owner and a slot
            # move take them in)
            with SP._MOVE_LOCK, users._wlock:     # v0.181.316: a new user inherits no stale owner entry
                name = str(b.get("name") or "").strip().lower()
                cur = users.db.query_one("SELECT role, enabled FROM users WHERE name=?", (name,))
                before["cur"] = cur
                before["first"] = first_admin(svc)
                new = cur is None
                if new and NAME_RE.match(name):
                    forget(svc, name)      # before the user exists, so a failure leaves nothing
                elif cur is not None and ("role" in b or "enabled" in b):
                    # v0.181.324: a slot never comes under another Roblox account this way
                    role = str(b.get("role") or cur["role"])
                    enabled = bool(b["enabled"]) if "enabled" in b else bool(cur["enabled"])
                    try:
                        why = SP.role_change_refusal(svc, name, role, enabled)
                    except Exception as e:                       # noqa: BLE001
                        raise UserError(f"the slots' Roblox sign-ins could not be checked ({e}): "
                                        "try again in a moment", "unavailable", 503)
                    if why:
                        raise UserError(why, "signin", 409)
                return users.save(b, bool(_ua(request).enabled))
        out = await run_sync(_save)
        if about_admin and _ua(request).enabled and not the_owner():
            svc.control.raise_alert(
                f"admin_by_key:{out['name']}:{int(time.time())}", "usage", "warning",
                f"The admin account {out['name']} was made or changed with a key",
                f"By {actor.get('client_id')}. An admin who signs in may let Claude and ChatGPT "
                "go on after a usage stop and raise their limits.", {})
    except UserError as e:
        return _err(e)
    was = before.get("cur")
    if was and was["enabled"] and (not out["enabled"]
                                   or (was["role"] == "admin" and out["role"] != "admin")):
        # v0.181.371: what the user's keys hold ends: the sessions, the holds and the ssh key a
        # slot host trusts. A key nobody was given acts for the first admin: when that was this
        # user, those end too (as on the Owners card)
        from .owners import _live
        from .ui.setup_routes import end_key_access
        for c in list(svc.config_store.config.clients or []):
            own = _live(svc, str(getattr(c, "owner", "") or ""))
            if (own or before.get("first")) == out["name"]:
                end_key_access(svc, c.name)
    await run_sync(_file_too, svc)
    request.app.state.services.db.log_event(
        "info", "users", f"user {out['name']} saved by {actor.get('client_id')} "
        f"(role {out['role']}, {'enabled' if out['enabled'] else 'disabled'}"
        f"{', password set' if b.get('password') else ''})")
    return {"user": out}


@router.post("/admin/api/users/{name}/delete")
async def users_delete(request: Request, name: str):
    from starlette.concurrency import run_in_threadpool as run_sync
    try:
        actor = _admin(request)
        from .owners import owned_by
        users = store(request)
        users_on = bool(_ua(request).enabled)
        from .usage_stop import the_owner, who_may
        svc = request.app.state.services
        if svc.usage_guard.stops() and not the_owner() and any(
                u["name"] == name.strip().lower() and u["role"] == "admin" for u in users.list()):
            who = who_may(svc.config_store.config)               # v0.181.403
            raise UserError(f"while Claude or ChatGPT is stopped: {who['need']}", who["code"], 403)

        def _delete():             # in a thread: the lock is never held on the event loop
            with users._wlock:     # v0.181.316: no owner can be set between check and delete
                held = owned_by(request.app.state.services, name)
                if held:           # nothing may point at a user who is gone
                    raise UserError(f"{name} still owns {', '.join(held[:5])}"
                                    f"{' and more' if len(held) > 5 else ''}: give them to "
                                    "someone else first (Owners, below)", "still_owns", 409)
                users.delete(name, users_on)
        await run_sync(_delete)
        await run_sync(_file_too, svc)
    except UserError as e:
        return _err(e)
    request.app.state.services.db.log_event(
        "info", "users", f"user {name} deleted by {actor.get('client_id')}")
    return {"ok": True}


@router.post("/admin/api/users/pins/remove")
async def pin_remove(request: Request):
    try:
        actor = _admin(request)
        b = await _body(request)
        addr = str(b.get("addr") or "")
        users = store(request)
        me = known_peer(request)

        def _remove():
            # v0.181.335: never the address this admin is signed in from, when nothing else
            # lets it in (the allow-list without the kept address): that locked the admin out.
            # Checked and removed under the write lock (two removals at once cannot both pass)
            with users._wlock:
                ua = _ua(request)                 # the allow-list as it is now
                cur = users.pinned()
                if ua.enabled and addr in cur:
                    rest = [p for p in cur if p != addr]
                    if me and not address_allowed(me, ua, rest) \
                            and address_allowed(me, ua, [addr]):
                        raise UserError(f"{addr} is how you reach the router now and the "
                                        "allow-list does not let you in without it: add your "
                                        "network to the allow-list, or remove it from another "
                                        "address", "own_address", 409)
                return users.unpin(addr)
        from starlette.concurrency import run_in_threadpool
        left = await run_in_threadpool(_remove)
    except UserError as e:
        return _err(e)
    _event(request, "info", f"kept address {b.get('addr')} removed by {actor.get('client_id')}")
    return {"pinned": left}


@router.post("/admin/api/users/sessions/{sid}/end")
async def session_end(request: Request, sid: str):
    try:
        _admin(request)
        n = store(request).end_session(sid)
    except UserError as e:
        return _err(e)
    return {"ended": n}


def _keyless_personas(svc, names: list) -> list:
    """The personas and embedding models a call without a key may use, as the router spells
    them."""
    from .facade.ollama_api import embedding_models
    known = {m.lower(): m for m in embedding_models(svc)}
    known.update({p["virtual_name"].lower(): p["virtual_name"] for p in svc.personas.list()})
    out = []
    for n in names:
        if not isinstance(n, str) or n.strip().lower() not in known:
            raise UserError(f"no persona or embedding model named {str(n)[:60]!r}",
                            "unknown_persona")
        if known[n.strip().lower()] not in out:
            out.append(known[n.strip().lower()])
    return out


SETTINGS = {"enabled": bool, "allow_http_login": bool, "session_hours": (int, float),
            "allowlist_enabled": bool, "allowlist": list, "host_check": bool,
            "host_names": list, "keyless_personas": list, "keyless_media": bool}


@router.post("/admin/api/config/users_auth")
async def save_settings(request: Request):
    """Sign-in and the address allow-list, only the fields given: {enabled?, allowlist?:
    [ranges], session_hours?, host_check?, host_names?, ...} (GET /admin/api/users shows
    them under settings)."""
    from starlette.concurrency import run_in_threadpool

    from .config import UsersAuthConfig
    svc = request.app.state.services
    try:
        actor = _admin(request)
        b = await _body(request)
        extra = sorted(set(b) - set(SETTINGS))
        if extra:
            raise UserError(f"unknown setting(s): {', '.join(extra)}", "unknown_field")
        for k, t in SETTINGS.items():
            if k in b and (not isinstance(b[k], t) or (t is not bool and isinstance(b[k], bool))):
                raise UserError(f"{k} has the wrong type", "bad_type")
        cur = _ua(request)
        new = cur.model_dump()
        new.update(b)
        if "host_names" in b:
            new["host_names"] = clean_host_names(b["host_names"])
        if "keyless_personas" in b:
            new["keyless_personas"] = _keyless_personas(svc, b["keyless_personas"])
        if "allowlist" in b:
            bad = [r for r in b["allowlist"] if not networks([r])]
            if bad:
                raise UserError(f"not an address range: {', '.join(map(str, bad[:3]))}",
                                "bad_range")
            new["allowlist"] = [str(networks([r])[0]) for r in b["allowlist"]]
        try:
            ua = UsersAuthConfig.model_validate(new)
        except Exception as e:                           # noqa: BLE001
            raise UserError(f"invalid settings: {e}", "invalid") from None
        if cur.enabled and not ua.enabled:
            from .usage_stop import the_owner, who_may
            if not the_owner():          # v0.181.403: a key alone would count as the owner then
                who = who_may(svc.config_store.config)
                raise UserError(f"the usage safeguards know the owner by the sign-in: "
                                f"{who['need']}", who["code"], 403)
        if ua.enabled and not cur.enabled:
            users = store(request)
            if not _keyed_admin(actor):
                raise UserError("turning users on needs an admin key (Access → Clients & "
                                "Keys) in this page, so nobody else on the network can",
                                "admin_key_required", 403)
            if not users.admins_with_password():
                raise UserError("make an admin user with a password first (below), then turn "
                                "users on", "no_admin", 409)
            if not _tls_running(request) and not ua.allow_http_login:
                if not proxy_trust.said_https(request):
                    raise UserError("the HTTPS listener is not running: turn it on (Access → "
                                    "Secrets, then restart the router), or allow sign-in over HTTP"
                                    + (", or do this on the page opened over HTTPS through your "
                                       "reverse proxy" if proxy_trust.trusting(request) else ""),
                                    "https_needed", 409)
                # machines sign in with keys, not here: those on plain http go on as before, and
                # those that need https must have an address for it
                n = _machine_count(svc)
                if n and not proxy_trust.public_url(_cfg(request), request.app):
                    raise UserError(f"{n} machine{'s are' if n > 1 else ' is'} set up on this "
                                    "router, and it has no HTTPS address for them: fill in the "
                                    "public address (Access → Secrets → Transport), or turn the "
                                    "HTTPS listener on there and restart the router",
                                    "https_needed", 409)
            agg = _cfg(request).mcp_aggregator
            if agg.enabled and not str(agg.token or "").strip():
                # v0.181.338 (D51): an empty Foundry-MCP token leaves /mcp open to the LAN,
                # every user's network included
                raise UserError("Foundry-MCP (/mcp) has no token, so anyone on the network can "
                                "use its tools: set a token on the Foundry-MCP aggregator card first, "
                                "then turn users on", "mcp_token_needed", 409)
        if ua.host_check and not host_allowed(request.headers.get("host"), ua,
                                              proxy_trust.public_host(_cfg(request), request.app)):
            # never a setting that refuses the page saving it
            raise UserError(f"this page reached the router as {host_only(request.headers.get('host'))!r}, "
                            "which the host name check would refuse: add it to the host names "
                            "first", "host_refused", 409)
        gate = ua.enabled and (not cur.enabled or ua.allowlist != cur.allowlist
                               or ua.allowlist_enabled != cur.allowlist_enabled)
        if gate and proxy_trust.networks(_cfg(request)) \
                and proxy_trust.rewritten_by_server(request.app) \
                and proxy_trust.seen_as(request, _cfg(request))["via"]:
            raise UserError("the trusted proxy is not used until the router restarts, so it cannot "
                            "tell yet which address you come from: restart the router, then do "
                            "this again", "restart_first", 409)
        if gate:
            users = store(request)
            me = known_peer(request)
            if ua.allowlist_enabled and proxy_trust.client_unknown(request):
                raise UserError("the reverse proxy did not say which address you come from "
                                "(X-Forwarded-For), so the allow-list would lock you out: set "
                                "that header on the proxy, or do this on the router's own "
                                "address", "client_unknown", 409)
            if me and networks([me]) and me not in users.pinned() \
                    and len(users.pinned()) >= MAX_PINS:
                raise UserError(f"{MAX_PINS} addresses are kept already: remove one first",
                                "too_many_pins", 409)
    except UserError as e:
        return _err(e)
    if ua.enabled and not cur.enabled:
        store(request).mark_on()     # no session made before this one counts again
    keep = {k: v for k, v in ua.model_dump().items()
            if v != UsersAuthConfig().model_dump().get(k)}

    def mutate(raw):
        if keep:
            raw["users_auth"] = keep
        else:
            raw.pop("users_auth", None)
    await run_in_threadpool(svc.config_store.save, mutate)
    if gate:
        store(request).pin(known_peer(request))          # the admin who saved it stays in
    if cur.enabled and not ua.enabled:
        store(request).end_all()                         # turned off: every session ends
    svc.db.log_event("warning" if ua.enabled != cur.enabled else "info", "users",
                     f"users_auth saved by {actor.get('client_id')}: enabled={ua.enabled}, "
                     f"allow_http_login={ua.allow_http_login}, allowlist_enabled="
                     f"{ua.allowlist_enabled}, host_check={ua.host_check}, without a key: "
                     f"{', '.join(ua.keyless_personas) or 'no persona'}"
                     f"{', media' if ua.keyless_media else ''}")
    return {"settings": await run_in_threadpool(_settings_out, request)}

