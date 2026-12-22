"""Users' own keys on Studio slot hosts (v0.181.375, plan 17.1 D73).

An admin's workstation has a key every slot host trusts. A user's workstation never gets that one:
it registers its own ssh key, and a slot host allows it only for the slots of that user's projects
and only with a forced command (contrib/studio-slot/proxmox/slot-access.py) that starts Foundry's
slot commands and nothing else. Off until an admin turns on `machines.user_slot_keys` (Access ->
Machines).

The host fetches the keys every 5 minutes (GET /v1/foundry/secrets/authorized-keys, `limited`) and
reports which it still has (POST /v1/foundry/secrets/limited-keys). `has` is its last report. `known`
is what it may still allow: what it was sent, until a report about the newest answer says otherwise. A slot goes to
another user only when nothing in `known` is someone else's (slot_pool, `waits_for`).

Both calls, and a Linux slot's ssh host keys, are taken only from the host itself: the slot's key is
readable in the container, so the host has a credential of its own (`host_hash`), given with the
enrolment code and kept where only its root reads it. A slot enrolled before has none and gets no
user's key until it is enrolled again with a new code.
"""

from __future__ import annotations

import hmac
import json
import threading
from typing import Optional

from fastapi import APIRouter, Request

router = APIRouter()
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS user_ssh_keys (
    public_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, name TEXT NOT NULL,
    client TEXT NOT NULL, user TEXT NOT NULL, addr TEXT NOT NULL DEFAULT '',
    first_ts REAL NOT NULL, last_ts REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS slot_access (
    machine TEXT PRIMARY KEY, supports INTEGER NOT NULL DEFAULT 0, serial INTEGER NOT NULL DEFAULT 0,
    known TEXT NOT NULL DEFAULT '[]', has TEXT NOT NULL DEFAULT '[]',
    reported_ts REAL NOT NULL DEFAULT 0, own_user TEXT NOT NULL DEFAULT '',
    host_hash TEXT NOT NULL DEFAULT '', needs_code INTEGER NOT NULL DEFAULT 0)""")
HOST_HEADER = "x-foundry-host-key"
REMOVED_USER = "a removed user"         # own_user of a host whose user is gone: nobody's projects
MAX_KEYS = 20                           # a user's workstations have one each
_LOCK = threading.RLock()               # an answer to a host and a move's check never cross


def ensure(db) -> None:
    if not getattr(db, "_slot_access_ready", False):
        for s in SCHEMA:
            db.execute(s)
        db._slot_access_ready = True


def on(svc) -> bool:
    return bool(svc.config_store.config.machines.user_slot_keys)


def _row(db, machine: str) -> dict:
    ensure(db)
    r = db.query_one("SELECT * FROM slot_access WHERE machine=?", (machine,))
    d = dict(r) if r else {"machine": machine, "supports": 0, "serial": 0, "known": "[]", "has": "[]",
                           "reported_ts": 0, "own_user": "", "host_hash": "", "needs_code": 0}
    d["known"], d["has"] = json.loads(d["known"]), json.loads(d["has"])
    return d


def _put(db, machine: str, **kv) -> None:
    ensure(db)
    db.execute("INSERT OR IGNORE INTO slot_access (machine) VALUES (?)", (machine,))
    for k, v in kv.items():             # the names are this module's own
        db.execute(f"UPDATE slot_access SET {k}=? WHERE machine=?", (v, machine))


# ------------------------------------------------------------------------- the users' keys

def register(svc, name: str, key: str, client: str, user: str, addr: str) -> str:
    """A user's workstation gives its public key: 'new', 'changed' or 'seen'. Raises MachineError."""
    from .machines import MachineError, fingerprint
    db, now = svc.machines.db, svc.machines.clock()
    ensure(db)
    key = " ".join(key.split()[:2])
    if not _names_its_type(key):
        raise MachineError("public_key: that is no ssh key of the type it names")
    with _LOCK:
        plain = {" ".join(k.split()[:2]): c for k, c in
                 [(w["public_key"], w["client"]) for w in svc.machines.workstations()]
                 + [(k, "") for k in svc.config_store.config.machines.slot_ssh_keys or []]}
        if key in plain and plain[key] != client:
            raise MachineError("this ssh key is already an admin's", "key_taken", 409)
        if key in plain:                # the same workstation, an admin's until now
            svc.machines.drop_access([client])
        old = db.query_one("SELECT * FROM user_ssh_keys WHERE public_key=?", (key,))
        if old and old["user"] != user:
            raise MachineError("this ssh key is already another user's", "key_taken", 409)
        if old and old["client"] == client:
            db.execute("UPDATE user_ssh_keys SET last_ts=?, addr=?, name=? WHERE public_key=?",
                       (now, addr[:80], name, key))
            return "seen"
        if db.query_one("SELECT COUNT(*) AS n FROM user_ssh_keys WHERE user=? AND client!=? AND public_key!=?",
                        (user, client, key))["n"] >= MAX_KEYS:
            raise MachineError("too many workstations of this user gave an ssh key: remove one first",
                               "too_many", 429)
        had = db.execute_count("DELETE FROM user_ssh_keys WHERE client=? OR public_key=?", (client, key))
        db.execute("INSERT INTO user_ssh_keys (public_key, fingerprint, name, client, user, addr, first_ts, "
                   "last_ts) VALUES (?,?,?,?,?,?,?,?)",
                   (key, fingerprint(key), name, client[:80], user, addr[:80], now, now))
        return "changed" if had else "new"


def _names_its_type(key: str) -> bool:
    """The key's data starts with the type its line names (a host's sshd reads nothing else)."""
    import base64
    try:
        kind, data = key.split()
        blob = base64.b64decode(data, validate=True)
    except ValueError:
        return False
    return blob.startswith(len(kind).to_bytes(4, "big") + kind.encode()) and len(blob) > len(kind) + 8


def forget(db, clients=(), key: str = "") -> int:
    """The keys these client keys gave, or this very key (it is an admin's now), are no user's."""
    ensure(db)
    key = " ".join(key.split()[:2])
    return sum(db.execute_count("DELETE FROM user_ssh_keys WHERE client=?", (c,)) for c in clients) + (
        db.execute_count("DELETE FROM user_ssh_keys WHERE public_key=?", (key,)) if key else 0)


def _user_of(svc, client: str) -> str:
    """The enabled user, no admin, whose working key `client` is ("" = none); read fresh."""
    from .owners import key_owner_user
    c = next((c for c in svc.config_store.config.clients or [] if c.name == client), None)
    u = key_owner_user(svc, client) if c is not None and c.enabled else None
    return u["name"] if u and u["enabled"] and u["role"] != "admin" else ""


def _covers(svc, client: str, project: str) -> bool:
    c = next((c for c in svc.config_store.config.clients or [] if c.name == client), None)
    return c is not None and (not c.projects or project in c.projects)


def keys_for(svc, m: dict) -> list:
    """The user_ssh_keys rows the slot's host should allow now."""
    from . import owners as O
    from . import slot_pool as SP
    if not on(svc) or m.get("kind") != "slot" or not m.get("project") or m.get("os") == "windows":
        return []
    user = O.project_owner(svc, str(m["project"]))
    if not O.nonadmin_user(svc, user) or SP.pending(m) \
            or SP.holders(svc, m) != {SP.account(svc, user)}:
        return []
    mv = SP.open_move(svc.machines.db, m["name"])
    if mv and str(mv["detail"] or "").startswith(SP.WAITS) and O.project_owner(svc, mv["to_project"]) != user:
        return []                       # released: until then the old owner's gate may still run
    db = svc.machines.db
    ensure(db)
    return [r for r in db.query("SELECT * FROM user_ssh_keys WHERE user=? ORDER BY first_ts", (user,))
            if _user_of(svc, r["client"]) == user and _covers(svc, r["client"], str(m["project"]))]


def slots_of(svc, client: str) -> list:
    """The slots a user's workstation may reach, for its coordinator (as machines.slot_hosts), each with
    `access`: ready | waiting (its host fetches the key within 5 minutes) | old_host."""
    from .machines import slot_hosts
    out = []
    for s in slot_hosts(svc):
        mine = [r["fingerprint"] for r in keys_for(svc, svc.machines.get(s["machine"]) or {})
                if r["client"] == client]
        if mine:
            r = _row(svc.machines.db, s["machine"])
            out.append({**s, "access": "old_host" if r["needs_code"] or not r["supports"] else
                        "ready" if mine[0] in r["has"] else "waiting"})
    return out


# -------------------------------------------------------------------------- the slot hosts

def new_host_key(svc, name: str) -> str:
    """The host's own credential, made with every enrolment (the one before stops working)."""
    from . import client_keys
    key = client_keys.generate_key()
    _put(svc.machines.db, name, host_hash=client_keys.hash_key(key), needs_code=0)
    return key


def from_host(request: Request, svc, name: str) -> bool:
    """The call comes from the slot's host, not from something in its container."""
    from . import client_keys
    want, got = _row(svc.machines.db, name)["host_hash"], request.headers.get(HOST_HEADER) or ""
    return bool(want and got) and hmac.compare_digest(want, client_keys.hash_key(got.strip()))


def has_host_key(svc, name: str) -> bool:
    return bool(_row(svc.machines.db, name)["host_hash"])


def needs_code(svc, name: str) -> None:
    """The slot's own key got a new value: its host is refused until it is enrolled again."""
    _put(svc.machines.db, name, needs_code=1)


def answer(svc, m: dict) -> Optional[dict]:
    """`limited` for the slot's host; None = nothing to say (off, and no user's key is there)."""
    from . import owners as O
    from .machines import game_repo_name
    with _LOCK:
        r = _row(svc.machines.db, m["name"])
        rows = keys_for(svc, m) if r["supports"] else []
        if not rows and not r["known"] and not on(svc):
            return None
        fps = [x["fingerprint"] for x in rows]
        serial = r["serial"] + 1
        _put(svc.machines.db, m["name"], serial=serial, known=json.dumps(sorted(set(r["known"]) | set(fps))))
    mine = O.projects_of(svc, rows[0]["user"]) if rows else []
    return {"serial": serial, "keys": [x["public_key"] for x in rows], "names": [x["name"] for x in rows], "projects": mine,
            "games": [game_repo_name(p) for p in mine], "known": r["known"]}


def supports(svc, name: str, yes: bool) -> None:
    if bool(_row(svc.machines.db, name)["supports"]) != yes:
        _put(svc.machines.db, name, supports=int(yes))


def waits_for(svc, name: str, user: str) -> list:
    """The users ("?" for a key nobody has any more) whose key the slot's host may still allow, other
    than `user`."""
    with _LOCK:
        db = svc.machines.db
        known = _row(db, name)["known"]
        rows = {r["fingerprint"]: r["user"] for r in db.query("SELECT fingerprint, user FROM user_ssh_keys")}
    return sorted({rows.get(fp, "?") for fp in known} - {user})


def own_user(svc, name: str) -> str:
    """The user whose own machine the slot's host is ("" = an admin's)."""
    return _row(svc.machines.db, name)["own_user"]


def set_own(svc, name: str, user: str) -> None:
    _put(svc.machines.db, name, own_user=user)


def user_gone(db, user: str) -> None:
    """The user was removed: a new one of that name does not get their hosts, nor does anyone."""
    ensure(db)
    db.execute("UPDATE slot_access SET own_user=? WHERE own_user=?", (REMOVED_USER, user))
    db.execute("DELETE FROM user_ssh_keys WHERE user=?", (user,))


def gone(db, name: str) -> None:
    """The machine was removed: its host is asked nothing more."""
    ensure(db)
    db.execute("DELETE FROM slot_access WHERE machine=?", (name,))


@router.post("/v1/foundry/secrets/limited-keys")
def limited_keys(request: Request, body: dict):
    """{serial, present: [fingerprints]} from the slot host, after it applied the answer `serial`: the
    users' keys it still allows or still runs something for. A move that waited for it goes on."""
    from .machines import MachineError, _addr, _err, _slot_caller, _svc
    svc = _svc(request)
    try:
        m = _slot_caller(svc)
        if not from_host(request, svc, m["name"]):
            raise MachineError("only the slot's host reports this", "forbidden", 403)
        present = body.get("present")
        if not isinstance(present, list) or len(present) > 200 or not all(isinstance(x, str) for x in present):
            raise MachineError("present: the fingerprints the host still allows")
    except MachineError as e:
        return _err(e)
    with _LOCK:
        db = svc.machines.db
        r = _row(db, m["name"])
        if body.get("serial") != r["serial"]:
            return {"ok": True, "stale": True}           # a newer answer is under way
        # nothing the host was never sent is taken from it
        left = sorted(set(present) & set(r["known"]))
        out = sorted(set(r["known"]) - set(left))
        _put(db, m["name"], known=json.dumps(left), has=json.dumps(left), reported_ts=svc.machines.clock())
    if out:
        svc.machines.event(m["name"], "user_keys_removed", _addr(), ", ".join(out))
    if body.get("signed_out") is True:
        svc.machines.event(m["name"], "studio_signed_out", _addr(), "a workstation lost its key: sign in "
                           "to Roblox again on the slot's desktop")
    from . import slot_pool as SP
    SP.host_cleared(svc, m["name"])
    return {"ok": True, "left": len(left)}


def view(svc, m: dict) -> dict:
    """For Access -> Machines and My account: {supported, users: [{user, name, state}], reported_ts, own}."""
    r = _row(svc.machines.db, m["name"])
    try:
        rows = keys_for(svc, m)
    except Exception:                                            # noqa: BLE001 (owners unreadable)
        rows = []
    want = {x["fingerprint"] for x in rows}
    return {"supported": bool(r["supports"]), "needs_code": bool(r["needs_code"]), "reported_ts": r["reported_ts"] or None, "own_user": r["own_user"],
            "keys": [{"user": x["user"], "name": x["name"], "fingerprint": x["fingerprint"],
                      "state": "allowed" if x["fingerprint"] in r["has"] else "waiting"} for x in rows],
            "leaving": len(set(r["known"]) - want)}


__all__ = ["answer", "forget", "from_host", "gone", "has_host_key", "keys_for", "needs_code", "new_host_key",
           "user_gone", "limited_keys", "on", "own_user", "register", "router",
           "set_own", "slots_of", "supports", "view", "waits_for"]
