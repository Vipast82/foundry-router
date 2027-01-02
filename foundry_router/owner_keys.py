"""Keys that open the chat with a project's watching Owner and nothing else (v0.181.434, owner_model.py).

They stand in a table of their own and not among the clients of config.yaml: an older router reads neither
the table nor these keys, so going back to it needs nothing done. There such a key is one it does not know.

Kept is what recognises a key (its hash, and its first and last characters for the list), never the key. An
admin makes them (Access -> Clients & Keys); while users are on each belongs to somebody, and reaches what that
person may see now. Every backup holds the table with the router's database.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import client_auth, client_keys

router = APIRouter()
A = "/admin/api/setup/owner-chat-keys"

PREFIX = client_keys.PREFIX + "ownerchat_"     # told from every other key without a look at the table
AS = "owner-chat/"                             # ... and its caller's name from every client's (no name has a /)
MAX = 100
DDL = """CREATE TABLE IF NOT EXISTS owner_chat_keys (
      name TEXT PRIMARY KEY, key_hash TEXT UNIQUE NOT NULL, key_hint TEXT, projects TEXT DEFAULT '[]',
      owner TEXT DEFAULT '', owner_since TEXT DEFAULT '', enabled INTEGER DEFAULT 1, note TEXT DEFAULT '',
      tokens_day INTEGER DEFAULT 0, created REAL, by_who TEXT DEFAULT '')"""
# what its answers used. Not read from the chat's rows: those go, and a failed answer's with the next try
DDL_USED = "CREATE TABLE IF NOT EXISTS owner_chat_key_used (name TEXT, ts REAL, tokens INTEGER)"
TOKENS_DAY, MOST = 200_000, 50_000_000         # of one key in 24 hours, as delivered; 0 = no limit


class KeyProblem(Exception):
    def __init__(self, text: str, status: int = 400):
        super().__init__(text)
        self.status = status


def _there(db) -> bool:
    return bool(db.query_one("SELECT 1 AS x FROM sqlite_master WHERE type='table' AND name='owner_chat_keys'"))


def rows(db) -> list:
    return [{**r, "projects": json.loads(r["projects"] or "[]")} for r in
            db.query("SELECT * FROM owner_chat_keys ORDER BY name")] if _there(db) else []


def _since(u: Optional[dict]) -> str:
    """A user who was deleted and made again under the same name is another one."""
    return str((u or {}).get("created_ts") or "")


def _user(db, name: str) -> Optional[dict]:
    return db.query_one("SELECT name, role, enabled, created_ts FROM users WHERE name=?", (name,))


# ------------------------------------------------------------------------------- a request with such a key

def ours(keys: list) -> bool:
    return any(k.startswith(PREFIX) for k in keys)


def find(svc, keys: list) -> tuple[Optional[dict], str]:
    """(the caller this key stands for, or None; why it may not be used now). `projects` is what it may
    talk about now: [] = every project."""
    for k in keys:
        if not k.startswith(PREFIX) or not _there(svc.db):
            continue
        r = svc.db.query_one("SELECT * FROM owner_chat_keys WHERE key_hash=? AND enabled=1",
                             (client_keys.hash_key(k),))
        if r:
            return _caller(svc, r)
    return None, ""


def _caller(svc, r: dict) -> tuple[dict, str]:
    from .owners import limit_to, projects_of, users_on
    mine, who, why = json.loads(r["projects"] or "[]"), "", ""
    if r["owner"]:
        u = _user(svc.db, r["owner"])
        if not u or _since(u) != r["owner_since"]:
            why = "this key's user is not there any more"
        elif not u["enabled"]:
            why = "this key's user is turned off"
        elif u["role"] != "admin":
            who = u["name"]
            if users_on(svc):
                mine = limit_to(mine, projects_of(svc, who))
            else:
                why = "this key belongs to a user: a user's keys work only while users are on"
    return {"client_id": AS + r["name"], "scopes": [client_auth.OWNER_CHAT], "personas": [], "projects": mine,
            "owner_user": who, "key_owner": r["owner"]}, why           # (owner_user: a user who is no admin)


# ------------------------------------------------------------------------------- what it used: the new input and
# the output of paid models. What came from a cache does not count, nor a local model

def used(db, name: str, now: float) -> int:
    if not _there(db):
        return 0
    return int(db.query_one("SELECT COALESCE(SUM(tokens),0) AS n FROM owner_chat_key_used WHERE name=? AND ts > ?",
                            (name, now - 86400))["n"])


def note_used(db, name: str, tokens: int, now: float) -> None:
    if tokens > 0 and _there(db):
        db.execute("DELETE FROM owner_chat_key_used WHERE ts <= ?", (now - 86400,))
        db.execute("INSERT INTO owner_chat_key_used (name, ts, tokens) VALUES (?,?,?)", (name, now, tokens))


# ------------------------------------------------------------------------------- the list

def _names(v) -> list:
    if not isinstance(v, list) or any(not isinstance(p, str) for p in v):
        raise KeyProblem("projects must be a list of names")
    return list(dict.fromkeys(p.strip() for p in v if p.strip()))


LIMIT = "The daily limit of this key is reached"


def limit_reached(db, name: str, now: float) -> str:
    """Why this key's messages go to no paid model now, and until when ("" = they do)."""
    r = db.query_one("SELECT tokens_day FROM owner_chat_keys WHERE name=?", (name,)) if _there(db) else None
    most = int(r["tokens_day"] or 0) if r else 0
    left = used(db, name, now) if most else 0
    if not most or left < most:
        return ""
    until = now
    for x in db.query("SELECT ts, tokens FROM owner_chat_key_used WHERE name=? AND ts > ? ORDER BY ts",
                      (name, now - 86400)):
        until, left = x["ts"] + 86400, left - x["tokens"]
        if left < most:
            break
    m = max(1, round((until - now) / 60))
    wait = f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"
    return (f"{LIMIT} ({most:,} tokens in 24 hours, for paid models). It starts again in about {wait} "
            + time.strftime("(%H:%M UTC)", time.gmtime(until))
            + ". An admin can change it under Access, Clients & Keys; the chat's page in Foundry has no such limit")


def _tokens(v) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MOST:
        raise KeyProblem(f"tokens in 24 hours: a whole number from 0 (no limit) to {MOST:,}")
    return v


def make(svc, name: str, projects, owner: str = "", note: str = "", by: str = "",
         tokens_day: Optional[int] = None) -> str:
    """Keeps a new key and returns it, this once."""
    from .owners import OwnerError, owner_ok_for_user, users_on
    from .ui.setup_routes import NAME_RE
    cfg, name = svc.config_store.config, str(name or "").strip()
    if not NAME_RE.match(name):
        raise KeyProblem("name: letters, digits and . _ : - (up to 40), starting with a letter or digit")
    # without a list of clients, or where unknown keys count as none, an older router would take it as a
    # call without a key
    if not cfg.clients:
        raise KeyProblem("make an admin key first (Add a client): while this router has no keys at all, an older "
                         "version would answer a key it does not know like a call without one", 409)
    if getattr(cfg.client_auth, "unknown_keys", "refuse") != "refuse":
        raise KeyProblem("set \"unknown keys\" to refuse first: now a key that is not known counts as a call "
                         "without one, and an older version does not know these keys", 409)
    try:
        owner = owner_ok_for_user(svc, str(owner or ""))
    except OwnerError as e:
        raise KeyProblem(str(e), e.status) from None
    if users_on(svc) and not owner:
        raise KeyProblem("whose key is this? Pick a user: while users are on every new key belongs to one")
    most = TOKENS_DAY if tokens_day is None else _tokens(tokens_day)
    projects, db = _names(projects or []), svc.db
    db.execute(DDL_USED)
    db.execute(DDL)
    if len(rows(db)) >= MAX:
        raise KeyProblem(f"there are {MAX} such keys already: delete one first", 409)
    key = PREFIX + client_keys.generate_key()[len(client_keys.PREFIX):]
    if not db.execute_count("INSERT OR IGNORE INTO owner_chat_keys (name, key_hash, key_hint, projects, owner, "
                            "owner_since, note, tokens_day, created, by_who) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (name, client_keys.hash_key(key), client_keys.hint(key), json.dumps(projects), owner,
                             _since(_user(db, owner)) if owner else "", str(note or "")[:200], most, time.time(), by)):
        raise KeyProblem(f"a key named {name!r} is there already", 409)
    db.execute("DELETE FROM owner_chat_key_used WHERE name=?", (name,))            # (an earlier key's of this name)
    db.log_event("info", "client_auth", f"key {name} for the chat with the Owner made by {by}")
    return key


def change(svc, name: str, new: dict) -> None:
    """{"enabled": bool and / or "tokens_day": number}."""
    if not new or set(new) - {"enabled", "tokens_day"} or not isinstance(new.get("enabled", True), bool):
        raise KeyProblem("only enabled (true or false) and tokens_day can be changed; the rest is set when a "
                         "key is made")
    f = {k: int(v) if k == "enabled" else _tokens(v) for k, v in new.items()}
    if not _there(svc.db) or not svc.db.execute_count(
            f"UPDATE owner_chat_keys SET {', '.join(k + '=?' for k in f)} WHERE name=?", (*f.values(), name)):
        raise KeyProblem(f"no key named {name!r}", 404)
    svc.db.log_event("info", "client_auth", f"key {name} for the chat with the Owner changed: "
                     + ", ".join(f"{k} {v}" for k, v in f.items()))


def delete(svc, name: str) -> None:
    if not _there(svc.db) or not svc.db.execute_count("DELETE FROM owner_chat_keys WHERE name=?", (name,)):
        raise KeyProblem(f"no key named {name!r}", 404)
    svc.db.log_event("info", "client_auth", f"key {name} for the chat with the Owner deleted")


# ------------------------------------------------------------------------------- who and what is gone

def user_gone(db, user: str) -> None:
    """Called when a user is deleted, and when a user of a name is made for the first time."""
    if _there(db):
        db.execute("DELETE FROM owner_chat_keys WHERE owner=?", (user,))


def project_gone(db, pid: str) -> None:
    """A key for this project alone goes with it: with an empty list it would be one for every project."""
    for r in rows(db):
        if pid in r["projects"]:
            left = [p for p in r["projects"] if p != pid]
            if left:
                db.execute("UPDATE owner_chat_keys SET projects=? WHERE name=?", (json.dumps(left), r["name"]))
            else:
                db.execute("DELETE FROM owner_chat_keys WHERE name=?", (r["name"],))


def names_project(db, pid: str) -> bool:
    return any(pid in r["projects"] for r in rows(db))


# ------------------------------------------------------------------------------- the page (admin: client_auth)

def _list(svc) -> dict:
    seen, now = client_keys.activity.snapshot()["seen"], svc.control.clock()
    return {"keys": [{"name": r["name"], "projects": r["projects"], "owner": r["owner"], "enabled": bool(r["enabled"]),
                      "note": r["note"], "created": r["created"], "by": r["by_who"], "key_hint": r["key_hint"],
                      "tokens_day": r["tokens_day"], "used": used(svc.db, r["name"], now),
                      "seen": seen.get(AS + r["name"])} for r in rows(svc.db)], "tokens_day": TOKENS_DAY}


def limited_to_personas(request: Request, cid: str) -> bool:
    """Is the key behind this caller limited to personas? `cid`: its name, or "key:<name>" of a page session that began
    with a key, which does not name that key's personas itself."""
    cur = client_auth.current()
    return bool(cur.get("client_id") == cid and cur.get("personas")) or any(
        c.personas for c in request.app.state.services.config_store.config.clients or []
        if c.name in (cid, cid.removeprefix("key:")))


def _not_allowed(request: Request) -> str:
    """Why the caller may not manage these keys ("" = it may). The rule is the one of the Owner's other settings
    (owner_watch_api._full): an admin, limited neither to projects nor to personas. A call without a key is refused too,
    also where the page asks for none."""
    from .chat_api import _admin_of
    from .control_api import _owner_limit
    from .control_center import ControlError
    cur = client_auth.current()
    cid = str(cur.get("client_id") or "anonymous")
    if cid == "anonymous":
        return "sign in as an admin, or use an admin's key: these keys open the chat with a project's Owner"
    s = {"client_id": cid, "scopes": cur.get("scopes"), "projects": cur.get("projects"),
         "role": "user" if cur.get("owner_user") else cur.get("role"), "user_session": bool(cur.get("via_cookie"))}
    try:
        admin = _admin_of(request, _owner_limit(request, s)) is not None
    except ControlError:
        admin = False
    if admin and not limited_to_personas(request, cid):
        return ""
    return "these keys are an admin's: sign in as an admin, or with an admin's key that is limited to nothing"


async def _do(request: Request, fn) -> JSONResponse:
    svc = request.app.state.services
    if why := await asyncio.to_thread(_not_allowed, request):
        return JSONResponse({"error": why}, status_code=403)
    try:
        body = await request.json() if request.method in ("POST", "PATCH") else {}
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "the body must be a JSON object"}, status_code=400)
    try:
        out = await asyncio.to_thread(fn, svc, body)
    except KeyProblem as e:
        return JSONResponse({"error": str(e)}, status_code=e.status)
    return JSONResponse({"ok": True, **(out or {})}, headers={"Cache-Control": "no-store"})


@router.get(A)
async def list_keys(request: Request):
    return await _do(request, lambda svc, b: _list(svc))


@router.post(A)
async def make_key(request: Request):
    """{name, projects?, owner?, note?, tokens_day?} -> the new key, shown this once."""
    by = str(client_auth.current().get("client_id") or "")
    return await _do(request, lambda svc, b: {"key": make(svc, b.get("name"), b.get("projects"), b.get("owner"),
                                                          b.get("note"), by, b.get("tokens_day"))})


@router.patch(A + "/{name}")
async def change_key(request: Request, name: str):
    """{enabled?: true|false, tokens_day?: number}"""
    return await _do(request, lambda svc, b: change(svc, name, b))


@router.delete(A + "/{name}")
async def delete_key(request: Request, name: str):
    return await _do(request, lambda svc, b: delete(svc, name))
