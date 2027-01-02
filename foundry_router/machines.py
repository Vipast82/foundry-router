"""Machines and enrollment codes (Access → Machines, docs/INSTALL_SLOTS.md).

The router is the one place a machine is configured. Adding a machine here
  * (a Studio slot) writes `slots.<id>` into the project's settings as a new deployed revision
    (AutomationStore.put_slot), so the coordinator picks it up at its next config pull;
  * mints a one-time ENROLLMENT CODE (`FNDR-XXXX-XXXX-XXXX`, 60 random bits). Only its SHA-256 is
    stored. It works once and expires after `machines.code_minutes`.

The machine's installer (contrib/studio-slot/proxmox/setup-host.sh) trades the code for:
  * its client key, made at that moment (stored hashed; returned once, never shown in the UI);
  * its settings;
  * the router version (the Foundry release to install);
  * the workstation ssh public keys to authorize;
  * the HTTPS listener's fingerprint.
Nobody copies a key by hand.

    POST /v1/foundry/enroll {code, hostname?}      no client key: the code is the credential.
         Refused codes are rate-limited per address and audited; the same transport rule as
         secrets applies (secrets.allow_http).
    /admin/api/machines...                          the web UI.

Revoking a machine disables its client key. A new code re-enrolls it (a fresh key; the old one
stops working).

An installer run again WITHOUT a code repairs or upgrades the machine with the enrolment it has
(no new keys): it reads its settings again with its own key,
    GET /v1/foundry/secrets/enrollment                 a slot (its secrets-scope key)
    GET /v1/foundry/control/workstation-enrollment     a workstation (its coordinator key)
which answer what the enrollment answered, without any key.

Several projects on one workstation: "Add a workstation" with the name of an enrolled
workstation and another project ADDS that project. Its code then extends the workstation's
keys to the new project (the keys stay as they are; the machine keeps working for the first
project); "New code" stays the deliberate re-enrolment that rotates every key.

Windows machines: Add takes "os" ("linux" default | "windows") and "ssh_user"; both are on the
machine row and in its view, and the install commands carry a "windows" PowerShell line.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import client_auth, client_keys, proxy_trust

router = APIRouter()
A = "/admin/api/machines"
SLOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}\Z")
HOST_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"          # no 0/O, 1/I/L
FAIL_WINDOW_S, FAIL_MAX = 600, 10
KINDS = ("slot", "workstation")                         # chat client: a later phase
OSES = ("linux", "windows")
# a workstation's client keys (LINUX_WORKSTATION_PLAN W3): <name>, <name>-kilo, <name>-relay,
# and <name>-opencode for a project whose coding client is OpenCode ([client] kind)
WS_KEYS = (("", ["inference", "orchestration"], ("FOUNDRY_COORDINATOR_KEY",)),
           ("-kilo", ["inference", "media"], ("FOUNDRY_KEY_KILO", "FOUNDRY_KEY")),
           ("-relay", ["operator"], ("FOUNDRY_CLIENT_KEY",)),
           ("-opencode", ["inference", "media"], ("FOUNDRY_KEY_OPENCODE",)))

SCHEMA = """
CREATE TABLE IF NOT EXISTS machines (
    name TEXT PRIMARY KEY, kind TEXT NOT NULL, project TEXT NOT NULL DEFAULT '',
    slot TEXT NOT NULL DEFAULT '', host TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
    created_ts REAL NOT NULL, created_by TEXT NOT NULL DEFAULT '',
    code_hash TEXT, code_expires REAL, code_made_ts REAL,
    enrolled_ts REAL, enrolled_addr TEXT, enrolled_hostname TEXT);
CREATE TABLE IF NOT EXISTS machine_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, machine TEXT NOT NULL DEFAULT '',
    event TEXT NOT NULL, addr TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS workstation_claims (
    project TEXT NOT NULL, client TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
    addr TEXT NOT NULL DEFAULT '', first_ts REAL NOT NULL, last_ts REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (project, client));
CREATE TABLE IF NOT EXISTS workstation_keys (
    name TEXT PRIMARY KEY, public_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
    client TEXT NOT NULL DEFAULT '', addr TEXT NOT NULL DEFAULT '',
    first_ts REAL NOT NULL, last_ts REAL NOT NULL);
"""
# a PUBLIC ssh key line: type, base64 blob, optional comment (never a private key)
PUBKEY_RE = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)|"
                       r"sk-ssh-ed25519@openssh\.com) ([A-Za-z0-9+/=]{40,})( [^\r\n]{0,200})?$")
WS_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")


def check_pubkey(k: str, what: str = "key") -> str:
    k = str(k or "").strip()
    if not PUBKEY_RE.match(k):
        raise MachineError(f"{what}: one PUBLIC ssh key (ssh-ed25519 AAAA… comment); never a "
                           "private key")
    return k


def fingerprint(k: str) -> str:
    """OpenSSH's SHA256 fingerprint of a public key line (SHA256:base64, no padding)."""
    import base64
    try:
        blob = base64.b64decode(k.split()[1])
    except (IndexError, ValueError):
        return ""
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


class MachineError(Exception):
    def __init__(self, message: str, code: str = "invalid", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def new_code() -> str:
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(12))
    return f"FNDR-{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"


def norm_code(code: str) -> str:
    c = re.sub(r"[^A-Za-z0-9]", "", str(code or "")).upper()
    return c[4:] if c.startswith("FNDR") and len(c) == 16 else c


def code_hash(code: str) -> str:
    return hashlib.sha256(("foundry-enroll:" + norm_code(code)).encode()).hexdigest()


def game_repo_name(project: str) -> str:
    """The game mirror's folder name on a slot host (<name>.git): AnimalUprising for that
    project (and for none, as every slot so far), else the project id. The same rule as
    foundry_coordinator/slots.py, setup-host.sh and slot.ps1."""
    p = str(project or "").strip()
    return "AnimalUprising" if p.lower() in ("", "animaluprising") else p


def derived_slot(host: str, settings: dict, project: str = "", os_name: str = "linux") -> dict:
    """A remote slot's push targets and host folder from its host (setup-host.sh's layout). A
    Windows slot (install/slot.ps1) gets only its host: the coordinator derives its scp-style
    URLs (foundry_coordinator/slots.py)."""
    out = dict(settings)
    name = game_repo_name(project)
    if host:
        out.setdefault("host", host)
        if os_name == "windows":
            if name != "AnimalUprising":         # slots.py's Windows default is AU's mirror
                out.setdefault("au_push_url", f"{host}:C:/Foundry/studio-slot/{name}.git")
            return out
        out.setdefault("au_push_url", f"ssh://{host}/srv/studio-slot/{name}.git")
        if name != "AnimalUprising":             # the container's checkout (entrypoint.sh)
            out.setdefault("repo", f"/home/studio/work/{name}")
        out.setdefault("foundry_push_url", f"ssh://{host}/srv/studio-slot/foundry.git")
        out.setdefault("foundry_host_dir", "/srv/studio-slot/foundry")
    return out


class Machines:
    def __init__(self, db, clock=time.time):
        self.db = db
        self.clock = clock
        self._fails: dict[str, list] = {}
        self._lock = threading.Lock()
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                db.execute(stmt)
        try:                       # v0.162.0: a slot's ssh host keys, reported by its host
            db.execute("ALTER TABLE machines ADD COLUMN host_keys TEXT NOT NULL DEFAULT '[]'")
        except Exception:                                        # noqa: BLE001 (already there)
            pass
        try:                       # v0.162.4: what the slot host reports (its GPU)
            db.execute("ALTER TABLE machines ADD COLUMN host_info TEXT NOT NULL DEFAULT '{}'")
        except Exception:                                        # noqa: BLE001 (already there)
            pass
        # the machine's OS and ssh user (Windows slots and workstations), every project of a
        # workstation (several projects on one install), and what its next code does
        # ('add' = extend the keys to the project, '' / 'rotate' = fresh keys)
        for col in ("os TEXT NOT NULL DEFAULT 'linux'", "ssh_user TEXT NOT NULL DEFAULT ''",
                    "projects TEXT NOT NULL DEFAULT '[]'",
                    "enroll_mode TEXT NOT NULL DEFAULT ''",
                    # v0.181.316: the machine's owner (owners.py); empty = its project's
                    "owner TEXT NOT NULL DEFAULT ''",
                    # v0.181.323: the user who made the pending code ('' = an admin), and
                    # when its owner revoked it (0 = not revoked; a new code clears it)
                    "code_owner TEXT NOT NULL DEFAULT ''",
                    "revoked_ts REAL NOT NULL DEFAULT 0",
                    # v0.181.324 (slot_pool.py): a slot's Roblox sign-in: the user whose
                    # account it is (or is to be) signed in to ('' = not recorded yet), the
                    # sign-in it still needs ('' = none) and the last one an admin's
                    # coordinator confirmed (signed out, then the doctor saw the account)
                    "roblox_owner TEXT NOT NULL DEFAULT ''",
                    "signin_id TEXT NOT NULL DEFAULT ''",
                    "signin_ok TEXT NOT NULL DEFAULT ''",
                    # v0.181.351 (C-2): a Windows slot's ssh host keys that differ from the
                    # accepted ones, kept until an admin accepts or discards them (never used)
                    "host_keys_pending TEXT NOT NULL DEFAULT '[]'",
                    "host_keys_pending_ts REAL NOT NULL DEFAULT 0",
                    # v0.181.351 (C-3): who switched the slot off ('' = nobody but Foundry or
                    # the slot itself), set by every deployed settings revision that turns
                    # slots.<slot>.enabled off (note_slot_switches) and cleared when someone
                    # switches it on again or Add re-adds it; a Windows slot's /ready keeps the
                    # slot off while it is set
                    "switched_off_by TEXT NOT NULL DEFAULT ''",
                    "switched_off_ts REAL NOT NULL DEFAULT 0",
                    "switched_off_rev INTEGER NOT NULL DEFAULT 0"):
            try:
                db.execute("ALTER TABLE machines ADD COLUMN " + col)
            except Exception:                                    # noqa: BLE001 (already there)
                pass

    def event(self, machine: str, event: str, addr: str = "", detail: str = "") -> None:
        self.db.execute("INSERT INTO machine_events (ts, machine, event, addr, detail) VALUES "
                        "(?,?,?,?,?)", (self.clock(), machine[:80], event[:40], addr[:80],
                                        detail[:300]))

    def get(self, name: str) -> Optional[dict]:
        return self.db.query_one("SELECT * FROM machines WHERE name=?", (name,))

    def list(self) -> list[dict]:
        return self.db.query("SELECT * FROM machines ORDER BY kind, name")

    def events(self, limit: int = 50) -> list[dict]:
        return self.db.query("SELECT * FROM machine_events ORDER BY id DESC LIMIT ?",
                             (max(1, min(int(limit), 500)),))

    def add(self, name: str, kind: str, project: str, slot: str, host: str, note: str,
            actor: str) -> None:
        self.db.execute("INSERT INTO machines (name, kind, project, slot, host, note, created_ts, "
                        "created_by) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                        "kind=excluded.kind, project=excluded.project, slot=excluded.slot, "
                        "host=excluded.host, note=excluded.note",
                        (name, kind, project, slot, host, note[:200], self.clock(), actor[:80]))

    def set_meta(self, name: str, os_name: Optional[str] = None, ssh_user: Optional[str] = None,
                 projects: Optional[list] = None, enroll_mode: Optional[str] = None) -> None:
        sets, args = [], []
        for col, v in (("os", os_name), ("ssh_user", ssh_user), ("enroll_mode", enroll_mode)):
            if v is not None:
                sets.append(col + "=?")
                args.append(str(v)[:64])
        if projects is not None:
            sets.append("projects=?")
            args.append(json.dumps(sorted({str(p) for p in projects if p})))
        if sets:
            self.db.execute("UPDATE machines SET " + ", ".join(sets) + " WHERE name=?",
                            (*args, name))

    @staticmethod
    def projects_of(m: Optional[dict]) -> list:
        """Every project of a machine row: its `projects` list, else its one project."""
        m = m or {}
        try:
            v = json.loads(m.get("projects") or "[]")
        except ValueError:
            v = []
        out = sorted({str(p) for p in v if isinstance(p, str) and p})
        if m.get("project") and m["project"] not in out:
            out = sorted(out + [m["project"]])
        return out

    def mint(self, name: str, minutes: int, by: str = "") -> tuple[str, float]:
        """A one-time code; `by`: the user who made it on My machines ('' = an admin)."""
        code = new_code()
        exp = self.clock() + max(5, int(minutes)) * 60
        self.db.execute("UPDATE machines SET code_hash=?, code_expires=?, code_made_ts=?, "
                        "code_owner=?, revoked_ts=0 WHERE name=?",
                        (code_hash(code), exp, self.clock(), str(by or "")[:40], name))
        return code, exp

    def fail_check(self, addr: str) -> None:
        from .users import limit_key
        addr, now = limit_key(addr), self.clock()
        with self._lock:
            xs = [t for t in self._fails.get(addr, []) if now - t < FAIL_WINDOW_S]
            self._fails[addr] = xs
            if len(xs) >= FAIL_MAX:
                raise MachineError("too many wrong enrollment codes from this address: wait "
                                   "10 minutes", "rate_limited", 429)

    def failed(self, addr: str) -> None:
        from .users import limit_key
        addr, now = limit_key(addr), self.clock()
        with self._lock:
            self._fails = {a: xs for a, xs in self._fails.items() if xs and now - xs[-1] < FAIL_WINDOW_S}
            self._fails.setdefault(addr, []).append(now)

    def redeem(self, code: str) -> dict:
        """The machine row for a valid, unused, unexpired code; the code is spent at once."""
        h = code_hash(code)
        row = self.db.query_one("SELECT * FROM machines WHERE code_hash=?", (h,))
        if not row:
            raise MachineError("unknown or already used enrollment code", "bad_code", 403)
        if float(row.get("code_expires") or 0) < self.clock():
            self.db.execute("UPDATE machines SET code_hash=NULL WHERE name=?", (row["name"],))
            raise MachineError("this enrollment code expired: make a new one on Access → "
                               "Machines", "expired_code", 403)
        n = self.db.execute_count("UPDATE machines SET code_hash=NULL WHERE name=? AND "
                                  "code_hash=?", (row["name"], h))
        if n != 1:
            raise MachineError("unknown or already used enrollment code", "bad_code", 403)
        return row

    def peek(self, code: str) -> Optional[dict]:
        """The machine a still-valid code belongs to, without spending it."""
        row = self.db.query_one("SELECT * FROM machines WHERE code_hash=?", (code_hash(code),))
        if row and float(row.get("code_expires") or 0) >= self.clock():
            return row
        return None

    def enrolled(self, name: str, addr: str, hostname: str) -> None:
        self.db.execute("UPDATE machines SET enrolled_ts=?, enrolled_addr=?, enrolled_hostname=? "
                        "WHERE name=?", (self.clock(), addr[:80], hostname[:80], name))

    def remove(self, name: str) -> None:
        from . import slot_access
        from . import slot_pool
        self.db.execute("DELETE FROM machines WHERE name=?", (name,))
        slot_access.gone(self.db, name)
        slot_pool.end_moves(self.db, name)

    # -- ssh: slot host keys (reported by the slot host) and workstation keys (v0.162.0)

    def host_keys(self, name: str) -> list:
        row = self.get(name) or {}
        try:
            v = json.loads(row.get("host_keys") or "[]")
        except ValueError:
            v = []
        return [k for k in v if isinstance(k, str)]

    def set_host_keys(self, name: str, keys: list) -> bool:
        """Store a slot's host keys; True when they changed."""
        keys = sorted(set(keys))
        if keys == sorted(self.host_keys(name)):
            return False
        self.db.execute("UPDATE machines SET host_keys=? WHERE name=?", (json.dumps(keys), name))
        return True

    def pending_host_keys(self, name: str) -> list:
        """v0.181.351 (C-2): a Windows slot's reported host keys that wait for an admin."""
        try:
            v = json.loads((self.get(name) or {}).get("host_keys_pending") or "[]")
        except ValueError:
            v = []
        return sorted(k for k in v if isinstance(k, str)) if isinstance(v, list) else []

    def set_pending_host_keys(self, name: str, keys: list) -> bool:
        """Keep `keys` as the slot's pending host keys ([] clears them); True when they
        changed."""
        keys = sorted(set(keys))
        if keys == self.pending_host_keys(name):
            return False
        self.db.execute("UPDATE machines SET host_keys_pending=?, host_keys_pending_ts=? WHERE "
                        "name=?", (json.dumps(keys), self.clock() if keys else 0, name))
        return True

    def switched_off(self, name: str) -> Optional[dict]:
        """v0.181.351 (C-3): {actor, ts, rev} when someone but Foundry or the slot itself
        switched the slot off (note_slot_switches), else None. Raises when it cannot be read
        (a Windows slot's /ready then keeps the slot off)."""
        r = self.db.query_one("SELECT switched_off_by, switched_off_ts, switched_off_rev FROM "
                              "machines WHERE name=?", (name,))
        if r is None or not str(r.get("switched_off_by") or ""):
            return None
        return {"actor": str(r["switched_off_by"])[:80],
                "ts": float(r.get("switched_off_ts") or 0),
                "rev": int(r.get("switched_off_rev") or 0) or None}

    def clear_switched_off(self, name: str) -> None:
        self.db.execute("UPDATE machines SET switched_off_by='', switched_off_ts=0, "
                        "switched_off_rev=0 WHERE name=?", (name,))

    def host_info(self, name: str) -> dict:
        try:
            v = json.loads((self.get(name) or {}).get("host_info") or "{}")
        except ValueError:
            v = {}
        return v if isinstance(v, dict) else {}

    def set_host_info(self, name: str, info: dict) -> None:
        self.db.execute("UPDATE machines SET host_info=? WHERE name=?",
                        (json.dumps(info, sort_keys=True)[:2000], name))

    def workstations(self) -> list[dict]:
        return self.db.query("SELECT * FROM workstation_keys ORDER BY last_ts DESC")

    def register_workstation(self, name: str, key: str, client: str, addr: str) -> str:
        """Add or refresh a workstation's key; returns 'new', 'changed' or 'seen'."""
        now = self.clock()
        from . import slot_access
        slot_access.forget(self.db, key=key)       # an admin's from here on, whoever gave it before
        row = self.db.query_one("SELECT * FROM workstation_keys WHERE name=?", (name,))
        if row and row["public_key"] == key:
            self.db.execute("UPDATE workstation_keys SET last_ts=?, addr=?, client=? WHERE name=?",
                            (now, addr[:80], client[:80], name))
            return "seen"
        self.db.execute("INSERT INTO workstation_keys (name, public_key, fingerprint, client, addr, "
                        "first_ts, last_ts) VALUES (?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                        "public_key=excluded.public_key, fingerprint=excluded.fingerprint, "
                        "client=excluded.client, addr=excluded.addr, first_ts=excluded.first_ts, "
                        "last_ts=excluded.last_ts",
                        (name, key, fingerprint(key), client[:80], addr[:80], now, now))
        return "changed" if row else "new"

    def remove_workstation(self, name: str) -> bool:
        return self.db.execute_count("DELETE FROM workstation_keys WHERE name=?", (name,)) == 1

    # -- one active workstation per project (LINUX_WORKSTATION_PLAN W4)

    def claims(self, project: str = "") -> list[dict]:
        q, a = "SELECT * FROM workstation_claims", ()
        if project:
            q, a = q + " WHERE project=?", (project,)
        return self.db.query(q + " ORDER BY project, active DESC, last_ts DESC", a)

    def active(self, project: str) -> Optional[dict]:
        return self.db.query_one("SELECT * FROM workstation_claims WHERE project=? AND active=1",
                                 (project,))

    def claim(self, project: str, client: str, name: str, addr: str) -> tuple[bool, dict]:
        """A coordinator asking to run `project`: (active?, the holder). The first to ask holds
        it; the others are recorded (Machines lists them) and stay on standby until someone
        presses Make active."""
        now = self.clock()
        with self._lock:
            self.db.execute("INSERT INTO workstation_claims (project, client, name, addr, first_ts, "
                            "last_ts) VALUES (?,?,?,?,?,?) ON CONFLICT(project, client) DO UPDATE "
                            "SET name=excluded.name, addr=excluded.addr, last_ts=excluded.last_ts",
                            (project, client, name[:64], addr[:80], now, now))
            holder = self.active(project)
            if holder is None:
                self.db.execute("UPDATE workstation_claims SET active=1 WHERE project=? AND "
                                "client=?", (project, client))
                holder = self.active(project)
        return holder["client"] == client, holder

    def make_active(self, project: str, client: str) -> bool:
        with self._lock:
            if not self.db.query_one("SELECT 1 FROM workstation_claims WHERE project=? AND "
                                     "client=?", (project, client)):
                return False
            self.db.execute("UPDATE workstation_claims SET active=(client=?) WHERE project=?",
                            (client, project))
        return True

    def release(self, project: str, client: str) -> bool:
        """The holder steps down (Export: the old workstation hands over)."""
        return self.db.execute_count("UPDATE workstation_claims SET active=0 WHERE project=? AND "
                                     "client=? AND active=1", (project, client)) == 1

    def forget_claim(self, project: str, client: str) -> bool:
        return self.db.execute_count("DELETE FROM workstation_claims WHERE project=? AND "
                                     "client=?", (project, client)) == 1


    def drop_access(self, clients, name: str = "") -> int:
        """v0.181.371: every hold of these client keys on projects, and the ssh keys their
        workstation gave (every slot host trusts those), also where the same ssh key stands
        under another name. `name`: the machine's own row goes too. How many ssh keys went."""
        from . import slot_access
        n = slot_access.forget(self.db, sorted(set(clients)))       # a user's (v0.181.375)
        rows = self.db.query("SELECT name, public_key, client FROM workstation_keys")
        gone = {r["public_key"] for r in rows
                if r["client"] in set(clients) or (name and r["name"] == name)}
        for c in sorted(set(clients)):
            self.db.execute("DELETE FROM workstation_claims WHERE client=?", (c,))
        for k in sorted(gone):
            n += self.db.execute_count("DELETE FROM workstation_keys WHERE public_key=?", (k,))
        return n

    def ssh_keys_of(self, clients, name: str = "") -> int:
        """How many ssh keys drop_access would take away now."""
        from . import slot_access
        rows = self.db.query("SELECT name, public_key, client FROM workstation_keys")
        gone = {r["public_key"] for r in rows
                if r["client"] in set(clients) or (name and r["name"] == name)}
        slot_access.ensure(self.db)
        return sum(r["public_key"] in gone for r in rows) + sum(
            r["client"] in set(clients) for r in self.db.query("SELECT client FROM user_ssh_keys"))


# ----------------------------------------------------------------- a key that loses its rights

def _key_value(c: dict) -> str:
    """The stored form of a client's key ("" when it cannot be told)."""
    from .config import _expand_env
    if c.get("key_hash"):
        return str(c["key_hash"])
    try:
        key = str(_expand_env(c.get("key")) or "")
    except Exception:                                            # noqa: BLE001
        return ""
    return client_keys.hash_key(key) if key and "${" not in key else ""


def _key_lost(svc, b: dict, a: Optional[dict]) -> bool:
    """Whether what this key's coordinator holds must end: the key is gone, off, has another
    value or acts for someone else, or may no longer run a coordinator."""
    from .owners import _live, first_admin
    if a is None:
        return True
    if b.get("enabled") is not False and a.get("enabled") is False:
        return True
    was, now = _key_value(b), _key_value(a)
    if was and now and was != now:
        return True
    runs = {"orchestration", "admin"}
    if runs & set(b.get("scopes") or []) and not runs & set(a.get("scopes") or []):
        return True
    old, new = str(b.get("owner") or ""), str(a.get("owner") or "")
    return old != new and ((_live(svc, old) or first_admin(svc))
                           != (_live(svc, new) or first_admin(svc)))


def keys_saved(svc):
    """config_store.on_saved: whichever page, tool, restore or import changed a key, what the key
    may no longer hold ends with it: sessions, holds on projects, the ssh key on the slot hosts
    (v0.181.371: a restored or imported config, a rotated key and a key that lost its scope left
    them). A key that keeps its rights but fewer projects loses its hold on the others."""
    def cb(before: dict, after: dict) -> None:
        from .ui.setup_routes import end_key_access
        now = {str(c.get("name")): c for c in (after or {}).get("clients") or []
               if isinstance(c, dict)}
        for b in (before or {}).get("clients") or []:
            if not isinstance(b, dict) or not b.get("name") or b == now.get(str(b["name"])):
                continue
            name, a = str(b["name"]), now.get(str(b["name"]))
            try:
                if _key_lost(svc, b, a):
                    end_key_access(svc, name)
                elif a.get("projects") and set(b.get("projects") or ["*"]) - set(a["projects"]):
                    keep = [str(p) for p in a["projects"]]
                    svc.db.execute("DELETE FROM workstation_claims WHERE client=? AND project NOT IN "
                                   f"({','.join('?' * len(keep))})", (name, *keep))
            except Exception:                                    # noqa: BLE001 (the next one still ends)
                import logging
                logging.getLogger(__name__).exception("key %s: its access could not be ended", name)
    return cb


# ----------------------------------------------------------------------------- helpers

def _svc(request: Request):
    return request.app.state.services


def _cfg(request: Request):
    return _svc(request).config_store.config


def _err(e) -> JSONResponse:
    return JSONResponse({"error": {"message": str(e), "code": getattr(e, "code", "error")}},
                        status_code=getattr(e, "status", 400),
                        headers={"Cache-Control": "no-store"})


def _guard(fn):
    import functools

    @functools.wraps(fn)
    async def wrap(*a, **k):
        from .automation_store import StoreError
        try:
            return await fn(*a, **k)
        except (MachineError, StoreError) as e:
            return _err(e)
    return wrap


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:                                            # noqa: BLE001
        raise MachineError("the body must be JSON")
    if not isinstance(b, dict):
        raise MachineError("the body must be a JSON object")
    return b


def _actor() -> str:
    return str(client_auth.current().get("client_id") or "anonymous")


def _addr() -> str:
    return str(client_auth.current().get("client_addr") or "")


def _client(cfg, name: str):
    return next((c for c in cfg.clients if c.name == name), None)


# v0.181.351 (D49 hardening, item 2): a Windows slot's LANES KEY. The lanes account (game
# tools, hooks and AI agents run as it) never reads the slot key: the installer, as the admin
# and with the slot key, asks POST /v1/foundry/secrets/lanes-key for a key of its own. It has
# the secrets scope and the slot key's projects, slots and owner, and it only pulls: every
# route but GET /v1/foundry/secrets/bundle refuses it (client_auth, centrally). It follows the
# slot key: the slot key's projects and slots are its own at every pull, and it is revoked with
# the slot key (Revoke, Delete, a new code, an owner change, a changed lanes account).
LANES_KEY_SUFFIX = "-lanes"
LANES_KEY_NOTE = "Windows slot lanes key"
LANES_KEY_ONLY = "a lanes key only pulls"


def lanes_key_name(machine: str) -> str:
    return str(machine) + LANES_KEY_SUFFIX


def is_lanes_key(c) -> bool:
    """A client entry (config object or raw dict) marked as a lanes key."""
    note = c.get("note") if isinstance(c, dict) else getattr(c, "note", "")
    return LANES_KEY_NOTE in str(note or "")


_BOUND_RE = re.compile(r"bound to slot key ([0-9a-f]{12})")


def slot_key_tag(sk) -> str:
    """12 hex characters naming the slot key's CURRENT value (from its stored hash, never the
    key): a lanes key is bound to it, so a rotated slot key revokes the lanes key."""
    h = getattr(sk, "key_hash", None) or (client_keys.hash_key(str(sk.key))
                                          if getattr(sk, "key", None) else "")
    return hashlib.sha256(str(h).encode()).hexdigest()[:12] if h else ""


def lanes_key_bound(c, sk) -> bool:
    """The lanes key was made for the slot key's current value (it was not rotated since)."""
    note = c.get("note") if isinstance(c, dict) else getattr(c, "note", "")
    found = _BOUND_RE.search(str(note or ""))
    tag = slot_key_tag(sk) if sk is not None else ""
    return bool(found and tag) and found.group(1) == tag


def lanes_key_slot_key(svc, client_id: str):
    """For a client that may be a lanes key: (is it one, the slot machine's name, the slot
    key's config entry or None). A lanes key is recognised by its mark only (the note the
    router writes when it makes one), never by its name alone: an ordinary key named
    `<machine>-lanes` is an ordinary key. A marked key whose name names no enrolled slot gets
    no slot key (the caller refuses it). Raises when the machines cannot be read (the caller
    refuses)."""
    cfg = svc.config_store.config
    c = _client(cfg, client_id)
    if c is None or not is_lanes_key(c):
        return False, "", None
    base = client_id[:-len(LANES_KEY_SUFFIX)] if client_id.endswith(LANES_KEY_SUFFIX) else ""
    m = svc.machines.get(base) if base else None
    if not (m and m.get("kind") == "slot"):
        return True, base, None                   # marked, but its slot is gone
    return True, m["name"], _client(cfg, m["name"])


def _drop_lanes_key(raw: dict, machine: str) -> None:
    """In a config mutate: remove the machine's lanes key (a key of that name not marked as a
    lanes key is left alone)."""
    n = lanes_key_name(machine)
    raw["clients"] = [c for c in raw.get("clients") or []
                      if not (c.get("name") == n and is_lanes_key(c))]


def _disable_lanes_key(raw: dict, machine: str) -> None:
    n = lanes_key_name(machine)
    for c in raw.get("clients") or []:
        if c.get("name") == n and is_lanes_key(c):
            c["enabled"] = False


def _lanes_key_state(cfg, machine: str) -> str:
    c = _client(cfg, lanes_key_name(machine))
    if c is None or not is_lanes_key(c):
        return "none"
    # a slot key rotated since it was made: revoked (disabled at its next use)
    return "enabled" if c.enabled and lanes_key_bound(c, _client(cfg, machine)) else "disabled"


def _tls(request: Request) -> dict:
    cfg = _cfg(request)
    tls = getattr(request.app.state, "tls", None) or {}
    fp = tls.get("fingerprint")
    if not fp and cfg.secrets.https_enabled:
        from .config import data_dir
        from .tls import fingerprint, paths
        fp = fingerprint(paths(data_dir())[0])
    return {"enabled": bool(cfg.secrets.https_enabled), "port": cfg.secrets.https_port,
            "fingerprint": fp or "", "allow_http": bool(cfg.secrets.allow_http)}


def _specs(svc) -> dict:
    """The recommended-specs thresholds the installers check against (machine_specs.py)."""
    try:
        from .machine_specs import thresholds
        return thresholds(svc.config_store.config)
    except Exception:                                            # noqa: BLE001
        return {}


def _asset_pipeline(svc, project: str) -> bool:
    """[roblox] asset_pipeline (AU's [animaluprising] read as the same key; default on), for the
    spec check's VRAM note (Blender)."""
    try:
        doc = (svc.automation.deployed(project) or {}).get("doc") or {}
    except Exception:                                            # noqa: BLE001
        doc = {}
    st = doc.get("settings") or {}
    for table in ("roblox", "animaluprising"):
        v = (st.get(table) or {}).get("asset_pipeline") if isinstance(st.get(table), dict) else None
        if isinstance(v, bool):
            return v
    return True


def _studio_sync(svc, project: str) -> str:
    """[roblox] studio_sync (AU's [animaluprising] read as the same key) for a Roblox project,
    "" for one with neither table: the components the installer ticks (v0.181.314)."""
    try:
        doc = (svc.automation.deployed(project) or {}).get("doc") or {}
    except Exception:                                            # noqa: BLE001
        doc = {}
    st = doc.get("settings") or {}
    from foundry_automation.studio_sync import LEGACY_TABLE, TABLE, mode_of
    if not any(isinstance(st.get(t), dict) for t in (TABLE, LEGACY_TABLE)):
        return ""
    return mode_of(st)                 # as the project's coordinator reads it


def _install_commands(request: Request, m: dict, code: str) -> dict:
    """What to run where (shown with the code)."""
    from . import __version__
    host = proxy_trust.machine_host(request, _cfg(request),
                                    (request.headers.get("host") or "").split(":")[0])
    url = f"http://{host}:{_cfg(request).server.port}" if host else ""
    # v0.181.357 (R1): every URL a machine is told to run comes from the release source (Fleet →
    # Setup → Releases); with the default config the same bytes as before (no trailing slash)
    from . import release_source
    from .releases import tls_running
    # v0.181.363 (R5b): the first script always from GitHub (the LAN copy needs a sign-in, and no
    # account goes into a command); what it downloads after the enrolment follows the setting
    cfg = _cfg(request)
    asks = host == proxy_trust.OWN_ADDRESS      # the page came through the reverse proxy
    src = release_source.github_source(cfg)
    raw = src.raw_url(__version__, "contrib/studio-slot/proxmox")
    inst = src.raw_url(__version__, "install")
    ws = m.get("kind") == "workstation"
    script = "workstation.ps1" if ws else "slot.ps1"
    windows = _windows_command(request, inst, script, url)
    args = f" --router {url}" if url else ""
    tls = _tls(request)
    fp = ""
    if url and (asks or release_source.mode(cfg) != "github") and tls_running(request):
        # the LAN copy counts only in an answer read over https with this certificate pinned
        url, fp = f"https://{host}:{tls['port']}", tls["fingerprint"]
        args = f" --router {url} --fingerprint {fp}"
    more = {"router_fingerprint": fp} if fp else {}
    if asks:
        more["router_note"] = proxy_trust.OWN_NOTE

    def commands(args: str, windows: str) -> dict:
        if ws:
            return {
                "proxmox_host": f"curl -fsSLO {inst}/create-workstation-lxc.sh && "
                                "bash create-workstation-lxc.sh",
                "inside_lxc": (f"apt-get update -qq && apt-get install -y -qq curl && "
                               f"curl -fsSLO {inst}/workstation.sh && bash workstation.sh" + args),
                "windows": windows}
        return {
            "proxmox_host": f"curl -fsSLO {raw}/create-slot-lxc.sh && bash create-slot-lxc.sh"
                            + _slot_spec_args(request),
            "inside_lxc": (f"apt-get update -qq && apt-get install -y -qq curl && "
                           f"curl -fsSLO {raw}/setup-host.sh && bash setup-host.sh" + args),
            "windows": windows}
    return {"router_url": url, **more, **commands(args, windows), "code": code,
            **proxy_trust.machine_public(request, cfg, lambda at: commands(
                f" --router {at}", _windows_run(inst, script, at)))}


SLOT_SPEC_ARGS = (("slot", "min_cores", "--min-cores", 6), ("slot", "min_ram_gb", "--min-ram-gb", 16),
                  ("slot", "min_disk_gb", "--min-disk-gb", 160),
                  ("slot", "rec_ram_gb", "--rec-ram-gb", 20),
                  ("slot_host_extra", "min_cores", "--host-cores", 2),
                  ("slot_host_extra", "min_ram_gb", "--host-ram-gb", 4))


def _slot_spec_args(request: Request) -> str:
    """v0.181.337 (gap audit): create-slot-lxc.sh's size check with the router's recommended
    specs (Fleet → Setup): only the values that differ from the script's own defaults, so the
    command is unchanged until someone changes them."""
    try:
        from .machine_specs import thresholds
        t = thresholds(_cfg(request))
    except Exception:                                            # noqa: BLE001
        return ""
    out = ""
    for row, key, flag, default in SLOT_SPEC_ARGS:
        v = (t.get(row) or {}).get(key)
        if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 100000 and v != default:
            out += f" {flag} {v}"
    return out


def _windows_command(request: Request, inst: str, script: str, url: str) -> str:
    """The PowerShell line for a Windows machine (an administrator's PowerShell): download the
    release's install/<script> and run it against this router. An https-only router gets its
    https address and certificate fingerprint (-Fingerprint), as the Linux installers do; so
    does any router with its https listener on while the release source is not GitHub only (R5b).
    v0.181.357 (R1): `inst` is the release source's install folder (_install_commands); this
    line names no other URL."""
    tls = _tls(request)
    router, fp = url, ""
    from . import release_source
    from .releases import tls_running
    pin = tls_running(request) and (release_source.mode(_cfg(request)) != "github"
                                    or proxy_trust.OWN_ADDRESS in url)
    if tls["enabled"] and (pin or not tls["allow_http"]) and url:
        host = url.split("://", 1)[-1].rsplit(":", 1)[0]
        router, fp = f"https://{host}:{tls['port']}", tls["fingerprint"]
    return _windows_run(inst, script, router, fp)


def _windows_run(inst: str, script: str, router: str, fp: str = "") -> str:
    run = f"powershell -ExecutionPolicy Bypass -File {script}"
    run += f" -Router {router}" if router else ""
    run += f" -Fingerprint {fp}" if fp else ""
    return f"irm {inst}/{script} -OutFile {script}; {run}"


def _view(svc, m: dict, act_seen: dict) -> dict:
    cfg = svc.config_store.config
    c = _client(cfg, m["name"])
    from . import slot_access
    from .secrets_api import slot_settings
    pulls = []
    try:
        pulls = svc.secret_store.pulls(1, client=m["name"])
    except Exception:                                            # noqa: BLE001
        pass
    seen = act_seen.get(m["name"]) or {}
    settings = slot_settings(svc, m["project"], m["slot"]) if m["kind"] == "slot" else {}
    extra = {}
    if m["kind"] == "workstation":
        keys = {n: _client(cfg, n) for n in ws_key_names(m["name"])}
        extra = {"keys": {n: ("none" if k is None else "enabled" if k.enabled else "disabled")
                          for n, k in keys.items()},
                 "studio_slot": m.get("slot") or ""}
    return {**extra, **{k: m.get(k) for k in ("name", "kind", "project", "slot", "host", "note",
                                     "created_ts", "created_by", "enrolled_ts", "enrolled_addr",
                                     "enrolled_hostname")},
            "os": m.get("os") or "linux", "ssh_user": m.get("ssh_user") or "",
            "projects": Machines.projects_of(m),
            "code_adds_project": m.get("enroll_mode") == "add",
            "code_pending": bool(m.get("code_hash")) and float(m.get("code_expires") or 0) > time.time(),
            "code_expires": m.get("code_expires") if m.get("code_hash") else None,
            "key": ("none" if c is None else "enabled" if c.enabled else "disabled"),
            "last_seen": seen.get("last_ts"), "last_addr": seen.get("addr"),
            "last_pull": pulls[0] if pulls else None,
            "settings": settings,
            "vnc": _vnc_view(svc, m, settings) if m["kind"] == "slot" else None,
            "host_settings": _host_view(settings, svc.machines.host_info(m["name"]))
            if m["kind"] == "slot" else None,
            "host_keys": [{"type": k.split()[0], "fingerprint": fingerprint(k)}
                          for k in svc.machines.host_keys(m["name"])],
            # v0.181.351 (C-2): a Windows slot's changed host keys, waiting for an admin
            # (fingerprints only); the coordinator keeps the accepted ones above
            "host_keys_pending": [{"type": k.split()[0], "fingerprint": fingerprint(k)}
                                  for k in svc.machines.pending_host_keys(m["name"])],
            "host_keys_pending_ts": float(m.get("host_keys_pending_ts") or 0) or None,
            # v0.181.351: a Windows slot's lanes key (none | enabled | disabled)
            "lanes_key": _lanes_key_state(cfg, m["name"]) if m["kind"] == "slot" else None,
            "lanes": _lanes_view(svc, m) if m["kind"] == "slot" else None,
            "user_keys": slot_access.view(svc, m) if m["kind"] == "slot" else None}


def _lanes_view(svc, m: dict) -> Optional[dict]:
    try:
        from . import lane_keys
        return lane_keys.state(svc, m)
    except Exception:                                            # noqa: BLE001
        return None


VNC_SECRET = "SLOT_VNC_PASSWORD"          # entrypoint.sh reads its default file name
VNC_FILE = "slot_vnc_password.txt"


def _vnc_view(svc, m: dict, settings: dict) -> dict:
    """The slot's noVNC: on the LAN or not, its port and URL, and whether a VNC password is set
    for it (the SLOT_VNC_PASSWORD secret, readable by this slot's key, default file name)."""
    from .secrets_api import _keys_view, readers
    ip = (m.get("host") or "").split("@")[-1]
    if (m.get("os") or settings.get("os") or "linux") == "windows":
        # v0.181.343 (D49 W1): a Windows slot has no noVNC; its desktop is reached with Remote
        # Desktop as the slot's Windows account
        return {"lan": True, "port": 3389, "password": False, "required": False, "url": "",
                "windows": True, "rdp": ip,
                # v0.181.345 (D49 W2): its installer ran with -StudioUser (Studio gates run)
                "studio_gate": settings.get("studio_gate") is True,
                # v0.181.347 (D60): the non-admin account its lanes and gate pipeline run as
                "lanes_user": str(settings.get("lanes_user") or "")}
    lan = settings.get("vnc_lan", True) is not False
    port = int(settings.get("vnc_port") or 6080)
    password = False
    try:
        keys = _keys_view(svc.config_store.config)
        for s in svc.secret_store.list():
            if (s["name"] == VNC_SECRET and s.get("set") and s.get("file") == VNC_FILE
                    and m["name"] in readers(keys, s["group"], s["name"])):
                password = True
    except Exception:                                            # noqa: BLE001
        pass
    required = settings.get("vnc_password") is True        # v0.181.325 (D30): optional
    return {"lan": lan, "port": port, "password": password, "required": required,
            "url": f"http://{ip}:{port}/" if lan and ip else ""}


# ----------------------------------------------------------------------------- admin API

@router.get(A)
@_guard
async def list_machines(request: Request):
    svc = _svc(request)
    act = client_keys.activity.snapshot()["seen"]
    from .secrets_api import _projects
    return JSONResponse({
        "machines": [_view(svc, m, act) for m in svc.machines.list()],
        "workstations": [{k: w[k] for k in ("name", "fingerprint", "client", "addr", "first_ts",
                                            "last_ts")} for w in svc.machines.workstations()],
        "settings": svc.config_store.config.machines.model_dump(),
        "projects": _projects(svc), "kinds": list(KINDS), "tls": _tls(request),
        "events": svc.machines.events(30), "blender_pool": blender_pool(svc),
        "workstation_claims": svc.machines.claims()},
        headers={"Cache-Control": "no-store"})


def blender_pool(svc, now: Optional[float] = None) -> list:
    """BLENDER_POOL_PLAN P4: per project, each Blender pool worker (deployed `blender.pool`)
    with its jobs and the last 24 h of runs from the build replay (cc_build_runs; only runs the
    journal recorded). Workers that ran Blender but are not in the pool are listed too."""
    now = now or time.time()
    out = []
    for p in _project_ids(svc):
        try:
            dep = svc.automation.deployed(p) or {}
        except Exception:                                            # noqa: BLE001
            dep = {}
        bl = (((dep.get("doc") or {}).get("settings") or {}).get("blender") or {})
        workers = {}
        for item in bl.get("pool") or []:
            wid, _, jobs = str(item).partition(":")
            wid = "local" if wid.strip().lower() in ("local", "this-pc", "this pc", "pc")                 else wid.strip()
            if wid:
                try:
                    n = max(1, min(8, int(jobs or 1)))
                except ValueError:
                    n = 1
                workers.setdefault(wid, {"id": wid, "jobs": n, "runs_24h": 0, "blender_s": 0.0,
                                         "last_ts": None, "last_exit": None})
        try:
            rows = svc.control.db.query("SELECT ts, data FROM cc_build_runs WHERE project_id=? "
                                        "AND ts > ? ORDER BY ts", (p, now - 86400))
        except Exception:                                            # noqa: BLE001
            rows = []
        for r in rows:
            try:
                e = json.loads(r["data"] or "{}")
            except ValueError:
                continue
            w = e.get("where") or {}
            wid = w.get("slot") or ("local" if w.get("machine") == "this PC" else "")
            if not wid:
                continue
            x = workers.setdefault(wid, {"id": wid, "jobs": None, "runs_24h": 0,
                                         "blender_s": 0.0, "last_ts": None, "last_exit": None})
            x["runs_24h"] += 1
            x["blender_s"] += float((e.get("timings") or {}).get("blender") or 0)
            x["last_ts"], x["last_exit"] = r["ts"], e.get("exit")
        if workers or bl.get("pool"):
            out.append({"project": p, "pool": bool(bl.get("pool")),
                        "workers": [{**w, "blender_s": round(w["blender_s"])}
                                    for w in workers.values()]})
    return out


def _project_ids(svc) -> list:
    try:
        return [str(x.get("project") or x.get("id") or "") for x in svc.automation.projects()
                if x.get("project") or x.get("id")]
    except Exception:                                                # noqa: BLE001
        return []


def _slot_settings_from(b: dict, gate: bool = False) -> dict:
    """The slot settings a body names. studio_gate (v0.181.345) and lanes_user (v0.181.347)
    only where `gate` (the slot's Settings dialog, which checks the OS and the coordinators):
    never from the add routes."""
    out = {}
    for k in ("container", "place_id", "universe_id", "rojo_never_place_ids", "enabled",
              "checkout_timeout_s", "vnc_lan", "vnc_port", "vnc_password", "cpu_limit",
              "desktop_size", "gpu", "studio_gate", "lanes_user"):
        if k in ("studio_gate", "lanes_user") and not gate:
            continue
        if k in b and b[k] is not None and (b[k] != "" or k in ("desktop_size", "lanes_user")):
            out[k] = b[k]
    if "lanes_user" in out:
        out["lanes_user"] = str(out["lanes_user"]).strip()
        if out["lanes_user"] and not LANES_USER_RE.fullmatch(out["lanes_user"]):
            raise MachineError("lanes_user: a local Windows account name (letters, digits, "
                               "_ . -; at most 20)")
    if "desktop_size" in out:
        out["desktop_size"] = str(out["desktop_size"]).strip().lower().replace(" ", "")
        if out["desktop_size"] and not re.fullmatch(r"\d{3,4}x\d{3,4}", out["desktop_size"]):
            raise MachineError("desktop_size: WIDTHxHEIGHT, e.g. 1920x1080 (empty = 2560x1440)")
    for k in ("place_id", "universe_id", "checkout_timeout_s", "vnc_port", "cpu_limit"):
        if k in out:
            try:
                out[k] = int(out[k])
            except (TypeError, ValueError):
                raise MachineError(f"{k}: a whole number")
    if "vnc_port" in out and not 1 <= out["vnc_port"] <= 65535:
        raise MachineError("vnc_port: a port number (1-65535)")
    if "cpu_limit" in out and not 0 <= out["cpu_limit"] <= 256:
        raise MachineError("cpu_limit: 0 (a third of the host's cores) or a number of cores")
    for k in ("vnc_lan", "vnc_password", "gpu", "studio_gate"):
        if k in out:
            out[k] = out[k] is True or str(out[k]).lower() in ("1", "true", "on")
    if "rojo_never_place_ids" in out:
        v = out["rojo_never_place_ids"]
        v = re.split(r"[\s,]+", v) if isinstance(v, str) else v
        try:
            out["rojo_never_place_ids"] = [int(x) for x in v if str(x).strip()]
        except (TypeError, ValueError):
            raise MachineError("rojo_never_place_ids: whole numbers")
    link = str(b.get("place_link") or "")
    if link:                                 # a roblox-studio: link or a games URL: take the ids
        p = re.search(r"placeId[:=](\d+)", link) or re.search(r"/games/(\d+)", link)
        u = re.search(r"universeId[:=](\d+)", link)
        if p:
            out["place_id"] = int(p.group(1))
        if u:
            out["universe_id"] = int(u.group(1))
    return out


SLOT_HOST_ROOT = "/srv/studio-slot"


def _host_share(svc, project: str, slot: str, ip: str, host: str) -> dict:
    """Several slots on one Linux host: a NEW slot on a host that already has one gets its own
    folder (/srv/studio-slot/<slot>, setup-host.sh reads it from foundry_host_dir), container,
    noVNC and lane ports and lane folder. The host's first slot, and a slot already in the
    settings, keep the single-slot layout (nothing changes for them)."""
    from .secrets_api import slot_settings
    if slot_settings(svc, project, slot):
        return {}
    others = [x for x in svc.machines.list() if x["kind"] == "slot" and x["name"] != slot
              and (x.get("host") or "").split("@")[-1] == ip
              and (x.get("os") or "linux") == "linux"]
    if not others:
        return {}
    n = len(others)
    root = f"{SLOT_HOST_ROOT}/{slot}"
    return {"container": f"studio-{slot}", "vnc_port": 6080 + n, "agent_port": 47811 + n,
            "kilo_port": 4096 + 2 * n, "opencode_port": 4097 + 2 * n,
            "lanes_root": f"/srv/foundry-lanes/{slot}",
            "au_push_url": f"ssh://{host}{root}/{game_repo_name(project)}.git",
            "foundry_push_url": f"ssh://{host}{root}/foundry.git",
            "foundry_host_dir": f"{root}/foundry"}


def _os_and_user(b: dict) -> tuple[str, str]:
    """("linux" | "windows", the ssh user or "") from an Add body: os defaults to linux;
    ssh_user (the older name `user` too) is the account the coordinator logs in as."""
    os_name = str(b.get("os") or "linux").strip().lower()
    if os_name not in OSES:
        raise MachineError("os: linux or windows")
    user = str(b.get("ssh_user") or b.get("user") or "").strip()
    if user and not HOST_RE.match(user):
        raise MachineError("ssh_user: an account name (letters, digits, . _ -)")
    return os_name, user


@router.post(A)
@_guard
async def add_machine(request: Request):
    """{kind: slot, project, slot, ip, os?: linux|windows, ssh_user? (or user), place_link? |
    place_id, universe_id, container?, note?} -> the machine, its settings and a one-time code
    (shown once). os = windows: the slot's settings get os = windows and studio = native (no
    container; install/slot.ps1) and ssh_user is the Windows account slot.ps1 runs as."""
    svc = _svc(request)
    cfg = svc.config_store.config
    b = await _body(request)
    kind = str(b.get("kind") or "slot")
    if kind not in KINDS:
        raise MachineError(f"kind: one of {', '.join(KINDS)}")
    os_name, ssh_user = _os_and_user(b)
    if kind == "workstation":
        return _add_workstation(request, svc, cfg, b, os_name, ssh_user)
    return add_slot(request, svc, cfg, b, os_name, ssh_user)


def add_slot(request: Request, svc, cfg, b: dict, os_name: str, ssh_user: str, by: str = "") -> JSONResponse:
    """A slot's machine, settings and one-time code. `by`: a user adds a host of their own."""
    project = str(b.get("project") or "").strip()
    slot = str(b.get("slot") or "").strip()
    ip = str(b.get("ip") or "").strip()
    if os_name == "windows" and not ssh_user:
        raise MachineError("ssh_user: the Windows account install/slot.ps1 runs as (an "
                           "administrator; the coordinator logs in as it over ssh)")
    user = ssh_user or "studio"
    if not project:
        raise MachineError("project: which game this slot works for")
    if not SLOT_RE.match(slot):
        raise MachineError("slot: an id like slot-2 (letters, digits, _ and -)")
    if not HOST_RE.match(ip) or not HOST_RE.match(user):
        raise MachineError("ip: the slot host's address (e.g. 192.168.0.52)")
    name = slot
    other = _client(cfg, name)
    known = svc.machines.get(name)
    base = name[:-len(LANES_KEY_SUFFIX)] if name.endswith(LANES_KEY_SUFFIX) else ""
    bm = svc.machines.get(base) if base and known is None else None
    if bm is not None and bm.get("kind") == "slot":
        # v0.181.351: a slot's key named <slot>-lanes would take that slot's lanes key name
        raise MachineError(f"{name!r} is the name of slot {base}'s lanes key: give this slot "
                           "another name", "name_taken", 409)
    if other is not None and known is None:
        raise MachineError(f"a client key named {name!r} already exists (not a machine): "
                           "rename or delete it on Clients & Keys first", "name_taken", 409)
    lk = _client(cfg, lanes_key_name(name))
    if lk is not None and (known is None or not is_lanes_key(lk)):
        # v0.181.351: <slot>-lanes is the name of a slot's lanes key, which only pulls (a new
        # slot has none yet: any key of that name is not its lanes key)
        raise MachineError(f"a client key named {lanes_key_name(name)!r} already exists: a "
                           "slot's lanes key takes that name; rename or delete it on Clients & "
                           "Keys first", "name_taken", 409)
    # v0.181.343 (D49 W1): a Windows machine holds one slot (Studio runs natively, one desktop):
    # no second slot on its address, and no Windows slot on an address that holds slots. Nothing
    # awaits between this check and the add below, so two adds cannot both pass it.
    twin = [x for x in svc.machines.list() if x.get("kind") == "slot" and x["name"] != name
            and (x.get("host") or "").split("@")[-1] == ip
            and (os_name == "windows" or (x.get("os") or "linux") == "windows")]
    if twin:
        t_os = "Windows slot" if (twin[0].get("os") or "linux") == "windows" else "slot"
        raise MachineError(f"{ip} already holds {t_os} {twin[0]['name']}: a Windows machine "
                           "holds one slot (its one desktop and Studio)", "one_per_host", 409)
    if known is not None and str(known.get("project") or "") != project:
        # v0.181.324: another project goes through Assign to (it releases the slot, and signs
        # it out when it changes users); adding it again here would skip both
        raise MachineError(f"{name} already works for {known.get('project') or 'no project'}: "
                           "use Assign to on Access → Machines to move it", "use_assign", 409)
    # off until its installer reports the container ready (POST /v1/foundry/secrets/ready), so
    # no gate is sent to a slot that is still being built
    base = ({"os": "windows", "studio": "native"} if os_name == "windows"
            else {"container": "studio-slot"})
    if os_name == "linux":
        base.update(_host_share(svc, project, slot, ip, f"{user}@{ip}"))
    settings = derived_slot(f"{user}@{ip}", {**base, **_slot_settings_from(b), "enabled": False},
                            project, os_name)
    if os_name == "windows":                 # no container (and none left from a Linux slot)
        settings.update(os="windows", studio="native", container="")
    elif svc.machines.get(name) and (svc.machines.get(name).get("os") or "linux") == "windows":
        settings.update(os="linux", studio="container")      # a Windows slot added again as Linux
    rev = svc.automation.put_slot(project, slot, settings, _actor(),
                                  note=f"Access → Machines: slot {slot} on {ip}"
                                       + (" (Windows)" if os_name == "windows" else ""))
    svc.machines.add(name, "slot", project, slot, f"{user}@{ip}", str(b.get("note") or ""),
                     _actor())
    svc.machines.set_meta(name, os_name=os_name, ssh_user=ssh_user, projects=[project])
    # v0.181.351 (C-3): switched off above until its installer reports ready, so not an
    # admin's switch-off that /ready keeps (an earlier one is cleared: Add re-adds the slot)
    svc.machines.clear_switched_off(name)
    code, exp = svc.machines.mint(name, cfg.machines.code_minutes, **({"by": by} if by else {}))
    svc.machines.event(name, "added", _addr(), f"{project}/{slot} on {ip}, settings rev "
                                               f"{rev.get('rev')}")
    m = svc.machines.get(name)
    return JSONResponse({"machine": _view(svc, m, {}), "code": code, "code_expires": exp,
                         "install": _install_commands(request, m, code),
                         "settings_rev": rev.get("rev")},
                        headers={"Cache-Control": "no-store"})


def revoke_access(svc, name: str, clients) -> None:
    """v0.181.371: the one place that ends what a machine can still do besides its keys, for
    Revoke and Delete here and on My account: its pending code, an enrolment that is under way
    (revoked_ts), the control-center sessions its keys opened, its holds on projects, and its
    ssh key on the slot hosts. A workstation's Studio slot loses its waiting code too (the
    workstation's enrolment handed it out); a slot that is enrolled keeps its own key. The
    caller switches the keys off or deletes them."""
    from .ui.setup_routes import end_key_sessions
    svc.db.execute("UPDATE machines SET code_hash=NULL, revoked_ts=? WHERE name=?",
                   (svc.machines.clock(), name))
    m = svc.machines.get(name) or {}
    if m.get("kind") == "workstation" and m.get("slot"):
        if svc.db.execute_count("UPDATE machines SET code_hash=NULL WHERE name=? AND code_hash "
                                "IS NOT NULL", (m["slot"],)):
            svc.machines.event(m["slot"], "code_cancelled", _addr(), f"{name} was revoked or removed")
    for c in clients:
        end_key_sessions(svc, c)
    svc.machines.drop_access(clients, name)


def _not_revoked(svc, name: str) -> None:
    """A revoke or a delete that ran after the code was redeemed wins (v0.181.323; v0.181.371:
    for every machine, not only a user's)."""
    m = svc.machines.get(name)
    if not m or float(m.get("revoked_ts") or 0) > 0:
        raise MachineError("this machine was revoked or removed meanwhile: no keys were made",
                           "revoked", 409)


def ws_key_names(name: str) -> list[str]:
    return [name + suffix for suffix, _, _ in WS_KEYS]


def _add_workstation(request: Request, svc, cfg, b: dict, os_name: str = "linux",
                     ssh_user: str = "") -> JSONResponse:
    """{kind: workstation, name, project, ip?, os?, ssh_user?, note?, studio?: bool, place_id? |
    place_link?, universe_id?} -> the machine and its one-time code. With `studio`, a Studio
    slot `<name>-studio` on the same IP is added too (off until its own installer reports
    ready); the workstation's enrollment hands its code to install/workstation.sh.

    The name of an ENROLLED workstation with another project adds that project: the code then
    extends its keys to it instead of rotating them (the first project keeps working)."""
    name = str(b.get("name") or "").strip()
    project = str(b.get("project") or "").strip()
    ip = str(b.get("ip") or "").strip()
    studio = b.get("studio") is True or str(b.get("studio")).lower() in ("1", "true", "on")
    if not SLOT_RE.match(name) or len(name) > 32:
        raise MachineError("name: a short name like ws-linux (letters, digits, _ and -)")
    if not project:
        raise MachineError("project: which game this workstation runs")
    if ip and not HOST_RE.match(ip):
        raise MachineError("ip: the workstation's address (e.g. 192.168.0.120)")
    if studio and not ip:
        raise MachineError("ip: needed for a Studio on this workstation (its slot is reached "
                           "over ssh like any slot)")
    if studio and os_name == "windows":
        raise MachineError("studio: a Windows workstation uses its own Roblox Studio (the Studio "
                           "slot beside a workstation is the Linux slot image)")
    known = svc.machines.get(name)
    if known and known["kind"] != "workstation":
        raise MachineError(f"{name!r} is already a {known['kind']} on Machines", "name_taken", 409)
    # another project for an enrolled workstation: add it (keys extended at enrolment)
    adding = bool(known and known.get("enrolled_ts") and project
                  not in Machines.projects_of(known))
    for n in ws_key_names(name):
        if _client(cfg, n) is not None and known is None:
            raise MachineError(f"a client key named {n!r} already exists (not a machine): "
                               "rename or delete it on Clients & Keys first", "name_taken", 409)
    slot = ""
    if studio:
        slot = f"{name}-studio"
        other = svc.machines.get(slot)
        if other and other["kind"] != "slot":
            raise MachineError(f"{slot!r} is already a {other['kind']}", "name_taken", 409)
        if other and str(other.get("project") or "") != project:
            # v0.181.324: another project goes through Assign to (release, sign-out)
            raise MachineError(f"{slot} already works for {other.get('project') or 'no project'}:"
                               " use Assign to on Access → Machines to move it", "use_assign",
                               409)
        if _client(cfg, slot) is not None and other is None:
            raise MachineError(f"a client key named {slot!r} already exists (not a machine)",
                               "name_taken", 409)
        settings = derived_slot(f"studio@{ip}", {"container": "studio-slot",
                                                 **_slot_settings_from(b), "enabled": False},
                                project)
        svc.automation.put_slot(project, slot, settings, _actor(),
                                note=f"Access → Machines: the main Studio of workstation {name}")
        svc.machines.add(slot, "slot", project, slot, f"studio@{ip}",
                         f"main Studio of workstation {name}", _actor())
        svc.machines.set_meta(slot, os_name="linux", ssh_user="studio", projects=[project])
        svc.machines.event(slot, "added", _addr(), f"{project}/{slot} on {ip} (workstation {name})")
    elif adding and known.get("slot"):
        slot = known["slot"]                 # the Studio added with the first project stays
    svc.machines.add(name, "workstation", project, slot, ip or (known or {}).get("host") or "",
                     str(b.get("note") or (known or {}).get("note") or ""), _actor())
    svc.machines.set_meta(name, os_name=os_name, ssh_user=ssh_user,
                          projects=sorted(set(Machines.projects_of(known)) | {project}),
                          enroll_mode="add" if adding else "rotate")
    code, exp = svc.machines.mint(name, cfg.machines.code_minutes)
    svc.machines.event(name, "project_added" if adding else "added", _addr(),
                       f"workstation for {project}" + (f" on {ip}" if ip else "")
                       + (f", Studio slot {slot}" if slot else "")
                       + (" (its code adds the project; the keys stay)" if adding else ""))
    m = svc.machines.get(name)
    return JSONResponse({"machine": _view(svc, m, {}), "code": code, "code_expires": exp,
                         "install": _install_commands(request, m, code)},
                        headers={"Cache-Control": "no-store"})


def _ws_settings(svc, project: str) -> dict:
    try:
        doc = (svc.automation.deployed(project) or {}).get("doc") or {}
    except Exception:                                            # noqa: BLE001
        doc = {}
    return (doc.get("settings") or {}).get("workspace") or {}


def _ws_repo_key(svc, project: str, addr: str, who: str) -> tuple[Optional[str], str]:
    """(the game's repo key or None, why not) from workspace.repo_key_secret."""
    name = str(_ws_settings(svc, project).get("repo_key_secret") or "")
    if not name:
        return None, ""
    from .git_servers import ROUTER_GROUP
    if project == ROUTER_GROUP:                  # v0.181.332: the router's own secrets
        return None, f"{project} is the router's own secret group"
    try:
        got = svc.secret_store.bundle([project], [name])
    except Exception as e:                                       # noqa: BLE001
        return None, f"the secret store could not give {project}/{name}: {e}"
    try:
        svc.secret_store.record_pull(who, addr, "workstation-installer", "enroll", project, "",
                                     got, "ok" if got else "missing")
    except Exception:                                            # noqa: BLE001
        pass
    if not got:
        return None, f"no value set for {project}/{name} on Access → Secrets"
    return got[0]["value"], ""


def _ws_game(svc, project: str) -> dict:
    ws = _ws_settings(svc, project)
    out = {"id": project, "clone_url": str(ws.get("clone_url") or ""),
           "branch": str(ws.get("branch") or "main"), "remote": str(ws.get("remote") or "origin")}
    # v0.181.305: the Git hosting card (a public host key and URL, never a secret), only when
    # set, so a project without them gets the answer it always got
    pin = ws.get("ssh_host_key")
    pin = "\n".join(str(x) for x in pin) if isinstance(pin, list) else str(pin or "")
    if str(ws.get("push_url") or "").strip():
        out["push_url"] = str(ws["push_url"]).strip()
    if pin.strip():
        out["ssh_host_key"] = pin
    return out


def _coding_clients(svc, project: str) -> tuple[str, list]:
    """(the project's [client] kind, every coding client its settings name) from the deployed
    settings: kilo unless [client] kind or a [clients.*] server says opencode."""
    try:
        st = ((svc.automation.deployed(project) or {}).get("doc") or {}).get("settings") or {}
    except Exception:                                            # noqa: BLE001
        st = {}
    kind = str((st.get("client") or {}).get("kind") or "kilo")
    kinds = {kind}
    for t in (st.get("clients") or {}).values() if isinstance(st.get("clients"), dict) else []:
        if isinstance(t, dict) and t.get("kind") in ("kilo", "opencode"):
            kinds.add(t["kind"])
    return kind, sorted(kinds & {"kilo", "opencode"}) or ["kilo"]


def _ws_answer(request: Request, svc, m: dict, project: str, keys: dict, addr: str,
               studio: Optional[dict], repo: bool = True, hostname: str = "") -> dict:
    """What a workstation's installer gets (the enrollment answer, and the repair answer
    without keys): its project's game, the router's Kilo block, the coding client."""
    name = m["name"]
    repo_key, repo_why = _ws_repo_key(svc, project, addr, name) if repo else (None, "")
    from . import __version__
    host = (request.headers.get("host") or "").split(":")[0]
    # enrolled through the trusted proxy after all: the address it came in on, which answers it
    router_http = proxy_trust.own_origin(request) \
        or (f"http://{host}:{svc.config_store.config.server.port}" if host else "")
    try:
        from .ui.routes import kilo_block
        kilo, _ = kilo_block(svc, router_http or "http://FOUNDRY_HOST:11435")
    except Exception:                                            # noqa: BLE001
        kilo = {}
    try:
        roles = ((svc.automation.deployed(project) or {}).get("doc") or {}) \
            .get("settings", {}).get("roles") or {}
    except Exception:                                            # noqa: BLE001
        roles = {}
    kind, kinds = _coding_clients(svc, project)
    from .fleet import full_copy_elsewhere           # v0.181.379
    recent = {"recent_only": True} if full_copy_elsewhere(
        svc, project, ws_key_names(name), hostname or str(m.get("enrolled_hostname") or "")) else {}
    return {"machine": name, "kind": "workstation", "project": project, "keys": keys,
            "projects": Machines.projects_of(m), "os": m.get("os") or "linux",
            "router_version": __version__, "router_http": router_http,
            "kilo_provider": kilo, "implementer": str(roles.get("implementer") or ""),
            "client_kind": kind, "coding_clients": kinds,
            "game": {**_ws_game(svc, project), **recent, "repo_key": repo_key,
                     "repo_key_problem": repo_why},
            "studio": studio, "ssh_authorized_keys": authorized_keys(svc),
            "tls": _tls(request), "specs": _specs(svc),
            "asset_pipeline": _asset_pipeline(svc, project),
            "studio_sync": _studio_sync(svc, project),
            "owner": _machine_user(svc, m)[0], "owner_admin": _machine_user(svc, m)[1],
            "release_sources": _release_sources(svc, request)}


def _release_sources(svc, request: Request) -> dict:
    """v0.181.357 (R1): the release source list (GET /v1/foundry/release-source's answer) in the
    enrollment and repair answers: the installers read it (v0.181.363, R5b). The read-only account's token is in it over the router's own TLS: the
    code or the machine's own key let the caller in (v0.181.362, R5a)."""
    from .releases import effective
    # the open route's answer (with the SPKI pin once in use)
    return effective(svc, request, known=True)


def _key_owner_for(svc, m: dict) -> str:
    """The user a workstation's keys belong to (v0.181.323): the machine's OWN owner (set on
    My machines, or by an admin on Access → Users → Owners) when that is a user who is not an
    admin; else "" (no owner: an admin's workstation, keys as before). A workstation that only
    follows a user's project stays the admin's. An owner read that fails refuses: keys with
    no owner would act as an admin's."""
    try:
        from .owners import _user_row, live_owner, nonadmin_user
        own = live_owner(svc, str(m.get("owner") or ""))
        if not (own and nonadmin_user(svc, own)):
            return ""
        row = _user_row(svc, own)
    except Exception:                                            # noqa: BLE001
        raise MachineError("the machine's owner could not be read: make a new code in a "
                           "moment", "unavailable", 503) from None
    if not row or not row["enabled"]:
        raise MachineError(f"{own}'s user is turned off: this code makes no keys",
                           "forbidden", 403)
    return own


def _machine_user(svc, m: dict) -> tuple:
    """(the machine's owner as the installer records it, is it an admin's) for D28 (one user
    per machine); ("", True) while there are no users or on a failed read."""
    try:
        from .owners import first_admin
        own = _key_owner_for(svc, m)
        return (own, False) if own else (first_admin(svc) or "", True)
    except Exception:                                            # noqa: BLE001
        return "", True


def _slot_key_owner(svc, m: dict) -> str:
    """v0.181.324: whom a slot's key belongs to (slot_pool.key_owner_for): its project's owner
    when that is a user who is not an admin, so the key never reads the shared secret group."""
    from . import slot_pool as SP
    try:
        return SP.key_owner_for(svc, m)
    except SP.SlotPoolError as e:
        raise MachineError(str(e), e.code, e.status)
    except Exception as e:                                       # noqa: BLE001
        raise MachineError(f"the slot's project owner could not be read ({e}): try again in a "
                           "moment", "unavailable", 503)


def _d28_refusal(svc, m: dict, b: dict) -> None:
    """D28, before the code is spent: a user's workstation code is refused on a PC whose
    installer says it already runs a client for someone else (its machine-owner file), or a
    client set up before owners were recorded (an admin's). An admin's code is never refused
    here: an admin may take a PC over."""
    own = _key_owner_for(svc, m)
    if not own:
        return
    had = str(b.get("machine_owner") or "").strip()[:40]
    if had and had != own:
        raise MachineError(f"this PC already runs a Foundry client for {had}: one user per PC. "
                           f"Install on another PC, or remove {had}'s client from this one first",
                           "other_user", 409)
    if not had and b.get("has_client") is True:
        raise MachineError("this PC already runs a Foundry client set up by an admin: one user "
                           "per PC. Install on another PC, or ask an admin to remove that "
                           "client first", "other_user", 409)


def _enroll_workstation(request: Request, svc, m: dict, addr: str, hostname: str) -> JSONResponse:
    """Fresh keys for every project of the workstation, or (a code made by adding a project to
    an enrolled workstation) its enabled keys extended to that project: those stay as they are
    and are not in the answer (`keys_kept`), the missing ones are made."""
    name = m["name"]
    # v0.181.323: a user's own workstation makes keys that belong to that user, so they keep
    # to the user's projects, and only for projects still theirs; an admin's workstation makes
    # keys with no owner, as before. All read before any write.
    own = _key_owner_for(svc, m)
    by = str(m.get("code_owner") or "")
    if by and by != own:
        # a user's code, and the machine has since gone to someone else (or to an admin)
        raise MachineError("this machine's owner changed after the code was made: this code "
                           "makes no keys", "forbidden", 403)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    projects = Machines.projects_of(m)
    have = {c.name: c for c in svc.config_store.config.clients}
    if own:
        try:
            from .owners import projects_of
            theirs = set(projects_of(svc, own))
        except Exception:                                        # noqa: BLE001
            raise MachineError("the owner's projects could not be read: make a new code in a "
                               "moment", "unavailable", 503) from None
        if m["project"] not in theirs:
            raise MachineError(f"{m['project']} is no longer {own}'s project: this code makes "
                               "no keys", "forbidden", 403)
        projects = [p for p in projects if p in theirs]
        for suffix, _s, _e in WS_KEYS:
            c = have.get(name + suffix)
            if c is not None and str(getattr(c, "owner", "") or "") != own:
                raise MachineError(f"a key named {name + suffix!r} belongs to someone else: "
                                   "this code makes no keys", "name_taken", 409)
    adding = m.get("enroll_mode") == "add"
    made, keys, kept = [], {}, []
    for suffix, scopes, envs in WS_KEYS:
        c = have.get(name + suffix)
        if adding and c is not None and c.enabled:
            kept.append(name + suffix)
            continue
        key = client_keys.generate_key()
        made.append({"name": name + suffix, "key_hash": client_keys.hash_key(key),
                     "key_hint": client_keys.hint(key), "scopes": list(scopes),
                     "projects": list(projects), "slots": [],
                     "secret_names": [], "enabled": True,
                     "note": f"workstation {name} ({hostname or addr}, enrolled {now[:10]})",
                     "created": now})
        for e in envs:
            keys[e] = key
    names = {x["name"] for x in made}
    if own:
        for x in made:
            x["owner"] = own

    def mutate(raw):
        _not_revoked(svc, name)
        raw.setdefault("clients", [])
        if raw["clients"] is None:
            raw["clients"] = []
        for c in raw["clients"]:
            if c.get("name") in kept:
                c["projects"] = sorted(set(c.get("projects") or []) | set(projects))
        raw["clients"] = [c for c in raw["clients"] if c.get("name") not in names] + made
    svc.config_store.save(mutate)
    svc.machines.enrolled(name, addr, hostname)
    svc.machines.set_meta(name, enroll_mode="")
    svc.machines.event(name, "project_added" if adding else "enrolled", addr,
                       f"{hostname} ({m['project']}; keys kept: {len(kept)}, made: {len(made)})"
                       if adding else hostname)
    studio = None
    # a code that adds a project leaves the Studio slot's own enrolment alone; a user's own
    # workstation never hands out a slot's code (slots are an admin's, v0.181.323)
    if m.get("slot") and svc.machines.get(m["slot"]) and not adding and not own:
        code, exp = svc.machines.mint(m["slot"], svc.config_store.config.machines.code_minutes)
        svc.machines.event(m["slot"], "code_made", addr, f"by workstation {name}'s enrollment")
        studio = {"slot": m["slot"], "code": code, "code_expires": exp}
    try:
        svc.control.raise_alert(
            f"machine_enrolled:{name}:{int(time.time())}", "machine_enrolled", "info",
            f"Workstation {name} " + ("added a project" if adding else "enrolled"),
            f"Workstation {name} ({m['project']}) enrolled from {hostname or '?'} at {addr or '?'} "
            + (f"and its keys now cover {', '.join(projects)}. " if adding else
               "and got its keys. ")
            + "If you didn't run its installer, revoke it on Access -> Machines.",
            {"project_id": m["project"]})
    except Exception:                                            # noqa: BLE001
        pass
    body = _ws_answer(request, svc, m, m["project"], keys, addr, studio, hostname=hostname)
    body["keys_kept"] = kept
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@router.post(A + "/{name}/code")
@_guard
async def new_machine_code(request: Request, name: str):
    """A fresh one-time code (reinstall / re-enroll). Enrolling with it replaces the key (every
    key of a workstation). A workstation whose added project was not enrolled yet keeps that:
    its new code still only adds the project; {"rotate": true} makes it a re-enrolment."""
    svc = _svc(request)
    m = svc.machines.get(name)
    if not m:
        raise MachineError(f"no machine {name!r}", "not_found", 404)
    try:
        b = await request.json()
    except Exception:                                            # noqa: BLE001 (no body)
        b = {}
    rotate = isinstance(b, dict) and (b.get("rotate") is True
                                      or str(b.get("rotate")).lower() in ("1", "true", "on"))
    if m["kind"] == "workstation" and (rotate or m.get("enroll_mode") != "add"):
        svc.machines.set_meta(name, enroll_mode="rotate")
    code, exp = svc.machines.mint(name, svc.config_store.config.machines.code_minutes)
    svc.machines.event(name, "code_made", _addr())
    return JSONResponse({"code": code, "code_expires": exp,
                         "install": _install_commands(request, m, code)},
                        headers={"Cache-Control": "no-store"})


HOST_KEYS = ("vnc_lan", "vnc_port", "vnc_password", "cpu_limit", "desktop_size", "gpu",
             "place_id", "universe_id", "studio_gate", "lanes_user")
# v0.181.345 (D49 W2): coordinators older than this refuse a slot with studio_gate (strict keys)
STUDIO_GATE_SINCE = (0, 181, 345)
# v0.181.347 (D60): and older than this one, a slot with lanes_user
LANES_USER_SINCE = (0, 181, 347)
LANES_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}\Z")


def _ssh_user(m: dict) -> str:
    """The account the coordinator logs in to the machine as (for a Windows slot: its upkeep
    admin, the account install/slot.ps1 must run as), "" when none is known."""
    return str(m.get("ssh_user") or "").strip() or (
        str(m.get("host") or "").split("@")[0] if "@" in str(m.get("host") or "") else "")


def _is_admin_account(m: dict, lu: str) -> bool:
    """v0.181.347 (D60): `lu` names the account the coordinator logs in to the slot as (its
    upkeep admin), which is never its lanes account."""
    admin = _ssh_user(m)
    return bool(lu) and bool(admin) and admin.lower() == lu.lower()


@router.post(A + "/{name}/vnc")
@router.post(A + "/{name}/host")
@_guard
async def machine_host_settings(request: Request, name: str):
    """{vnc_lan?, vnc_port?, cpu_limit?, desktop_size?, gpu?, place_id? | place_link?,
    universe_id?}: the slot's settings (a new deployed settings revision). cpu_limit reaches the
    slot within 5 minutes (its key-refresh timer, docker update); the place and universe at its
    next secrets pull (Studio reopen or container start) and the coordinator's next config pull;
    the others when its installer runs again (New code)."""
    svc = _svc(request)
    m = svc.machines.get(name)
    if not m or m["kind"] != "slot":
        raise MachineError(f"no slot {name!r}", "not_found", 404)
    b = await _body(request)
    s = {k: v for k, v in _slot_settings_from(b, gate=True).items() if k in HOST_KEYS}
    for k in ("place_id", "universe_id"):
        if k in s and s[k] < 0:
            raise MachineError(f"{k}: a Roblox id (0 = none)")
    drop: tuple = ()
    if "studio_gate" in s:
        # v0.181.345: a Windows slot's own switch; stored only while on, and only for
        # coordinators that know it (as vnc_password)
        if (m.get("os") or "linux") != "windows":
            raise MachineError("studio_gate: only a Windows slot has it (a Linux slot always "
                               "runs Studio gates)")
        if s["studio_gate"]:
            old = _old_for_vnc(svc, m["project"], STUDIO_GATE_SINCE)
            if old:
                raise MachineError(f"{m['project']}'s coordinator ({', '.join(old)}) is older than "
                                   "v0.181.345 and would refuse the slot's settings: upgrade it "
                                   "first", "old_coordinator", 409)
        else:
            s.pop("studio_gate")
            drop = ("studio_gate",)
    if "lanes_user" in s:
        # v0.181.347 (D60): a Windows slot's non-admin lanes account; stored only while set,
        # and only for coordinators that know it
        if (m.get("os") or "linux") != "windows":
            raise MachineError("lanes_user: only a Windows slot has it (a Linux slot's lanes "
                               "run in its container)")
        if s["lanes_user"] and _is_admin_account(m, s["lanes_user"]):
            raise MachineError("lanes_user: the lanes account must not be the administrator "
                               "account the coordinator logs in as (D60)")
        if s["lanes_user"]:
            old = _old_for_vnc(svc, m["project"], LANES_USER_SINCE)
            if old:
                raise MachineError(f"{m['project']}'s coordinator ({', '.join(old)}) is older than "
                                   "v0.181.347 and would refuse the slot's settings: upgrade it "
                                   "first", "old_coordinator", 409)
        else:
            s.pop("lanes_user")
            drop = drop + ("lanes_user",)
    if "vnc_password" in s:
        # v0.181.325: stored only while on (a coordinator older than this release refuses a
        # slot with a key it does not know), and only for coordinators that know it
        if s["vnc_password"]:
            old = _old_for_vnc(svc, m["project"])
            if old:
                raise MachineError(f"{m['project']}'s coordinator ({', '.join(old)}) is older than "
                                   "v0.181.325 and would refuse the slot's settings: upgrade it "
                                   "first", "old_coordinator", 409)
        else:
            s.pop("vnc_password")
            drop = drop + ("vnc_password",)
    if not s and not drop:
        raise MachineError("one of " + ", ".join(HOST_KEYS))
    from .secrets_api import slot_settings
    was_lu = str(slot_settings(svc, m["project"], m["slot"]).get("lanes_user") or "")
    rev = svc.automation.put_slot(m["project"], m["slot"], s, _actor(),
                                  note=f"Access → Machines: {name} host settings", remove=drop)
    svc.machines.event(name, "vnc_changed" if set(s) <= {"vnc_lan", "vnc_port", "vnc_password"}
                       else "place_changed" if set(s) <= {"place_id", "universe_id"}
                       else "host_settings", _addr(),
                       ", ".join(f"{k}={v}" for k, v in s.items()))
    cur = slot_settings(svc, m["project"], m["slot"])
    now_lu = str(cur.get("lanes_user") or "")
    if was_lu.lower() != now_lu.lower() and _lanes_key_state(svc.config_store.config,
                                                             name) != "none":
        # v0.181.351: the old lanes account may hold the lanes key: it goes (the installer, run
        # again with the new account, asks for a new one)
        svc.config_store.save(lambda raw: _drop_lanes_key(raw, name))
        svc.machines.event(name, "lanes_key_revoked", _addr(),
                           f"the lanes account changed ({was_lu or '-'} -> {now_lu or '-'})")
    return {"ok": True, "settings_rev": rev.get("rev"), "vnc": _vnc_view(svc, m, cur),
            "host": _host_view(cur, svc.machines.host_info(name))}


def _old_for_vnc(svc, project: str, since: tuple = (0, 181, 325)) -> list:
    """Fresh coordinators of the project older than `since` (v0.181.325: they refuse
    vnc_password; v0.181.345: studio_gate; v0.181.347: lanes_user)."""
    out = []
    for x in svc.control.sources([project]):
        if x.get("kind") != "coordinator" or not x.get("fresh"):
            continue
        v = str((x.get("detail") or {}).get("coordinator_version") or x.get("version") or "")
        try:
            parts = tuple(int(n) for n in v.split(".")[:3])
        except ValueError:
            parts = ()
        if parts < since:
            out.append(str(x.get("source_id") or "?"))
    return out


def _host_view(settings: dict, reported: Optional[dict] = None) -> dict:
    """The slot host's resources: cpu_limit 0 = auto (a third of its cores, at least 4); gpu =
    the setting, gpu_state = what the slot host last reported (its timer)."""
    return {"cpu_limit": int(settings.get("cpu_limit") or 0),
            "desktop_size": str(settings.get("desktop_size") or "") or "2560x1440",
            "gpu": settings.get("gpu", True) is not False,
            "gpu_state": (reported or {}).get("gpu") or {}}


@router.post(A + "/{name}/revoke")
@_guard
async def revoke_machine(request: Request, name: str):
    """Disable the machine's keys and end everything else it can still do (revoke_access)."""
    svc = _svc(request)
    if not svc.machines.get(name):
        raise MachineError(f"no machine {name!r}", "not_found", 404)
    m = svc.machines.get(name)
    names = set(ws_key_names(name)) if m["kind"] == "workstation" else {name}
    # first, so an enrolment under way makes no key after the ones below are off
    svc.db.execute("UPDATE machines SET code_hash=NULL, revoked_ts=? WHERE name=?",
                   (svc.machines.clock(), name))

    def mutate(raw):
        for c in raw.get("clients") or []:
            if c.get("name") in names:
                c["enabled"] = False
        if m["kind"] == "slot":                  # Distributed Foundry: its lane keys too
            from . import lane_keys
            lane_keys.disable(raw, m["slot"] or name)
            _disable_lanes_key(raw, name)        # v0.181.351: and its lanes key
    n = svc.machines.ssh_keys_of(names, name)    # the save ends the keys' access itself
    svc.config_store.save(mutate)
    revoke_access(svc, name, names)
    svc.machines.event(name, "revoked", _addr(), f"ssh keys taken off the slot hosts: {n}" if n
                       else "")
    return {"ok": True, "ssh_keys_removed": n}


@router.post(A + "/{name}/lanes")
@_guard
async def machine_lanes(request: Request, name: str):
    """{on: true|false, rotate?: true}: a slot's own model keys for its Kilo / OpenCode
    (Distributed Foundry phase b, lane_keys.py). On needs the secret store unlocked."""
    svc = _svc(request)
    m = svc.machines.get(name)
    if not m:
        raise MachineError(f"no machine {name!r}", "not_found", 404)
    b = await _body(request)
    from . import lane_keys
    try:
        if b.get("on") is True or str(b.get("on")).lower() in ("1", "true", "on"):
            out = lane_keys.turn_on(svc, m, _actor(), rotate=bool(b.get("rotate")))
        else:
            out = lane_keys.turn_off(svc, m, _actor())
    except lane_keys.LaneKeyError as e:
        raise MachineError(str(e), e.code, e.status) from None
    return out


@router.delete(A + "/{name}")
@_guard
async def delete_machine(request: Request, name: str, remove_slot: bool = True):
    """Forget the machine, delete its key and (default) remove its slot from the settings."""
    svc = _svc(request)
    m = svc.machines.get(name)
    if not m:
        raise MachineError(f"no machine {name!r}", "not_found", 404)
    return delete(svc, m, remove_slot)


def delete(svc, m: dict, remove_slot: bool = True) -> dict:
    name = m["name"]
    if m["kind"] == "slot" and remove_slot:
        svc.automation.put_slot(m["project"], m["slot"], None, _actor(),
                                note=f"Access → Machines: slot {m['slot']} removed")

    names = set(ws_key_names(name)) if m["kind"] == "workstation" else {name}
    if m["kind"] == "slot":                      # Distributed Foundry: its lane keys too
        from . import lane_keys
        lane_keys.turn_off(svc, m, _actor())

    def mutate(raw):
        raw["clients"] = [c for c in raw.get("clients") or [] if c.get("name") not in names]
        if m["kind"] == "slot":                  # v0.181.351: its lanes key goes with it
            _drop_lanes_key(raw, name)
    n = svc.machines.ssh_keys_of(names, name)    # the save ends the keys' access itself
    svc.config_store.save(mutate)
    revoke_access(svc, name, names)
    svc.machines.remove(name)
    try:                                         # v0.181.348 (D61): its Studio password goes
        svc.secret_store.drop_studio_password(name)
    except Exception:                                            # noqa: BLE001
        svc.machines.event(name, "studio_password_kept", _addr(), "could not be dropped")
    try:                                         # v0.181.354 (D62): and a slot key held for it
        svc.secret_store.drop_slot_key(name)
    except Exception:                                            # noqa: BLE001
        svc.machines.event(name, "slot_key_kept", _addr(), "could not be dropped")
    svc.machines.event(name, "deleted", _addr(), f"ssh keys taken off the slot hosts: {n}" if n
                       else "")
    return {"ok": True, "ssh_keys_removed": n}


@router.post(A + "/settings")
@_guard
async def machine_settings(request: Request):
    """{slot_ssh_keys?: [public keys], code_minutes?, user_slot_keys?: bool}"""
    svc = _svc(request)
    b = await _body(request)
    upd = {}
    if "slot_ssh_keys" in b:
        keys = b["slot_ssh_keys"]
        keys = keys.splitlines() if isinstance(keys, str) else list(keys or [])
        keys = [str(k).strip() for k in keys if str(k).strip()]
        for k in keys:
            if not re.match(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp\d+|sk-ssh-ed25519@openssh\.com)"
                            r" [A-Za-z0-9+/=]{40,}( [^\n]{0,200})?$", k):
                raise MachineError("slot_ssh_keys: one PUBLIC key per line (ssh-ed25519 AAAA… "
                                   "comment); never a private key")
        upd["slot_ssh_keys"] = keys
    if "code_minutes" in b:
        try:
            upd["code_minutes"] = max(5, min(1440, int(b["code_minutes"])))
        except (TypeError, ValueError):
            raise MachineError("code_minutes: a whole number")
    if "user_slot_keys" in b:
        if not isinstance(b["user_slot_keys"], bool):
            raise MachineError("user_slot_keys: true or false")
        upd["user_slot_keys"] = b["user_slot_keys"]

    def mutate(raw):
        raw.setdefault("machines", {})
        if raw["machines"] is None:
            raw["machines"] = {}
        raw["machines"].update(upd)
    svc.config_store.save(mutate)
    return {"ok": True}


# ----------------------------------------------------------------------------- enroll

@router.post("/v1/foundry/enroll")
async def enroll(request: Request):
    svc = _svc(request)
    cfg = svc.config_store.config
    addr = str(getattr(request.client, "host", "") or "")   # never a header the caller wrote
    # (a trusted proxy's report of it: proxy_trust.py)
    try:
        svc.machines.fail_check(addr)
        if not proxy_trust.is_https(request) and not cfg.secrets.allow_http:
            raise MachineError("this router hands out keys only over HTTPS: use "
                               f"{proxy_trust.machine_where(cfg, request.app)}", "https_only", 403)
        b = await _body(request)
        seen = svc.machines.peek(str(b.get("code") or ""))
        if seen and seen.get("kind") == "workstation":
            _d28_refusal(svc, seen, b)       # v0.181.323: before the code is spent
        if seen and seen.get("kind") == "slot":
            _slot_key_owner(svc, seen)       # v0.181.324: before the code is spent
        try:
            m = svc.machines.redeem(str(b.get("code") or ""))
        except MachineError:
            svc.machines.failed(addr)
            svc.machines.event("", "enroll_refused", addr, "bad or expired code")
            raise
    except MachineError as e:
        return _err(e)
    name = m["name"]
    hostname = re.sub(r"[^A-Za-z0-9_.-]", "", str(b.get("hostname") or ""))[:64]
    if m["kind"] == "workstation":
        try:
            return _enroll_workstation(request, svc, m, addr, hostname)
        except MachineError as e:
            return _err(e)
    try:
        key_owner = _slot_key_owner(svc, m)
    except MachineError as e:
        return _err(e)
    key = client_keys.generate_key()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entry = {"name": name, "key_hash": client_keys.hash_key(key),
             **({"owner": key_owner} if key_owner else {}),
             "key_hint": client_keys.hint(key), "scopes": ["secrets"],
             "projects": [m["project"]] if m["project"] else [],
             "slots": [m["slot"]] if m["slot"] else [], "secret_names": [], "enabled": True,
             "note": f"Studio slot {m['slot']} ({hostname or addr}, enrolled {now[:10]})",
             "created": now}

    def mutate(raw):
        _not_revoked(svc, name)
        raw.setdefault("clients", [])
        if raw["clients"] is None:
            raw["clients"] = []
        raw["clients"] = [c for c in raw["clients"] if c.get("name") != name] + [entry]
        # v0.181.351: a new slot key revokes the old lanes key (the installer asks for a new
        # one after its ready)
        _drop_lanes_key(raw, name)
    try:
        svc.config_store.save(mutate)
    except MachineError as e:
        return _err(e)
    svc.machines.enrolled(name, addr, hostname)
    svc.machines.event(name, "enrolled", addr, hostname)
    try:
        svc.control.raise_alert(
            f"machine_enrolled:{name}:{int(time.time())}", "machine_enrolled", "info",
            f"{name} enrolled", f"Machine {name} ({m['project']}/{m['slot']}) enrolled from "
            f"{hostname or '?'} at {addr or '?'} and got its key. If you didn't run its "
            "installer, revoke it on Access → Machines.", {"project_id": m["project"]})
    except Exception:                                            # noqa: BLE001
        pass
    from . import __version__
    from .secrets_api import slot_settings
    body = {"machine": name, "kind": m["kind"], "project": m["project"], "slot": m["slot"],
            "key": key, "router_version": __version__, "os": m.get("os") or "linux",
            # v0.181.351: the account the coordinator logs in as (a Windows slot's installer
            # stops when it runs as another: its sshd AllowUsers would lock the coordinator out)
            "ssh_user": _ssh_user(m),
            "settings": slot_settings(svc, m["project"], m["slot"]),
            "vnc": _vnc_view(svc, m, slot_settings(svc, m["project"], m["slot"])),
            "ssh_authorized_keys": authorized_keys(svc, m),
            "tls": _tls(request), "specs": _specs(svc),
            "release_sources": _release_sources(svc, request)}               # v0.181.357 (R1)
    if (m.get("os") or "linux") != "windows":        # v0.181.375: the host's own, root's on it
        from . import slot_access
        body["host_key"] = slot_access.new_host_key(svc, name)
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@router.post("/v1/foundry/secrets/ready")
async def machine_ready(request: Request):
    """A slot's installer, once its container runs and pulled its secrets: switch the slot on
    (secrets-scope key; only the caller's own slot). v0.181.345 (D49 W2): a Windows slot's
    installer also sends {"studio_gate": true|false} (it ran with -StudioUser or not); stored
    only while true, and only for coordinators that know it (else left off, said in "note").
    v0.181.347 (D60): and {"lanes_user": "<account>" | ""} (-LanesUser): stored while set, for
    coordinators of this release or newer (else removed, said in "note"); absent = unchanged.
    v0.181.351 (C-1, C-3): a Windows slot's lanes account is stored only while none is: another
    one (or "") is refused (409; an admin changes it on Access -> Machines), and the slot is
    switched on unless someone but Foundry or the slot switched it off (the machine's marker,
    note_slot_switches; kept, named in "note"). A Windows ready that changes nothing writes
    no settings revision ("unchanged"). A Linux slot's ready is unchanged."""
    svc = _svc(request)
    try:
        b = await request.json()
    except Exception:                                            # noqa: BLE001
        b = {}                       # older installers send no body
    b = b if isinstance(b, dict) else {}
    c = client_auth.current()
    name = str(c.get("client_id") or "")
    m = svc.machines.get(name)
    if not m or m["kind"] != "slot" or m["slot"] not in (c.get("slots") or []):
        return _err(MachineError("this key is not an enrolled slot", "forbidden", 403))
    win = (m.get("os") or "linux") == "windows"
    cur: dict = {}
    if win:
        # v0.181.351 (code review): the lanes account's lock needs the stored settings; when
        # they cannot be read, nothing is stored (never read as "no lanes account yet"). One
        # read: slot_settings() would answer {} for a second read that fails
        try:
            dep = svc.automation.deployed(m["project"])
        except Exception:                                        # noqa: BLE001
            return _err(MachineError(f"{m['project']}'s settings cannot be read now: run the "
                                     "installer again in a minute", "unavailable", 503))
        slots = (((dep or {}).get("doc") or {}).get("settings") or {}).get("slots") or {}
        got = slots.get(m["slot"]) if isinstance(slots, dict) else None
        cur = dict(got) if isinstance(got, dict) else {}
    put, drop, note = ({} if win else {"enabled": True}), (), ""
    if win and "studio_gate" in b:
        if b.get("studio_gate") is True:
            old = _old_for_vnc(svc, m["project"], STUDIO_GATE_SINCE)
            if old:
                note = (f"Studio gates stay off: {m['project']}'s coordinator ({', '.join(old)}) "
                        "is older than v0.181.345; upgrade it and run the installer again")
            else:
                put["studio_gate"] = True
        if "studio_gate" not in put:
            drop = ("studio_gate",)
    stored_lu = str(cur.get("lanes_user") or "").strip()
    if win and "lanes_user" in b:
        lu = str(b.get("lanes_user") or "").strip()
        if lu and not LANES_USER_RE.fullmatch(lu):
            return _err(MachineError("lanes_user: a local Windows account name"))
        if _is_admin_account(m, lu):
            return _err(MachineError("lanes_user: the lanes account must not be the "
                                     "administrator account the coordinator logs in as (D60)"))
        if stored_lu:
            # v0.181.351 (C-1, C-3): the slot key (which code on the slot may hold) never
            # changes or removes the lanes account once one is stored: an admin does, on
            # Access -> Machines (POST /host)
            if lu.lower() != stored_lu.lower():
                svc.machines.event(name, "ready_refused", _addr(),
                                   f"lanes account {lu or '(none)'} sent, {stored_lu} stored")
                return _err(MachineError(
                    "the lanes account is changed on Access → Machines by an admin (this "
                    f"slot's is {stored_lu}; run the installer with -LanesUser {stored_lu}, or "
                    "ask an admin to change it there first)", "lanes_user_locked", 409))
        elif lu:
            old = _old_for_vnc(svc, m["project"], LANES_USER_SINCE)
            if old:
                note = ((note + "; ") if note else "") + (
                    f"the lanes account is not set: {m['project']}'s coordinator "
                    f"({', '.join(old)}) is older than v0.181.347; upgrade it and run the "
                    "installer again")
            else:
                put["lanes_user"] = lu
    kept_off = None
    if win:
        # v0.181.351 (C-3): a Windows slot is switched on unless someone but Foundry or the
        # slot itself switched it off (the marker note_slot_switches keeps); a read of the
        # marker that fails keeps it off too; either is named in the note
        kept_off = _switched_off_by(svc, m, cur)
        if kept_off is None:
            put["enabled"] = True
        else:
            note = ((note + "; ") if note else "") + (
                ("the slot stays switched off: who switched it off could not be read; run "
                 "the installer again in a moment" if kept_off.get("unread") else
                 f"the slot stays switched off: {kept_off['actor'] or 'an admin'} switched it "
                 f"off at {time.strftime('%Y-%m-%d %H:%M', time.localtime(kept_off['ts']))}"
                 + (f" (rev {kept_off['rev']})" if kept_off.get("rev") else "")
                 + f"; an admin switches it on again in {m['project']}'s settings "
                 f"(slots.{m['slot']}.enabled)"))
    if win and all(cur.get(k) == v for k, v in put.items()) \
            and not any(k in cur for k in drop) and cur:
        # v0.181.351: a Windows ready that changes nothing writes no settings revision
        try:
            rev = {"rev": (svc.automation.deployed(m["project"]) or {}).get("rev"),
                   "unchanged": True}
        except Exception as e:                                   # noqa: BLE001
            return _err(e)
    else:
        try:
            rev = svc.automation.put_slot(m["project"], m["slot"], put, name,
                                          note=f"slot {m['slot']} ready", remove=drop)
        except Exception as e:                                   # noqa: BLE001
            return _err(e)
    svc.machines.event(name, "ready", _addr(), "; ".join(x for x in (
        ("Studio gate on" if put.get("studio_gate") else
         "Studio gate off" if "studio_gate" in drop else ""),
        (f"lanes account {put['lanes_user']}" if put.get("lanes_user") else
         "no lanes account" if win and "lanes_user" in b and not stored_lu else ""), note,
        "nothing changed" if win and rev.get("unchanged") else "")
        if x))
    return {"ok": True, "settings_rev": rev.get("rev"), **({"note": note} if note else {}),
            **({"enabled": kept_off is None} if win else {}),
            **({"switched_off_by": kept_off["actor"]} if kept_off else {}),
            **({"unchanged": True} if win and rev.get("unchanged") else {}),
            **({"studio_gate": bool(put.get("studio_gate"))} if "studio_gate" in b else {}),
            **({"lanes_user": str(put.get("lanes_user") or stored_lu or "")}
               if "lanes_user" in b else {})}


def _switched_off_by(svc, m: dict, cur: dict) -> Optional[dict]:
    """v0.181.351 (C-3): who switched a Windows slot off, when someone but Foundry or the slot
    itself did: the machine's marker {actor, ts, rev} (Machines.switched_off, set by every
    deployed revision that turns slots.<slot>.enabled off: note_slot_switches). None (the slot
    may be switched on) when it is on or nobody set the marker (Add switched it off for its
    installer, or it was moved in switched off). A read that fails keeps it off. Reads one
    machine row: no settings history is loaded. Settings that could not be read ({}) count as
    off here, so the marker decides."""
    if cur and cur.get("enabled") is not False:
        return None
    try:
        return svc.machines.switched_off(m["name"])
    except Exception:                                            # noqa: BLE001
        return {"actor": "", "ts": 0.0, "rev": None, "unread": True}


def note_slot_switches(db, project: str, before: Optional[dict], after: dict, actor: str,
                       rev: Optional[int], ts: float) -> None:
    """v0.181.351 (C-3): called for every deployed settings revision (automation_store
    _append: the settings page's deploy and rollback, the operator chat's, and every put_slot
    of Access -> Machines and the slot pool). A slot of the project turned off (on before,
    off now) by anyone but the slot's own key (actor = the machine's name) marks its machine
    as switched off by that actor; one turned on again by anyone but the slot itself clears
    the mark. A Windows slot's /ready keeps the slot off while the mark is set."""
    def slots(doc):
        s = (((doc or {}).get("settings") or {}).get("slots") or {})
        return s if isinstance(s, dict) else {}
    old, new = slots(before), slots(after)
    for sid, ns in new.items():
        if not isinstance(ns, dict):
            continue
        os_ = old.get(sid)
        was_on = isinstance(os_, dict) and os_.get("enabled") is not False
        now_on = ns.get("enabled") is not False
        if was_on and not now_on:
            db.execute("UPDATE machines SET switched_off_by=?, switched_off_ts=?, "
                       "switched_off_rev=? WHERE kind='slot' AND project=? AND slot=? AND "
                       "name<>?", ((actor or "?")[:80], float(ts), int(rev or 0), project,
                                   sid, actor or ""))
        elif now_on and not was_on:
            db.execute("UPDATE machines SET switched_off_by='', switched_off_ts=0, "
                       "switched_off_rev=0 WHERE kind='slot' AND project=? AND slot=? AND "
                       "name<>? AND switched_off_by<>''", (project, sid, actor or ""))


# ----------------------------------------------------------------------------- ssh (v0.162.0)
#
# The workstation that runs the coordinator registers its own ssh PUBLIC key here at start
# (POST /v1/foundry/control/workstation-ssh, orchestration key), so it is never pasted by hand
# and a new main PC simply registers itself. Every slot host allows these keys (its installer,
# then a timer: GET /v1/foundry/secrets/authorized-keys) and reports its own ssh HOST keys
# (POST /v1/foundry/secrets/host-keys), which the coordinator gets back to check each slot
# strictly (foundry_coordinator/slot_ssh.py) instead of trusting on first use.

def enrolled_workstation(svc, client: str) -> bool:
    """Is this the coordinator's key of a workstation that enrolled (WS_KEYS, the first)?"""
    m = svc.machines.get(client) if client else None
    return bool(m and m["kind"] == "workstation" and m.get("enrolled_ts"))


def workstation_projects(svc, client: str) -> list[str]:
    """The projects whose slot hosts let in the workstation that registered with this key: the list
    of a key made by hand, what the same PC runs with other keys (a PC may have a key for each
    project), and what it goes on with for now (key_projects). [] = every slot host (a key without a
    list, an enrolled workstation's)."""
    from .key_projects import noted
    c = next((c for c in svc.config_store.config.clients or [] if c.name == client), None)
    if c is None or not c.projects or enrolled_workstation(svc, client):
        return []
    return list(dict.fromkeys([*c.projects, *pc_projects(svc, client), *noted(svc, client)]))


def pc_projects(svc, client: str) -> list[str]:
    """What the PC that registered its ssh key with this key asked to run with its other keys in the
    last week (workstation_active, which refuses a project its key does not name): made by hand, or
    from its enrolment, as a PC has one ssh key. Not with a user's key: that has one of its own."""
    from .project_limits import owner_limited
    rows = svc.machines.db.query(
        "SELECT DISTINCT x.project, x.client FROM workstation_claims x JOIN workstation_keys k ON k.name=x.name AND "
        "k.addr=x.addr WHERE k.client=? AND x.client != ? AND x.addr != '' AND x.last_ts >= ? ORDER BY x.project",
        (client, client, svc.machines.clock() - 7 * 86400))
    users = {n for n in {r["client"] for r in rows} if owner_limited(svc, {"client_id": n})}
    return list(dict.fromkeys(r["project"] for r in rows if r["client"] not in users))


def host_projects(svc, m: dict) -> set:
    """The projects of every slot on the host of slot `m` (its slots share one authorized_keys): the
    same address, or an ssh host key both reported after they enrolled from the same address."""
    def at(x):
        return str(x.get("host") or "").split("@")[-1].strip().lower()
    mine = set(svc.machines.host_keys(m["name"]))
    return {x["project"] for x in svc.machines.list() if x["kind"] == "slot" and x.get("project") and (
        x["name"] == m["name"] or (at(x) and at(x) == at(m)) or (
            m.get("enrolled_addr") and x.get("enrolled_addr") == m["enrolled_addr"]
            and mine & set(svc.machines.host_keys(x["name"]))))}


def authorized_keys(svc, m: Optional[dict] = None) -> list[str]:
    """What slot hosts allow: the registered workstation keys + the extra keys on Machines. With the
    slot `m`: what its host allows, without the workstations kept to other projects."""
    out = []
    here = host_projects(svc, m) if m else set()

    def lets_in(w) -> bool:
        only = workstation_projects(svc, w["client"]) if m else []
        return not only or bool(here & set(only))
    for k in [w["public_key"] for w in svc.machines.workstations() if lets_in(w)] + \
            list(svc.config_store.config.machines.slot_ssh_keys or []):
        if k and k not in out:
            out.append(k)
    return out


def _slot_caller(svc) -> dict:
    """The enrolled slot behind this secrets-scope key (or MachineError)."""
    c = client_auth.current()
    m = svc.machines.get(str(c.get("client_id") or ""))
    if not m or m["kind"] != "slot" or m["slot"] not in (c.get("slots") or []):
        raise MachineError("this key is not an enrolled slot", "forbidden", 403)
    return m


def slot_hosts(svc, only: Optional[list] = None) -> list[dict]:
    """Every slot's ssh address and reported host keys (for the coordinator's known_hosts). `only`:
    the slots on hosts that hold one of these projects."""
    out = []
    for m in svc.machines.list():
        if m["kind"] != "slot" or not m.get("host"):
            continue
        if only and not host_projects(svc, m) & set(only):
            continue
        out.append({"machine": m["name"], "project": m["project"], "slot": m["slot"],
                    "host": m["host"].split("@")[-1], "host_keys": svc.machines.host_keys(m["name"])})
    return out


def _others_workstation(svc, name: str, key: str, client: str) -> str:
    """For a key with a list: the other key this workstation registered with already ("" = none): with
    this very ssh key, and it stays as it is. Raises when only the name or only the ssh key is the same."""
    from . import slot_access
    known = {c.name for c in svc.config_store.config.clients or []}
    data = key.split()[:2]
    for w in svc.machines.workstations():
        same = w["public_key"].split()[:2] == data
        if w["client"] == client or w["client"] not in known or not (same or w["name"] == name):
            continue
        if same and w["name"] == name:
            return w["client"]
        raise MachineError(f"another key registered {'this ssh key' if same else f'a workstation named {name}'}"
                           " already: remove it on Access → Machines → Workstations first", "name_taken", 409)
    slot_access.ensure(svc.machines.db)
    if svc.machines.db.query_one("SELECT 1 FROM user_ssh_keys WHERE public_key=?", (" ".join(data),)):
        raise MachineError("this ssh key is a user's already: remove that user's PC on Access → Machines first, "
                           "or enroll this PC there", "key_taken", 409)
    return ""


@router.post("/v1/foundry/control/workstation-ssh")
async def workstation_ssh(request: Request):
    """{name, public_key} from the coordinator at start -> {status, fingerprint, slots}."""
    svc = _svc(request)
    from . import slot_access
    from .owners import key_user
    from .project_limits import refuse_users_key
    client = str(client_auth.current().get("client_id") or "")
    user = key_user(svc, client) if slot_access.on(svc) else ""
    refused = None if user else refuse_users_key(svc, "registering a key every slot host trusts")
    if refused is not None:            # v0.181.322
        return refused
    from . import key_projects
    from .project_limits import held_admin
    if held_admin():                   # v0.181.429
        return _err(MachineError("registering a key every slot host trusts needs a coordinator's key, or "
                                 "an admin key that is not limited to projects", "limited_to_projects", 403))
    try:
        b = await _body(request)
        name = str(b.get("name") or "").strip()
        if not WS_NAME_RE.match(name):
            raise MachineError("name: the workstation's name (letters, digits, . _ -)")
        key = check_pubkey(b.get("public_key"), "public_key")
        if user:                       # v0.181.375 (D73): that user's slots only, and only Foundry's commands
            status = slot_access.register(svc, name, key, client, user, _addr())
            if status != "seen":
                svc.machines.event(f"{user}/{name}", "user_key_" + status, _addr(),
                                   f"{fingerprint(key)} of {user}")
            return JSONResponse({"ok": True, "status": status, "fingerprint": fingerprint(key), "limited": True,
                                 "slots": slot_access.slots_of(svc, client)}, headers={"Cache-Control": "no-store"})
        only = workstation_projects(svc, client)
        there = _others_workstation(svc, name, key, client) if only else ""
    except MachineError as e:
        return _err(e)
    status = "seen" if there else svc.machines.register_workstation(name, key, client, _addr())
    only = only and workstation_projects(svc, client)            # (its other keys count from now on)
    if status != "seen":
        fp = fingerprint(key)
        svc.machines.event(name, "workstation_key_" + status, _addr(), f"{fp} via {client}")
        try:
            svc.control.raise_alert(
                f"workstation_key:{name}:{fp}", "workstation_key", "info",
                f"Workstation {name} registered its ssh key",
                f"{name} ({_addr() or '?'}, client {client}) registered ssh key {fp}. Studio slots "
                + (f"of {', '.join(only)} " if only else "") +
                "allow it within a few minutes. If this is not your PC, remove it on Access → "
                "Machines → Workstations.", {})
        except Exception:                                        # noqa: BLE001
            pass
    beside = key_projects.noted(svc, client) if only else []
    listed = [p for p in only if p not in beside]
    held = {"held": f"this key is limited to {', '.join(listed)}"
                    + (f" ({', '.join(beside)} goes on for now)" if beside else "")
                    + ": only the hosts of their slots let this "
                    "workstation in, the host of a new slot within 5 minutes. For another project add it to "
                    "the key on Access → Clients & Keys, or enroll this PC on Access → Machines"} if only else {}
    if there:                          # a PC with a key for each project, or one that is enrolled as well
        held = {} if not workstation_projects(svc, there) else {"held": f"this PC registered its ssh key with the key {there}: the slot hosts go by that key's "
                        "projects, and by those this PC asked to run with its other keys in the last week (a host "
                        "lets it in within 5 minutes after that). One key that names every project is simpler"}
    if held and (why := key_projects.ended_for(svc, client)):
        held = {"held": f"{held['held']}. {why}"}
    return JSONResponse({"ok": True, "status": status, "fingerprint": fingerprint(key),
                         "slots": slot_hosts(svc, only), **held}, headers={"Cache-Control": "no-store"})


@router.post("/v1/foundry/control/workstation-active")
async def workstation_active(request: Request):
    """{project, name, release?} from a coordinator (orchestration key), every minute ->
    {active, holder}. The first coordinator to ask holds the project; another one stays on
    standby until Make active (LINUX_WORKSTATION_PLAN W4). `release` steps down (Export)."""
    svc = _svc(request)
    try:
        b = await _body(request)
        project = str(b.get("project") or "").strip()
        name = str(b.get("name") or "").strip()[:64]
        if not project:
            raise MachineError("project: the project this coordinator runs")
    except MachineError as e:
        return _err(e)
    c = client_auth.current()
    client = str(c.get("client_id") or "")
    from .project_limits import allowed as _allowed
    if not _allowed(svc, project, c):
        return _err(MachineError(f"this key may not run project {project!r}", "forbidden", 403))
    if b.get("release") is True:
        done = svc.machines.release(project, client)
        if done:
            svc.machines.event(name or client, "workstation_released", _addr(), project)
        return {"active": False, "released": done, "holder": svc.machines.active(project)}
    before = svc.machines.active(project)
    active, holder = svc.machines.claim(project, client, name, _addr())
    if active and (before is None or before["client"] != client):
        svc.machines.event(name or client, "workstation_active", _addr(), project)
    if not active:
        try:
            svc.control.raise_alert(
                f"workstation_standby:{project}:{client}", "workstation_standby", "warning",
                f"{name or client} is on standby for {project}",
                f"{name or client} ({_addr() or '?'}) wants to run {project}, but "
                f"{holder.get('name') or holder.get('client')} holds it, so it starts no sprints. "
                "To move the project, press Make active on Access -> Machines.",
                {"project_id": project})
        except Exception:                                        # noqa: BLE001
            pass
    return {"active": active, "holder": {k: holder.get(k) for k in
                                         ("client", "name", "addr", "last_ts")}}


@router.get("/v1/foundry/control/workstation-enrollment")
async def workstation_enrollment(request: Request, project: str = "", repo_key: bool = False):
    """The enrollment answer again, WITHOUT keys, for an enrolled workstation's installer run
    without a code (repair / upgrade): its coordinator key (<name>, orchestration) asks;
    `project` (default the machine's) must be one its key covers. `repo_key=true` adds the
    game's repo key (only when the installer has to clone the game again)."""
    svc = _svc(request)
    c = client_auth.current()
    m = svc.machines.get(str(c.get("client_id") or ""))
    if not m or m["kind"] != "workstation":
        return _err(MachineError("this key is not an enrolled workstation's coordinator key",
                                 "forbidden", 403))
    project = str(project or m["project"] or "").strip()
    from .project_limits import allowed as _allowed
    if not project or not _allowed(svc, project, c):
        return _err(MachineError(f"this key does not cover project {project!r}: add the project "
                                 "to the workstation on Access → Machines and use its code",
                                 "forbidden", 403))
    cfg = _cfg(request)
    if repo_key and not proxy_trust.is_https(request) and not cfg.secrets.allow_http:
        return _err(MachineError("this router hands out keys only over HTTPS: use "
                                 f"{proxy_trust.machine_where(cfg, request.app)}", "https_only", 403))
    svc.machines.event(m["name"], "repair_read", _addr(), project)
    body = _ws_answer(request, svc, m, project, {}, _addr(), None, repo=bool(repo_key))
    body.update(repair=True, keys_kept=ws_key_names(m["name"]))
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@router.get("/v1/foundry/secrets/enrollment")
async def slot_enrollment(request: Request):
    """The enrollment answer again, WITHOUT the key, for an enrolled slot's installer run
    without a code (repair / upgrade; setup-host.sh, slot.ps1): its own secrets-scope key."""
    svc = _svc(request)
    try:
        m = _slot_caller(svc)
    except MachineError as e:
        return _err(e)
    from . import __version__
    from .secrets_api import slot_settings
    s = slot_settings(svc, m["project"], m["slot"])
    svc.machines.event(m["name"], "repair_read", _addr(), f"{m['project']}/{m['slot']}")
    return JSONResponse({"machine": m["name"], "kind": "slot", "project": m["project"],
                         "slot": m["slot"], "os": m.get("os") or "linux",
                         "ssh_user": _ssh_user(m),            # v0.181.351, as at enrolment
                         "router_version": __version__, "settings": s,
                         "vnc": _vnc_view(svc, m, s), "ssh_authorized_keys": authorized_keys(svc, m),
                         "tls": _tls(request), "repair": True, "specs": _specs(svc),
                         "release_sources": _release_sources(svc, request)},  # v0.181.357 (R1)
                        headers={"Cache-Control": "no-store"})


@router.post(A + "/active")
@_guard
async def make_workstation_active(request: Request):
    """{project, client}: this workstation runs the project's sprints from its next check-in
    (within a minute); the old holder goes on standby. {project, client, forget: true} drops a
    workstation from the list."""
    svc = _svc(request)
    b = await _body(request)
    project, client = str(b.get("project") or ""), str(b.get("client") or "")
    if b.get("forget") is True:
        if not svc.machines.forget_claim(project, client):
            raise MachineError(f"no workstation {client!r} for {project!r}", "not_found", 404)
        svc.machines.event(client, "workstation_forgotten", _addr(), project)
        return {"ok": True, "claims": svc.machines.claims(project)}
    if not svc.machines.make_active(project, client):
        raise MachineError(f"no workstation {client!r} has asked to run {project!r}",
                           "not_found", 404)
    svc.machines.event(client, "workstation_made_active", _addr(), f"{project} by {_actor()}")
    return {"ok": True, "claims": svc.machines.claims(project)}


@router.get("/v1/foundry/secrets/authorized-keys")
async def slot_authorized_keys(request: Request):
    """The keys a slot host allows to log in as `studio` (its key-refresh timer)."""
    svc = _svc(request)
    try:
        m = _slot_caller(svc)
    except MachineError as e:
        return _err(e)
    from .secrets_api import slot_settings
    s = slot_settings(svc, m["project"], m["slot"])
    from . import slot_access
    # users' own keys (v0.181.375): only for the host itself, never for its container
    limited = slot_access.answer(svc, m) if slot_access.from_host(request, svc, m["name"]) else None
    # the host settings the timer applies live (docker update): never anything secret
    return JSONResponse({"keys": authorized_keys(svc, m), **({"limited": limited} if limited else {}),
                         "host": {"cpu_limit": int(s.get("cpu_limit") or 0),
                                  "container": str(s.get("container") or "studio-slot")}},
                        headers={"Cache-Control": "no-store"})


@router.post("/v1/foundry/secrets/host-keys")
async def slot_host_keys(request: Request):
    """{keys: [ssh host public keys]} from the slot host (installer and timer)."""
    svc = _svc(request)
    from . import slot_access
    try:
        m = _slot_caller(svc)
        host = slot_access.from_host(request, svc, m["name"])
        if not host and slot_access.has_host_key(svc, m["name"]):
            raise MachineError("only the slot's host reports its ssh keys: run its setup-host.sh again with a "
                               "new code", "forbidden", 403)
        b = await _body(request)
        raw = b.get("keys")
        if not isinstance(raw, list) or not raw or len(raw) > 8:
            raise MachineError("keys: the host's ssh public keys (1-8)")
        # host keys carry the host's name as comment: keep "type blob" only
        keys = [" ".join(check_pubkey(k, "keys").split()[:2]) for k in raw]
    except MachineError as e:
        return _err(e)
    slot_access.supports(svc, m["name"], host and b.get("limited") is True)
    pending = False
    if (m.get("os") or "linux") == "windows" and svc.machines.host_keys(m["name"]) \
            and sorted(set(keys)) != sorted(svc.machines.host_keys(m["name"])):
        # v0.181.351 (C-2): a Windows slot's first host keys are stored; a change is kept
        # aside, never used, until an admin accepts it on Access -> Machines (code on the slot
        # may hold the slot key, and with a place on the LAN could pose as the slot)
        pending = True
        if svc.machines.set_pending_host_keys(m["name"], keys):
            fps = ", ".join(fingerprint(k) for k in sorted(set(keys)))
            svc.machines.event(m["name"], "slot_host_keys_changed", _addr(), fps)
            try:
                svc.control.raise_alert(
                    f"slot_host_keys:{m['name']}", "slot_host_keys_changed", "warning",
                    f"{m['name']} reported new ssh host keys",
                    f"{m['name']} reported ssh host keys that differ from the accepted ones "
                    f"({fps}). The coordinator keeps using the accepted keys. Accept them on "
                    "Access → Machines → Settings only if the slot was reinstalled; else "
                    "something on the slot or the network may be posing as it.",
                    {"project_id": m["project"]})
            except Exception:                                    # noqa: BLE001
                pass
    elif svc.machines.set_host_keys(m["name"], keys):
        svc.machines.event(m["name"], "host_keys", _addr(),
                           ", ".join(fingerprint(k) for k in sorted(set(keys))))
    g = b.get("gpu")                  # v0.162.4: {device, in_use, name} from the slot host
    if isinstance(g, dict):
        gpu = {"device": bool(g.get("device")), "in_use": bool(g.get("in_use")),
               "name": re.sub(r"[^\w ()./+-]", "", str(g.get("name") or ""))[:80]}
        old = svc.machines.host_info(m["name"])
        if old.get("gpu") != gpu:
            svc.machines.set_host_info(m["name"], {**old, "gpu": gpu, "ts": time.time()})
            svc.machines.event(m["name"], "gpu", _addr(),
                               ("in use: " if gpu["in_use"] else "present, not used: "
                                if gpu["device"] else "none") + gpu["name"])
    return {"ok": True, "count": len(set(keys)),
            **({"pending": True, "note": "these host keys differ from the accepted ones: they "
                                         "wait for an admin on Access → Machines"}
               if pending else {})}


def _admin_caller(what: str) -> dict:
    """v0.181.351: an admin's sign-in or admin-scoped key, whatever the router's admin
    protection, and never the operator chat's in-process admin calls."""
    cur = client_auth.current()
    if "admin" not in (cur.get("scopes") or []) or cur.get("internal") or \
            client_auth.limited_admin(cur):
        raise MachineError(f"{what} needs an admin's sign-in or an admin-scoped key"
                           + (" that is not limited to projects" if client_auth.limited_admin(cur)
                              else ""), "forbidden", 403)
    return cur


def _pending_body(svc, name: str, b: dict) -> tuple:
    m = svc.machines.get(name)
    if not m or m["kind"] != "slot":
        raise MachineError(f"no slot {name!r}", "not_found", 404)
    pend = svc.machines.pending_host_keys(name)
    if not pend:
        raise MachineError(f"{name} has no host keys waiting", "none_pending", 409)
    want = sorted({fingerprint(k) for k in pend})
    sent = b.get("fingerprints")
    if not isinstance(sent, list) or sorted({str(x) for x in sent}) != want:
        # the page sends what it showed: a set that changed since is never taken unseen
        raise MachineError("fingerprints: the pending keys' fingerprints as shown (they may "
                           "have changed: reload the page)", "changed", 409)
    return m, pend, want


@router.post(A + "/{name}/host-keys/accept")
@_guard
async def accept_host_keys(request: Request, name: str):
    """{fingerprints: [...]}: an admin takes a Windows slot's pending ssh host keys as its own
    (v0.181.351, C-2); the coordinator checks the slot against them from its next start."""
    svc = _svc(request)
    _admin_caller("accepting a slot's host keys")
    m, pend, want = _pending_body(svc, name, await _body(request))
    svc.machines.set_host_keys(name, pend)
    svc.machines.set_pending_host_keys(name, [])
    svc.machines.event(name, "host_keys_accepted", _addr(), f"{', '.join(want)} by {_actor()}")
    try:
        svc.control._resolve(f"slot_host_keys:{name}", f"accepted by {_actor()}")
    except Exception:                                            # noqa: BLE001
        pass
    return {"ok": True, "host_keys": [{"type": k.split()[0], "fingerprint": fingerprint(k)}
                                      for k in svc.machines.host_keys(name)]}


@router.post(A + "/{name}/host-keys/discard")
@_guard
async def discard_host_keys(request: Request, name: str):
    """{fingerprints: [...]}: an admin drops a Windows slot's pending ssh host keys (the
    accepted ones stay)."""
    svc = _svc(request)
    _admin_caller("discarding a slot's host keys")
    m, pend, want = _pending_body(svc, name, await _body(request))
    svc.machines.set_pending_host_keys(name, [])
    svc.machines.event(name, "host_keys_discarded", _addr(), f"{', '.join(want)} by {_actor()}")
    try:
        svc.control._resolve(f"slot_host_keys:{name}", f"discarded by {_actor()}")
    except Exception:                                            # noqa: BLE001
        pass
    return {"ok": True}


@router.post("/v1/foundry/secrets/lanes-key")
async def slot_lanes_key(request: Request):
    """v0.181.351: a Windows slot's installer (as the admin, with the slot key), after its
    ready: make the slot's lanes key, or a new one (the old one stops working at once). The
    answer holds the key once ({"key": ...}); the router keeps only its hash."""
    svc = _svc(request)
    cfg = _cfg(request)
    try:
        m = _slot_caller(svc)
        if not proxy_trust.is_https(request) and not cfg.secrets.allow_http:
            raise MachineError("this router hands out keys only over HTTPS: use "
                               f"{proxy_trust.machine_where(cfg, request.app)}", "https_only", 403)
        if (m.get("os") or "linux") != "windows":
            raise MachineError("only a Windows slot has a lanes key (a Linux slot's lanes run "
                               "in its container)", "not_windows", 409)
        from .secrets_api import slot_settings
        lu = str(slot_settings(svc, m["project"], m["slot"]).get("lanes_user") or "").strip()
        if not lu:
            raise MachineError(f"{m['name']} has no lanes account: its installer reports it at "
                               "ready first (-LanesUser)", "no_lanes_user", 409)
        sk = _client(cfg, m["name"])
        if sk is None or not sk.enabled:
            raise MachineError("this key is not an enrolled slot", "forbidden", 403)
        name = lanes_key_name(m["name"])
        had = _client(cfg, name)
        if had is not None and not is_lanes_key(had):
            raise MachineError(f"a client key named {name!r} already exists and is not a lanes "
                               "key: rename or delete it on Clients & Keys first", "name_taken",
                               409)
    except MachineError as e:
        return _err(e)
    key = client_keys.generate_key()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entry = {"name": name, "key_hash": client_keys.hash_key(key),
             **({"owner": sk.owner} if getattr(sk, "owner", "") else {}),
             "key_hint": client_keys.hint(key), "scopes": ["secrets"],
             "projects": list(sk.projects or []), "slots": list(sk.slots or []),
             "secret_names": list(getattr(sk, "secret_names", None) or []), "enabled": True,
             "note": f"{LANES_KEY_NOTE} of {m['name']}: its lanes account {lu} (pulls only; "
                     f"made {now[:10]}; bound to slot key {slot_key_tag(sk)})",
             "created": now}

    def mutate(raw):
        raw.setdefault("clients", [])
        if raw["clients"] is None:
            raw["clients"] = []
        raw["clients"] = [c for c in raw["clients"] if c.get("name") != name] + [entry]
    svc.config_store.save(mutate)
    svc.machines.event(m["name"], "lanes_key_rotated" if had is not None else "lanes_key_made",
                       _addr(), f"{name} for {lu}")
    return JSONResponse({"key": key, "name": name, "lanes_user": lu,
                         "rotated": had is not None}, headers={"Cache-Control": "no-store"})


@router.delete(A + "/workstations/{name}")
@_guard
async def remove_workstation(request: Request, name: str):
    """Forget a workstation's ssh key: slot hosts drop it at their next key refresh."""
    svc = _svc(request)
    if not svc.machines.remove_workstation(name):
        raise MachineError(f"no workstation {name!r}", "not_found", 404)
    svc.machines.event(name, "workstation_key_removed", _addr())
    return {"ok": True}


__all__ = ["router", "Machines", "derived_slot", "new_code", "norm_code", "code_hash",
           "authorized_keys", "fingerprint", "check_pubkey"]
