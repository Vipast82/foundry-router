"""What a user may reach (v0.181.426).

While users are on, a user who is not an admin reaches only what an admin gave: connection by
connection and model by model, and the user's own personal connection. `gate()` answers for the
call that is running now, and agent_guard.closed_now, a persona's list, the model lists, pictures
and the router's own model all ask it.

- **Whose call.** A user's key: that user. A bound session of a project that belongs to such a
  user, whatever key carries it: that user. No key while users are on: nobody. Everything else,
  the router's own work included: the admins. The owner is read at each call, so a project that
  changes hands counts from its running sessions' next call.
- **A grant** is a row of Access -> Agent assignments for the user: in a group made by hand, or in
  a connection's own group, which is not stored: its name is `conn.` and the account's key
  (claude_accounts.key_of: address and profile), with the connection's name beside it. A new
  connection at the same address under another name is not given with it.
- **A personal connection** (`belongs_to`) is open to that person alone. Ownership is kept per
  account in `account_owners`, so a rename, a second connection to the account and an older
  version of the settings leave it personal.
- **A subscription** is given to nobody but the person it belongs to.
- What cannot be read is closed.
"""

from __future__ import annotations

import contextvars
import re
import threading
import time
from types import SimpleNamespace
from typing import Any, Optional

from .claude_accounts import key_of

CONN = "conn."
GONE = "!"                       # the owner of an account whose user was deleted: nobody
SUBSCRIPTION = ("This router gives a subscription only to the person it belongs to. To share, use a "
                "local model, or a pay-per-call connection with a dollar limit.")
SCHEMA = """CREATE TABLE IF NOT EXISTS account_owners (
    account TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
    set_ts REAL NOT NULL, set_by TEXT NOT NULL DEFAULT '')"""
_TTL = 5.0
_LOCK = threading.Lock()
_OWN: dict = {"svc": None, "ts": 0.0, "rows": None, "same": {}}
# the project a coordinator asks about, for an answer that is not a session's own call
_ASKED: contextvars.ContextVar = contextvars.ContextVar("foundry_access_asked", default="")


# ------------------------------------------------------------------ whose connection it is

def _ensure(db) -> None:
    if not getattr(db, "_account_owners_ready", False):
        db.execute(SCHEMA)
        try:
            db._account_owners_ready = True
        except AttributeError:
            pass


def clear_cache() -> None:
    with _LOCK:
        _OWN.update(ts=0.0)


def account_owners(svc) -> Optional[dict]:
    """{account: owner}, read at most every 5 seconds. None = it could never be read; a read that
    fails later keeps what was read before."""
    now = time.monotonic()
    with _LOCK:
        if _OWN["svc"] is svc and _OWN["ts"] and now - _OWN["ts"] < _TTL:
            return _OWN["rows"]
        old = _OWN["rows"] if _OWN["svc"] is svc else None
    try:
        _ensure(svc.db)
        rows = {r["account"]: r["owner"] for r in svc.db.query("SELECT account, owner FROM account_owners")}
    except Exception:                                            # noqa: BLE001
        return old
    try:                                   # one Claude account can be there under two profiles
        same = {h: str(r.get("same") or r.get("id") or h)
                for h, r in svc.usage_guard._acct_rows().items()}
    except Exception:                                            # noqa: BLE001 (no usage guard)
        same = {}
    with _LOCK:
        _OWN.update(svc=svc, ts=now, rows=rows, same=same)
    return rows


def belongs(svc, b: Any) -> str:
    """The user this connection belongs to ("" = the admins'; GONE = nobody any more, or it is not
    clear). The settings and the kept owner must say the same person."""
    from .connections import is_plan
    said = str(getattr(b, "belongs_to", "") or "")
    rows = account_owners(svc)
    if rows is None:
        return said or (GONE if is_plan(b) else "")
    key, same = key_of(b), _OWN["same"]
    kept = {rows[key]} if key in rows else {
        o for k, o in rows.items() if same.get(k) and same.get(k) == same.get(key)}
    who = kept | ({said} - {""})
    return "" if not who else next(iter(who)) if len(who) == 1 else GONE


def note_owners(svc, cfg, by: str = "") -> None:
    """Keep every `belongs_to` of the settings per account (each save, and at the start)."""
    from .connections import is_plan
    # (an address with an API key is no account: another key there is somebody else's)
    bs = [b for b in cfg.backend_pool.internal.backends if b.belongs_to and is_plan(b)]
    if not bs:
        return
    _ensure(svc.db)
    for b in bs:
        svc.db.execute("INSERT OR IGNORE INTO account_owners (account, owner, name, set_ts, set_by) "
                       "VALUES (?,?,?,?,?)", (key_of(b), b.belongs_to, b.name, time.time(), by[:80]))
    clear_cache()


def same_account(svc, b: Any) -> set:
    """The keys this connection's account is known by."""
    clear_cache()
    rows, key, same = account_owners(svc), key_of(b), _OWN["same"]
    if rows is None:
        raise RuntimeError("whose connections there are could not be read")
    return {key} | {k for k in {*rows, *same} if same.get(k) and same.get(k) == same.get(key)}


def set_belongs(svc, b: Any, user: str, by: str = "") -> None:
    """The admin's word on Access: this account belongs to `user` ("" = to the admins)."""
    for key in same_account(svc, b):
        if user:
            svc.db.execute("INSERT OR REPLACE INTO account_owners (account, owner, name, set_ts, set_by) "
                           "VALUES (?,?,?,?,?)", (key, user, b.name, time.time(), by[:80]))
        else:
            svc.db.execute("DELETE FROM account_owners WHERE account=?", (key,))
    clear_cache()
    from .access_kept import sync
    sync(svc)


def saved(svc):
    """config_store.on_saved"""
    def cb(_before: dict, _after: dict) -> None:
        note_owners(svc, svc.config_store.config, "settings")
    return cb


def user_gone(db, user: str) -> int:
    """A deleted user's accounts are closed to everybody, also to a new user of that name."""
    _ensure(db)
    n = int(db.execute_count("UPDATE account_owners SET owner=? WHERE owner=?", (GONE, user)) or 0)
    clear_cache()
    return n


# ------------------------------------------------------------------ whose call it is

def ask_for(project: str) -> None:
    """The rest of this request is about that project's work: answer as for its sessions."""
    _ASKED.set(str(project or ""))


def caller(svc) -> tuple[str, str]:
    """(kind, name) of the running call: ("off", ""), ("user", name), ("nobody", ""),
    ("unread", "") or ("admin", the person's name or "")."""
    from . import agent_guard, client_auth
    from .owners import live_owner, nonadmin_user, owner_of, users_on
    cur, on = client_auth.current(), True
    try:
        on = users_on(svc)
        u = agent_guard.current_user() if on else ""
        if u is None:
            return ("nobody" if cur.get("client_id", "anonymous") == "anonymous" else "unread"), ""
        if u:
            return "user", u
        who = ""
        for p in {agent_guard.current_project(), str(cur.get("project_id") or ""), _ASKED.get()} - {""}:
            who = owner_of(svc, p)
            if on and nonadmin_user(svc, who):
                return "user", who
        if not who:
            who = str(cur.get("user") or "")
        if not who:
            c = next((c for c in svc.config_store.config.clients or []
                      if c.name == cur.get("client_id")), None)
            who = live_owner(svc, getattr(c, "owner", "")) if c is not None and c.owner else ""
        return ("admin" if on else "off"), who
    except Exception:                                            # noqa: BLE001
        return ("unread" if on else "off"), ""


# ------------------------------------------------------------------ what was given

def group_of(b: Any) -> str:
    """The name of a connection's own group."""
    return CONN + key_of(b)


def fits(models, model: str) -> bool:
    """Is `model` in a grant's list? Empty = every model; a name without its tag counts too."""
    from .connections import same_name
    return not models or not model or same_name(model) in {same_name(m) for m in models}


def follow_renames(before: dict, raw: dict) -> None:
    """Each save: a connection saved under a new name keeps what was given on it. One that is gone gives
    nothing, however many others there are at its address."""
    def conns(doc):
        inner = ((doc.get("backend_pool") or {}).get("internal") or {}) if isinstance(doc, dict) else {}
        return {str(b.get("name")): b for b in inner.get("backends") or [] if isinstance(b, dict)}
    was, now = conns(before), conns(raw)
    same = lambda a, b: all(a.get(k) == b.get(k) for k in ("url", "type", "api_key", "meridian_profile", "usage_profile"))    # noqa: E731
    to = {}
    for gone in was.keys() - now.keys():
        new = [n for n in now.keys() - was.keys() if same(was[gone], now[n])]
        if len(new) == 1 and sum(same(was[g], was[gone]) for g in was.keys() - now.keys()) == 1:
            to[gone] = new[0]
    for a in ((raw.get("agent_leases") or {}).get("assignments") or []) if to else []:
        if isinstance(a, dict) and a.get("connection") in to:
            a["connection"] = to[a["connection"]]


def not_personal(old, new) -> str:
    """Why these settings may not be saved ("" = they may): only a subscription belongs to one user."""
    from .connections import is_plan
    had = {(b.name, b.belongs_to) for b in old.backend_pool.internal.backends}
    for b in new.backend_pool.internal.backends:
        if b.belongs_to and not is_plan(b) and (b.name, b.belongs_to) not in had:
            return (f"{b.name} is no subscription: only a subscription can belong to one user. "
                    "Give it with limits under Access → Users instead")
    return ""


def user_rows(c, backends: list, b: Any, user: str) -> list:
    """The user's rows that name this connection: [(row, "own" | the group made by hand)]."""
    key, out = group_of(b), []
    for a in c.assignments:
        if a.user != user:
            continue
        if a.group == key and a.connection == b.name:            # (a rename rewrites it: follow_renames)
            out.append((a, "own"))
        elif any(g.name == a.group and b.name in (g.backends or []) for g in c.groups):
            out.append((a, a.group))
    return out


def money_limit(a: Any) -> bool:
    return a.max_usd_day is not None or a.max_usd_month is not None


def _project_open(c, b: Any, user: str, project: str, mine) -> bool:
    """Do the rows of the user's projects open this connection where the user has no row? A bound
    session: its own project's; else any project of the user's."""
    for g in c.groups:
        if b.name not in (g.backends or []) or any(
                a.user == user and a.group == g.name for a in c.assignments):
            continue
        for a in c.assignments:
            if a.group == g.name and a.project and not a.share and int(a.count) > 0 and (
                    a.project == project if project else a.project in mine):
                return True
    return False


def _project_shut(c, b: Any, project: str, row_group: str) -> bool:
    """A row of 0 for the project itself closes the group for its sessions."""
    return any(a.project == project and a.group == row_group and int(a.count) <= 0
               for a in c.assignments) if project else False


def given(svc, b: Any, model: str, user: str, project: str = "") -> str:
    """Why `user` may not use this model there ("" = they may), in words for an admin."""
    who = belongs(svc, b)
    if who:
        return "" if who == user else "it belongs to somebody else"
    say = _rows_say(svc.config_store.config, b, model, user, project)
    if not say and model:
        from .connections import billed
        from .user_limits import priced
        if billed(b, model) and not priced(svc, b, model):
            return "it is paid per call and its price is not known, so no dollar limit can hold"
    return say


def _rows_say(cfg, b: Any, model: str, user: str, project: str = "") -> str:
    """`given`, from the settings alone."""
    from .connections import billed, is_plan
    c, paid = cfg.agent_leases, billed(b, model)
    if is_plan(b):
        return SUBSCRIPTION
    rows = [(a, g) for a, g in user_rows(c, cfg.backend_pool.internal.backends, b, user)
            if int(a.count) > 0 and not _project_shut(c, b, project, g)]
    if paid and rows and not any(money_limit(a) for a, _g in rows):
        return "it is paid per call, and no dollar limit is set for this user"
    rows = [(a, g) for a, g in rows if not paid or money_limit(a)]
    if any(fits(a.models, model) for a, _g in rows):
        return ""
    if rows:
        return "this model is not among the ones given to this user"
    if not paid:
        from .agent_guard import _projects_of
        if _project_open(c, b, user, project, () if project else set(_projects_of(user))):
            return ""
    return "it was not given to this user"


class Gate:
    """What the running call may reach. `why(b, model)`: "" = open."""

    def __init__(self, svc, kind: str, name: str, project: str, leased: set):
        self.svc, self.kind, self.name, self.project, self.leased = svc, kind, name, project, leased
        self._seen: dict = {}

    @property
    def held(self) -> bool:
        """A caller that has only what was given (a user, nobody, or one that is not clear)."""
        return self.kind in ("user", "nobody", "unread")

    def why(self, b: Any, model: str = "") -> str:
        hit = (getattr(b, "name", ""), model)
        if hit not in self._seen:
            try:
                self._seen[hit] = self._why(b, model)
            except Exception:                                    # noqa: BLE001
                self._seen[hit] = "what this caller may use could not be read"
        return self._seen[hit]

    def _why(self, b: Any, model: str) -> str:
        from .connections import billed, is_plan
        if self.kind == "unread":
            return "the owner of this key or project could not be read"
        if self.held and getattr(self.svc, "access_unsure", False):
            return "what was given before the restore could not be compared: start the router again"
        if b.name in self.leased:
            return "it is not in this caller's agent assignments"
        if self.kind == "user":
            return given(self.svc, b, model, self.name, self.project)
        who = belongs(self.svc, b)
        if who and who != self.name:
            return "it belongs to one user"
        if self.kind == "nobody" and (is_plan(b) or billed(b, model)):
            return "a call without a key uses local models only"
        return ""

    def shut(self, model: str = "") -> set:
        """The connections that are closed for this model (without one: for every model)."""
        there = {b.name: b for b in self.svc.config_store.config.backend_pool.internal.backends}
        for s in list((getattr(self.svc.pool, "backends", None) or {}).values()):
            there.setdefault(s.config.name, s.config)            # (one proxy for everything)
        return {n for n, b in there.items() if self.why(b, model)} | self.leased


def gate() -> Optional[Gate]:
    """The gate of the running call, None = nothing is closed for it."""
    from . import agent_guard as AG
    svc = AG._SVC
    if svc is None:
        return None
    try:
        cfg = svc.config_store.config
        backends = cfg.backend_pool.internal.backends
    except Exception:                                            # noqa: BLE001
        return None
    kind, name = caller(svc)
    leased = AG.leased_closed() if kind in ("off", "admin") else set()
    if kind == "nobody":                   # never one of an agent assignment group (v0.181.371)
        leased = {b for g in cfg.agent_leases.groups for b in g.backends}
    if kind in ("off", "admin") and not leased and not any(belongs(svc, b) for b in backends):
        return None
    project = ""
    if kind == "user":
        from . import client_auth
        project = AG.current_project() or str(client_auth.current().get("project_id") or "")
    return Gate(svc, kind, name, project, leased)


def held() -> bool:
    """Has the running call only what was given to it (a user's, or one without a key)?"""
    g = gate()
    return bool(g and g.held)


def brain_shut(svc, cfg) -> str:
    """Why the running call may not use the router's own model (agent_brain, which has an address
    of its own beside the list), "" = it may."""
    g = gate()
    if g is None:
        return ""
    from .usage_stop import usage_root
    root = usage_root(cfg.endpoint).lower()
    known = [b for b in svc.config_store.config.backend_pool.internal.backends
             if usage_root(b.url).lower() == root]
    if not known:
        return "the router's own model was not given to this caller" if g.held else ""
    say = next((w for w in (g.why(b, cfg.model) for b in known) if w), "")
    if say or g.kind != "user":
        return say
    from .user_limits import rows_of, WINDOWS       # its calls are not on the ledger, so no limit could hold
    try:
        limited = any(getattr(a, k) is not None for b in known 
                      for a, _g, _c in rows_of(svc, g.name, key_of(b)) for k, _w in WINDOWS)
    except Exception:                                            # noqa: BLE001
        limited = True
    if limited:
        return "the router's own model is not counted, and this caller has a limit on its connection"
    return ""


def persona_routes(svc, persona: Any, g: Gate):
    """(connection, model, why it is closed or "") for every model that may answer this persona."""
    from .connections import same_name
    from .facade.ollama_api import _jl_list, is_strict
    pinned = str((persona or {}).get("backend") or "").strip()
    allow = [str(m) for m in _jl_list((persona or {}).get("model_allowlist"))]
    base = {same_name(m).split(":")[0] for m in allow}
    for s in (getattr(svc.pool, "backends", None) or {}).values():
        if pinned and s.config.name != pinned:
            continue
        for m in sorted({*s.models, *(s.config.models or [])}):
            if not allow and not is_strict(persona) or same_name(m).split(":")[0] in base:
                yield s.config, m, g.why(s.config, m)


def persona_open(svc, persona: Any, g: Optional[Gate] = None) -> bool:
    """Can at least one model of this persona answer the running call?"""
    g = gate() if g is None else g
    if g is None or not g.held:
        return True
    try:
        return any(not why for _b, _m, why in persona_routes(svc, persona, g))
    except Exception:                                            # noqa: BLE001
        return False


def plain_body(body: Any) -> Any:
    """`plain` for every text of an answer."""
    if isinstance(body, dict):
        return {k: plain_body(v) for k, v in body.items()}
    if isinstance(body, (list, tuple)):
        return [plain_body(v) for v in body]
    return plain(body) if isinstance(body, str) else body


def plain(text: str) -> str:
    """A refusal for a caller that has only what was given: without a connection's name or
    address, and without another account."""
    g = gate()
    if g is None or not g.held:
        return text
    out = str(text)
    for b in sorted(g.svc.config_store.config.backend_pool.internal.backends,
                    key=lambda b: -len(b.name)):
        if belongs(g.svc, b) == g.name and g.name:
            continue
        for word in (str(b.url or ""), re.sub(r"^\w+://|/.*$", "", str(b.url or "")), b.name):
            if word:
                out = re.sub(rf"(?<![\w.-]){re.escape(word)}(?![\w-])", "a connection", out)
    return out


def refusal(name: str) -> str:
    """What a held caller reads when nothing that was given can serve `name`."""
    g = gate()
    if g is None or not g.held:
        return ""
    if g.kind == "nobody":
        return (f"{name} is not served to a call without a key: give this program a client key "
                "(Access → Clients & Keys)")
    if g.kind == "unread":
        return f"{name} is not served: this key's owner could not be read. Try again in a moment"
    return f"nothing that was given to {g.name} can serve {name}: an admin gives it (Access → Users)"


# ------------------------------------------------------------------ what closes, said before and once after

WITHOUT_KEY = ("While users are on, a call without a key is answered only for the personas named under "
               "\"Without a key\", by local models only, and by none of a group made under Agent "
               "assignments. Give the program a key of its own for anything else.")


def _as(svc, user: str) -> Gate:
    return Gate(svc, "user", user, "", set())


def people(svc) -> list[dict]:
    """The users who have only what was given: [{name, enabled}]."""
    from . import users as U
    U.store_svc(svc)
    return [{"name": r["name"], "enabled": bool(r["enabled"])} for r in svc.db.query(
        "SELECT name, role, enabled FROM users ORDER BY name") if not (r["role"] == "admin" and r["enabled"])]


def _in_use(svc) -> list:
    return [b for b in svc.config_store.config.backend_pool.internal.backends if b.enabled]


def loses(svc) -> list[dict]:
    """What each user's keys and projects could reach until .426 and reach no longer:
    [{user, keys, projects, closed: [{connection, why}]}]."""
    from .agent_guard import user_closed
    from .owners import projects_of
    cfg, out = svc.config_store.config, []
    for p in people(svc):
        u = p["name"]
        keys = [c.name for c in cfg.clients or [] if c.owner == u and c.enabled]
        mine = projects_of(svc, u)
        if not p["enabled"] or not (keys or mine):
            continue
        g, was = _as(svc, u), user_closed(cfg, u)
        shut = [{"connection": b.name, "why": w} for b in _in_use(svc)
                if b.name not in was and (w := g.why(b))]
        if shut:
            out.append({"user": u, "keys": keys, "projects": mine, "closed": shut})
    return out


def ownerless(svc) -> list[str]:
    """The keys nobody was given: while users are on they may use everything the admins may."""
    from .owners import _users
    live = _users(svc)
    return [c.name for c in svc.config_store.config.clients or [] if c.enabled and c.owner not in live]


NOTED = "user_access:noted"


def note_update(svc) -> bool:
    """Once, at the first start with this version while users are on: what a user's keys and
    projects no longer reach goes into the Inbox."""
    from .owners import users_on
    if not users_on(svc) or svc.db.kv_get(NOTED):
        return False
    lost = loses(svc)
    if lost:
        svc.control.raise_alert(
            "user_access:update", "access", "warning",
            "Some users reach fewer connections since this version",
            "While users are on, a user reaches only what an admin gave. " + " ".join(
                f"{x['user']} no longer reaches: " + "; ".join(
                    f"{c['connection']} ({c['why'].rstrip('.')})" for c in x["closed"]) + "." for x in lost)
            + " Give what they should have under Access → Users.", {})
    svc.db.kv_set(NOTED, str(time.time()))
    return bool(lost)


def start(svc) -> None:
    """Once at the router's start."""
    import logging
    for f in (lambda: note_owners(svc, svc.config_store.config, "start"), lambda: note_update(svc)):
        try:
            f()
        except Exception:                                        # noqa: BLE001
            logging.getLogger("foundry.access").exception("noting what users may use failed")


# ------------------------------------------------------------------ raises need the owner

_LIMITS = ("max_calls_day", "max_tokens_day", "max_usd_day", "max_usd_month")


def needs_admin(svc, what: str) -> Optional[tuple]:
    """(text, code) when this request may not do it: while users are on it gives somebody what the
    admins have, and that needs an admin who signed in."""
    from .owners import users_on
    from .usage_stop import the_owner, who_may
    if not users_on(svc) or the_owner():
        return None
    who = who_may(svc.config_store.config)
    return f"{what}: {who['need']}", who["code"]


def out_of_a_user(svc, was: str, now: str) -> bool:
    """Does something of a user become an admin's or nobody's (then it has what the admins have)?"""
    from .owners import nonadmin_user
    return nonadmin_user(svc, was) and not nonadmin_user(svc, now)


def _users_project(project: str) -> str:
    """The user (no admin) a project belongs to, "" = none; "?" = it could not be read."""
    from . import agent_guard as AG
    from .owners import nonadmin_user, owner_of
    try:
        who = owner_of(AG._SVC, project) if AG._SVC is not None else ""
        return who if who and nonadmin_user(AG._SVC, who) else ""
    except Exception:                                            # noqa: BLE001
        return "?"


def _more_agents(x, y) -> bool:
    """Does row `x` give more agents than `y` at any use of the account?"""
    def at(a, pct):
        low = a.low_count is not None and a.low_over_pct is not None and pct >= a.low_over_pct
        return int(a.low_count) if low else int(a.count)
    return any(at(x, p) > at(y, p) for p in {0.0, x.low_over_pct or 0.0, y.low_over_pct or 0.0})


def _open_for(cfg, users: dict) -> set:
    """{(user, project or "", connection)} that the rows of these settings open. `users`:
    {name: their projects that have a row}. A user's own split of their agents says nothing here."""
    from . import agent_guard as AG
    from .connections import is_plan
    c = cfg.agent_leases
    c = c.model_copy(update={"assignments": [a for a in c.assignments if not a.share]})
    view = SimpleNamespace(agent_leases=c, backend_pool=cfg.backend_pool)
    out = set()
    for b in cfg.backend_pool.internal.backends:
        if b.belongs_to or is_plan(b):
            continue
        for user, projects in users.items():
            for p in ("", *projects):
                if user == "?" or AG._SVC is None:               # whose it is could not be read
                    say = "" if any(b.name in (g.backends or []) and any(
                        a.group == g.name and a.project == p and int(a.count) > 0 for a in c.assignments)
                        for g in c.groups) else "closed"
                else:
                    say = _rows_say(view, b, "", user, p)
                if not say:
                    out.add((user, p, b.name))
    return out


def raised(old, new) -> str:
    """What the new settings would give a user that the old ones do not ("" = nothing): what each
    row opens and each of its numbers, before and after."""
    if not old.users_auth.enabled:
        return ""
    a, b = old.agent_leases, new.agent_leases
    whose = {p: _users_project(p) for p in {x.project for x in [*a.assignments, *b.assignments]} if p}
    was = {(x.project, x.user, x.group): x for x in a.assignments}
    for x in b.assignments:
        if int(x.count) <= 0 or not x.user and (x.share or not whose.get(x.project)):
            continue
        y = was.get((x.project, x.user, x.group))
        if y is None or _more_agents(x, y) or x.connection != y.connection \
                or (y.models and (not x.models or set(x.models) - set(y.models))) \
                or any(getattr(y, k) is not None and (getattr(x, k) is None or getattr(x, k) > getattr(y, k))
                       for k in _LIMITS):
            return f"what {x.user or x.project} may use"
    users: dict = {}
    for x in [*a.assignments, *b.assignments]:
        who = x.user or whose.get(x.project) or ""
        if who:
            users.setdefault(who, set()).update({x.project} - {""})
    if users:
        for user, project, conn in sorted(_open_for(new, users) - _open_for(old, users)):
            return f"what {user if user != '?' else project} may use ({conn})"
    olds = {key_of(x): x.belongs_to for x in old.backend_pool.internal.backends}
    for x in new.backend_pool.internal.backends:
        if x.belongs_to and x.belongs_to != olds.get(key_of(x), ""):
            return f"whose connection {x.name} is"
    return ""
