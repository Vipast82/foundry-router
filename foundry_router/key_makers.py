"""Who made, or last changed, each client key and each user account: what the watching Owner's acts ask before a
sign-in counts as a person's (owner_acts.person). Nothing else asks it, and no key or account loses anything by it.

Two things are noted beside each name, each with who sent it as the router saw it: who set the secret (an account's:
the password), and who last changed the rest (the scopes, the owner and the projects; an account's: the role). A sign-in
counts when both were a person. Who sets a new secret has made the whole of it anew; any other change leaves the answer
about the secret as it is.

It was a person when somebody was signed in under their name, when it came with a key that itself counts as a
person's, or while the command on the router's own machine lets new admin keys be made. A tool's call, the router's own call
and the Full admin chat are never a person. Keys and accounts that were there before the first note stand as they were.
One that does not look as it was noted, or that came by another way than a save, counts as nobody's. An account's row
is named "user:<name>"."""
from __future__ import annotations

import hashlib
import json
import logging
import re

log = logging.getLogger("foundry.key_makers")
SCHEMA = """CREATE TABLE key_makers (name TEXT PRIMARY KEY, secret TEXT, secret_person INTEGER, secret_by TEXT,
  rest TEXT, rest_person INTEGER, rest_by TEXT, ts REAL)"""
UNKNOWN, PROGRAM = "not known", "a program"


def _h(v) -> str:
    return hashlib.sha256(json.dumps(v).encode()).hexdigest()


def key_looks(c) -> tuple:
    """(the secret, the rest) of a key, as they are noted."""
    from .client_keys import hash_key
    return (_h(c.key_hash or (hash_key(c.key) if c.key else "")),
            _h([sorted(c.scopes or []), str(c.owner or ""), sorted(c.projects or [])]))


def user_looks(u: dict) -> tuple:
    return _h(u["pw_hash"] or ""), _h(u["role"])


def install(svc) -> None:
    """Once at the router's start; the first time, the keys and accounts that are there are noted as they are."""
    from . import users
    accounts = users.store_svc(svc)
    if not svc.db.query_one("SELECT 1 AS x FROM sqlite_master WHERE name='key_makers'"):
        svc.db.execute(SCHEMA)
        for name, looks in _there(svc).items():
            _put(svc, name, looks, True, "before", True, "before")
    accounts.saved_hooks = getattr(accounts, "saved_hooks", [])
    accounts.saved_hooks.append(lambda name, before: user_saved(svc, name, before))
    svc.config_store.on_saved = getattr(svc.config_store, "on_saved", [])
    svc.config_store.on_saved.append(lambda before, raw: saved(svc))


def _there(svc) -> dict:
    """{name: looks} of every key and every account there is now."""
    return {**{c.name: key_looks(c) for c in svc.config_store.config.clients or []},
            **{"user:" + u["name"]: user_looks(u) for u in svc.db.query("SELECT name, role, pw_hash FROM users")}}


def _row(svc, name: str) -> dict:
    return svc.db.query_one("SELECT * FROM key_makers WHERE name=?", (name,)) or {}


def _put(svc, name: str, looks: tuple, secret: bool, secret_by: str, rest: bool, rest_by: str) -> None:
    svc.db.execute("INSERT OR REPLACE INTO key_makers (name, secret, secret_person, secret_by, rest, rest_person, rest_by, "
                   "ts) VALUES (?,?,?,?,?,?,?,?)", (name, looks[0], int(secret), secret_by[:120], looks[1], int(rest),
                                                    rest_by[:120], svc.control.clock()))


def _changed(svc, name: str, was, now: tuple, person: bool, who: str) -> None:
    """Notes one change, from the looks `was` (None = it is new) to `now`."""
    r = _row(svc, name)
    if was is None or was[0] != now[0]:
        return _put(svc, name, now, person, who, person, who)
    known = r.get("secret") == now[0]
    _put(svc, name, now, known and bool(r["secret_person"]), r["secret_by"] if known else UNKNOWN, person, who)


def _noted(svc, name: str, looks: tuple) -> bool:
    r = _row(svc, name)
    return bool(r and r["secret_person"] and r["rest_person"] and (r["secret"], r["rest"]) == looks)


def by_person(svc, c) -> bool:
    """Was this key made and last changed by a person?"""
    return _noted(svc, c.name, key_looks(c))


def user_by_person(svc, name: str, row: dict = None) -> bool:
    """The same of a user's account. `row`: as it was before a change that is being noted."""
    u = row or svc.db.query_one("SELECT name, role, pw_hash FROM users WHERE name=?", (name,))
    return bool(u) and _noted(svc, "user:" + name, user_looks(u))


def by_program(svc, name: str) -> bool:
    """Is it known that a tool, a chat or a key named like a program's made or changed this key, or made the key that
    did, and so on back to the first? It is then no proof
    of the owner (usage_stop.owner_proof). An admin's other keys, the open page and what is not known are not meant."""
    from foundry_coordinator.owner_acts import person as certain
    r = _row(svc, name)
    return any(not r[k + "_person"] and r[k + "_by"] not in ("anonymous", UNKNOWN) and not r[k + "_by"].startswith("user:")
               and (r[k + "_by"].startswith(PROGRAM) or not certain({"name": r[k + "_by"], "way": "key"}))
               for k in ("secret", "rest")) if r else False


def way_in(svc) -> str:
    """How somebody here gets a sign-in that counts: by one that counts already, or by the command alone."""
    from .owner_acts import key_is_persons
    from .usage_stop import COMMAND
    cfg = svc.config_store.config
    some = any("admin" in (c.scopes or []) and not key_is_persons(svc, c, False) for c in cfg.clients or []) or \
        cfg.users_auth.enabled and any(user_by_person(svc, u["name"], u) for u in svc.db.query(
            "SELECT name, role, pw_hash FROM users WHERE role='admin' AND enabled=1 AND COALESCE(pw_hash,'') != ''"))
    return ("An admin whose own sign-in counts makes a new key or sets a new password (Access -> Clients & Keys, Users)" if some
            else f"Run on the router's own machine: {COMMAND} --new-key, and make a new key or set a new password on this "
                 "page in the ten minutes after it")


def read(con) -> dict:
    """The notes in a database that goes (access_kept.read), {name: row}."""
    return {r["name"]: {k: r[k] for k in r.keys()} for r in con.execute("SELECT * FROM key_makers")}


def keep(svc, rows) -> None:
    """After a restore: what the running router had noted of a key or an account that looks the same stays."""
    for name, looks in _there(svc).items():
        r = (rows or {}).get(name) or {}
        if (r.get("secret"), r.get("rest")) == looks:
            _put(svc, name, looks, r["secret_person"], r["secret_by"], r["rest_person"], r["rest_by"])


def _sender(svc, old: list, name_was: str = "", was: dict = None) -> tuple:
    """(is it a person who sends this request, by name). `old`: the keys before it; `was`: the account `name_was`
    before it."""
    from . import client_auth
    from .owner_acts import key_is_persons
    from .usage_stop import BY_TOOL
    c = client_auth.current()
    name = str(c.get("client_id") or "anonymous")
    if BY_TOOL.get() or c.get("internal") or c.get("full_admin_chat"):
        return False, f"{PROGRAM} ({name})"
    user = str(c.get("user") or "") if c.get("via_cookie") else ""
    if svc.usage_guard.keys_open():
        return True, name
    if user and not user.startswith("key:"):
        return user_by_person(svc, user, was if user == name_was else None), _from(svc, "user:" + user, name)
    typed = re.search(r"'(.+)'$", str(c.get("owner_proof") or ""))        # the admin key, typed again for this step
    name = typed[1] if typed else name
    key = next((k for k in old if k.name == name.removeprefix("key:")), None)
    return key is not None and not key_is_persons(svc, key), _from(svc, key.name if key else "", name)


def _from(svc, row: str, name: str) -> str:
    """The sender's name, or that it is a program when one stands at the beginning of its own makers."""
    return f"{PROGRAM} ({name})" if row and by_program(svc, row) else name


def saved(svc) -> None:
    """config_store.on_saved, whichever page, tool, restore or import changed a key. Only a key that differs from the
    settings before this save gets its maker; one that is there without a note is nobody's."""
    db, store = svc.db, svc.config_store
    now = {c.name: c for c in store.config.clients or []}
    old = {c.name: c for c in getattr(getattr(store, "before_save", None), "clients", None) or []}
    have = {r["name"] for r in db.query("SELECT name FROM key_makers WHERE name NOT LIKE 'user:%'")}
    for name in have - set(now):
        db.execute("DELETE FROM key_makers WHERE name=?", (name,))
    sender = None
    for name, c in now.items():
        was, looks = key_looks(old[name]) if name in old else None, key_looks(c)
        if was == looks:
            if name not in have:
                _put(svc, name, looks, False, UNKNOWN, False, UNKNOWN)
            continue
        sender = sender or _sender(svc, list(old.values()))
        twin = next((k.name for k in old.values() if k.name != name and key_looks(k)[0] == looks[0]), "")
        if (was is None or was[0] != looks[0]) and twin:         # the same secret under another name: nobody set it anew
            r = _row(svc, twin)
            _put(svc, name, looks, bool(r.get("secret_person")), r.get("secret_by") or UNKNOWN, *sender)
        else:
            _changed(svc, name, was, looks, *sender)


def user_saved(svc, name: str, before: dict = None) -> None:
    """users.py, after an account was made, changed or deleted. `before`: its row until then."""
    u, row = svc.db.query_one("SELECT name, role, pw_hash FROM users WHERE name=?", (name,)), "user:" + name
    if not u:
        svc.db.execute("DELETE FROM key_makers WHERE name=?", (row,))
        for was, now in ((row, "user:"), (f"{PROGRAM} ({row})", PROGRAM)):
            svc.db.execute("UPDATE key_makers SET secret_by=? WHERE secret_by=?", (now, was))
            svc.db.execute("UPDATE key_makers SET rest_by=? WHERE rest_by=?", (now, was))
    elif not before or user_looks(before) != user_looks(u):
        _changed(svc, row, user_looks(before) if before else None, user_looks(u),
                 *_sender(svc, list(svc.config_store.config.clients or []), name, before))
