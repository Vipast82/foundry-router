"""What was given to each user, over a restore and a way back (v0.181.426).

- **In the file.** A version before .426 knows no grants and no personal connection. So config.yaml has a
  personal connection, and while users are on every key of a user who is no admin, as switched off, with
  `on_since_426` beside it. This version reads such a row as on (ConfigStore.load), and only the file
  has it that way.
- **Restore of an older backup** (backup.py), and the copy from before an update (update_copy.py): what
  stood in the files that go is noted in <data>/update/access.json. The next start of a version that knows
  it keeps the stricter of both: a personal connection stays personal, a user's rows are what both have
  with the lower number, and what users used in the last 35 days stays used. What could not be read is
  closed, and the Inbox says it.
"""

from __future__ import annotations

import copy
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("foundry.access")
MARK = "on_since_426"
NOTE = "access.json"
LIMITS = ("max_calls_day", "max_tokens_day", "max_usd_day", "max_usd_month")


# ------------------------------------------------------------------ the settings file

def _rows(raw: Any, kind: str) -> list:
    try:
        rows = raw["clients"] if kind == "clients" else raw["backend_pool"]["internal"]["backends"]
    except (KeyError, TypeError):
        return []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def from_file(raw: Any) -> dict:
    """Read the switched-off rows as this version means them. Returns {clients, backends}: their names."""
    out: dict = {"clients": set(), "backends": set()}
    for kind, names in out.items():
        for r in _rows(raw, kind):
            if r.pop(MARK, None) and r.get("enabled") is False:
                r.pop("enabled")                                 # (on is the default)
                names.add(str(r.get("name")))
    return out


def for_file(raw: dict, held: dict) -> dict:
    """`raw` as it is written down: what a version before .426 must not use is off there."""
    if not any(held.values()):
        return raw
    out = copy.deepcopy(raw)
    for kind, names in held.items():
        for r in _rows(out, kind):
            if str(r.get("name")) in names and r.get("enabled", True) is not False:
                r.update({"enabled": False, MARK: True})
    return out


def holder(svc) -> Callable:
    """config_store.held_for_old: which rows go off in the file, for these settings."""
    from .owners import nonadmin_user
    from .user_access import belongs

    def held(config) -> dict:
        return {"clients": {c.name for c in config.clients or [] if c.owner and nonadmin_user(svc, c.owner)}
                if config.users_auth.enabled else set(),
                "backends": {b.name for b in config.backend_pool.internal.backends if belongs(svc, b)}}
    return held


# ------------------------------------------------------------------ what stood in the files that go

def _config(file: Path):
    import yaml
    from .config import AppConfig, _expand_env, migrate_raw, only_known
    raw = only_known(yaml.safe_load(file.read_text(encoding="utf-8")) or {})
    held = from_file(raw)
    return AppConfig.model_validate(_expand_env(migrate_raw(raw)[0])), held


def read(db_file: Path, config_file: Path) -> Optional[dict]:
    """None = there was nothing before (a new router)."""
    from .claude_accounts import key_of
    from .user_limits import KEEP_S
    db_file, config_file = Path(db_file), Path(config_file)
    if not db_file.exists() and not config_file.exists():
        return None
    out: dict = {"ts": time.time(), "unread": []}
    try:
        cfg, held = _config(config_file)
        out.update(on=cfg.users_auth.enabled, leases=cfg.agent_leases.model_dump(),
                   keys=[[c.name, c.owner, (c.key_hash or "")[:16]] for c in cfg.clients or [] if c.owner],
                   owners=[[key_of(b), b.belongs_to or "!", b.name] for b in cfg.backend_pool.internal.backends
                           if b.belongs_to or b.name in held["backends"]])
    except Exception:                                            # noqa: BLE001
        out["unread"].append("settings")
    try:
        con = sqlite3.connect(db_file.absolute().as_uri() + "?mode=ro", uri=True)
        try:
            con.row_factory = sqlite3.Row
            there = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            got: dict = {"users": {}, "projects": {}, "used": []}
            if "users" in there:
                got["users"] = {r["name"]: bool(r["role"] == "admin" and r["enabled"])
                                for r in con.execute("SELECT name, role, enabled FROM users")}
                got["enabled"] = [r[0] for r in con.execute("SELECT name FROM users WHERE enabled=1")]
                got["first"] = _first(con)
            got["known"] = _known(con, there)
            if "project_owners" in there:
                got["projects"] = {r["project"]: r["owner"] for r in con.execute(
                    "SELECT project, owner FROM project_owners")}
            if "account_owners" in there:
                kept = {r["account"]: [r["account"], r["owner"], r["name"]] for r in con.execute(
                    "SELECT account, owner, name FROM account_owners")}
                got["owners"] = [*kept.values(), *(o for o in out.get("owners", []) if o[0] not in kept)]
            if "key_makers" in there:
                from .key_makers import read as makers
                got["makers"] = makers(con)
            cols = {r["name"] for r in con.execute("PRAGMA table_info(usage_events)")}
            if "conn" in cols:
                got["used"] = [{k: r[k] for k in r.keys() if k != "id"} for r in con.execute(
                    "SELECT * FROM usage_events WHERE ts > ? AND COALESCE(user,'') != '' AND status != 'denied'",
                    (time.time() - KEEP_S,))]
            out.update(got)
        finally:
            con.close()
    except sqlite3.Error:
        out["unread"].append("database")
    return out


def note(data: Path, was: Optional[dict]) -> None:
    """Kept on the disk until a start of a version that knows it has used it."""
    if was is None:
        return
    from .update_copy import _write
    folder = Path(data) / "update"
    if folder.is_symlink():
        folder.unlink()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write(folder / NOTE, json.dumps([*noted(data), was]))


def noted(data: Path) -> list:
    f = Path(data) / "update" / NOTE
    if not f.exists():
        return []
    try:
        v = json.loads(f.read_text(encoding="utf-8"))
        return [x for x in v if isinstance(x, dict)]
    except (OSError, ValueError, TypeError):
        return [{"unread": ["settings", "database"]}]


def off_in_file(config_file: Path, was: Optional[dict]) -> list[str]:
    """The copy from before an update comes back: a connection that became personal since is an ordinary
    one there. It is switched off. Returns the names."""
    import yaml
    from .claude_accounts import key_of
    accounts = {o[0] for o in (was or {}).get("owners") or []}
    if not accounts:
        return []
    cfg, _ = _config(config_file)
    names = {b.name for b in cfg.backend_pool.internal.backends if key_of(b) in accounts and b.enabled}
    raw = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
    new = for_file(raw, {"clients": set(), "backends": names})
    if new == raw:
        return []
    tmp = config_file.with_name(config_file.name + ".off")
    tmp.write_text(yaml.safe_dump(new, sort_keys=False, allow_unicode=True), encoding="utf-8")
    tmp.chmod(config_file.stat().st_mode & 0o777)
    tmp.replace(config_file)
    return sorted(names)


# ------------------------------------------------------------------ who was an admin then, and is none now

def _admins(rows: list, was: dict, keep: Any = ()) -> tuple[list, bool]:
    """(who comes back as an admin and is none now, whether the router needs one of them). `rows`: the
    users of the files that come back; `was`: what stands now. With users off now they are compared too,
    as long as there are any: they can be on in the backup."""
    if _no_users(was):
        return [], False
    now = was.get("users") or {}
    live = [r for r in rows if r["role"] == "admin" and r["enabled"]]
    again = sorted(r["name"] for r in live if not now.get(r["name"]) and r["name"] not in keep)
    left = [r for r in live if r["name"] not in again and r["pw_hash"]]
    return again, bool(again) and not left


def _no_users(was: dict) -> bool:
    return "database" in (was.get("unread") or []) or not (was.get("on", True) or was.get("users"))


def _shut(rows: list, was: dict, keep: Any = ()) -> list:
    """Who can sign in with the files that come back and is switched off or no user now."""
    if _no_users(was) or "enabled" not in was:
        return []
    again, needed = _admins(rows, was, keep)
    return sorted(r["name"] for r in rows if r["enabled"] and r["name"] not in was["enabled"] and r["name"] not in keep
                  and not (needed and r["name"] in again))


def _first(con) -> str:
    r = con.execute("SELECT name FROM users WHERE role='admin' AND enabled=1 ORDER BY created_ts, name LIMIT 1").fetchone()
    return r["name"] if r else ""


def _known(con, there) -> list:
    from foundry_automation import ROUTER_DOC
    return sorted({r[0] for t in ("automation_drafts", "automation_revisions", "project_owners") if t in there
                   for r in con.execute(f"SELECT DISTINCT project FROM {t}")} - {"", None, ROUTER_DOC})


# ------------------------------------------------------------------ whose a project was then, and is now

def _projects(then: dict, was: dict, keep: Any = ()) -> list[dict]:
    """[{project, then, now, to}]: the projects that would change hands with the backup, and whose each
    is after it ("" = the first admin's): today's owner's, or with `keep` the backup's."""
    if _no_users(was) or "known" not in was:
        return []
    mine = lambda x, p: "" if x["projects"].get(p, "") not in x["users"] or x["projects"][p] == x["first"] \
        else x["projects"][p]                                    # noqa: E731
    out = []
    for p in sorted({*then["known"], *was["known"]}):
        a, b = mine(then, p), mine(was, p)
        if p not in was["known"]:                                # only in the backup
            b = a if a in was["users"] else ""
            keep_it = False
        else:
            keep_it = p in keep
        if a != b:
            out.append({"project": p, "then": a, "now": b, "only": p not in was["known"],
                        "to": a if keep_it else b if b in then["users"] else ""})
    return out


def _then(con) -> dict:
    con.row_factory = sqlite3.Row
    there = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "users" not in there:
        return {"users": set(), "projects": {}, "first": "", "known": _known(con, there)}
    return {"users": {r[0] for r in con.execute("SELECT name FROM users")}, "first": _first(con), "known": _known(con, there),
            "projects": {r[0]: r[1] for r in con.execute("SELECT project, owner FROM project_owners")}
            if "project_owners" in there else {}}


def staged_projects(db_file: Path, was: Optional[dict], keep: Any = ()) -> list[dict]:
    """What a restore says before it is confirmed: the projects with another owner in the backup."""
    if not was:
        return []
    con = sqlite3.connect(Path(db_file).absolute().as_uri() + "?mode=ro", uri=True)
    try:
        return [{**x, "text": _project_text(x)} for x in _projects(_then(con), was, keep)]
    finally:
        con.close()


def _project_text(x: dict) -> str:
    who = lambda u: f"{u}'s" if u else "the first admin's"       # noqa: E731
    if x["only"]:
        return f"{x['project']} is only in this backup, and {x['then']} is no user now: it comes back as {who('')}."
    said = f"{x['project']} is {who(x['then'])} in this backup and {who(x['now'])} now: "
    if x["to"] == x["now"]:
        return said + f"it stays {who(x['now'])}."
    if x["to"] == x["then"]:
        return said + f"it goes back to {x['then'] or 'the first admin'}."
    return said + f"{x['now']} is not in the backup, so it becomes {who('')}."


def _keep_projects(svc, was: dict) -> list[str]:
    from . import owners as O
    O._ensure(svc.db)
    con = sqlite3.connect(Path(svc.db.path).absolute().as_uri() + "?mode=ro", uri=True)
    try:
        then = _then(con)
    finally:
        con.close()
    said = []
    for x in _projects(then, was, was.get("keep_projects") or ()):
        if x["to"] != x["then"]:
            why = _give(svc, x["project"], x["to"])
            said.append(_project_text(x).rstrip(".") + why)
    return said


def _give(svc, project: str, owner: str) -> str:
    from . import owners as O
    try:
        O.set_owner(svc, "project", project, owner, "restore")
        return ""
    except O.OwnerError as e:
        # a slot of it is signed in for somebody else, or this backup does not know the project: the owner
        # is written all the same
        if owner:
            svc.db.execute("INSERT OR REPLACE INTO project_owners (project, owner, set_ts, set_by) VALUES (?,?,?,?)",
                           (project, owner, time.time(), "restore"))
        else:
            svc.db.execute("DELETE FROM project_owners WHERE project=?", (project,))
        O.clear_cache()
        return " (look at its slots on Access → Machines)" if e.code == "signin" else ""


def _users_in(db_file: Path) -> list:
    con = sqlite3.connect(Path(db_file).absolute().as_uri() + "?mode=ro", uri=True)
    try:
        con.row_factory = sqlite3.Row
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone():
            return []
        return [dict(r) for r in con.execute("SELECT name, role, enabled, pw_hash FROM users")]
    finally:
        con.close()


def staged_admins(db_file: Path, was: Optional[dict], keep: Any = ()) -> dict:
    """What a restore says before it is confirmed: {names, kept, needed: without them nobody can sign in,
    shut: who comes back switched off}."""
    if not was:
        return {"names": [], "kept": [], "needed": False, "shut": []}
    rows = _users_in(db_file)
    every, _ = _admins(rows, was)
    names, needed = _admins(rows, was, keep)
    return {"names": names, "kept": sorted(set(every) - set(names)), "needed": needed, "shut": _shut(rows, was, keep)}


def admins_text(a: dict) -> str:
    who, shut = ", ".join(a["names"]), ", ".join(a.get("shut") or [])
    off = f"{shut} can sign in with this backup, and is switched off or no user now: comes back switched off." if shut else ""
    if not a["names"]:
        return off
    off = off and " " + off
    if a["needed"]:
        return (f"In this backup {who} can sign in as an admin, and is none now. Without them nobody could "
                "sign in as an admin, so they are admins again." + off)
    return f"In this backup {who} is an admin, and is none now: comes back as an ordinary user." + off


def users_back(db_file: Path, was: Optional[dict]) -> dict:
    """The copy from before an update comes back (update_copy.py): the same for its users. {users: no
    admins any more, admins: admins again, for nobody else could sign in, shut: switched off}."""
    if not was or not Path(db_file).exists():
        return {"users": [], "admins": [], "shut": []}
    a = staged_admins(db_file, was)
    out = {"users": [] if a["needed"] else a["names"], "admins": a["names"] if a["needed"] else [], "shut": a["shut"]}
    if not out["users"] and not out["shut"]:
        return out
    con = sqlite3.connect(db_file)
    try:
        with con:
            con.executemany("UPDATE users SET role='user' WHERE name=?", [(n,) for n in out["users"]])
            con.executemany("UPDATE users SET enabled=0 WHERE name=?", [(n,) for n in out["shut"]])
            for n in {*out["users"], *out["shut"]}:
                if con.execute("SELECT 1 FROM sqlite_master WHERE name='ui_sessions'").fetchone():
                    con.execute("DELETE FROM ui_sessions WHERE user=?", (n,))
    finally:
        con.close()
    return out


def _keep_roles(svc, was: dict) -> list[str]:
    from . import users as U
    st, rows = U.store_svc(svc), svc.db.query("SELECT name, role, enabled, pw_hash FROM users")
    keep, on = was.get("keep_admins") or (), bool(svc.config_store.config.users_auth.enabled)
    (again, needed), shut = _admins(rows, was, keep), _shut(rows, was, keep)
    was["shut"] = shut
    for n in [] if needed else again:
        st.save({"name": n, "role": "user"}, on)
    for n in shut:
        st.save({"name": n, "enabled": False}, on)
    return [*([f"{', '.join(again)} may sign in as an admin again: nobody else could"] if needed else
              [f"{n} was an admin in the backup and is an ordinary user, as before" for n in again]),
            *(f"{n} is switched off: switched off or no user before the restore" for n in shut)]


# ------------------------------------------------------------------ the stricter of both

def _tighter(a: dict, w: dict) -> Optional[dict]:
    """A user's row as both have it (None = one of them gives nothing)."""
    out = dict(a)
    if a.get("connection", "") != w.get("connection", ""):
        return None
    out["count"] = min(int(a.get("count") or 0), int(w.get("count") or 0))
    if a.get("low_count") is None and w.get("low_count") is not None:
        out.update(low_count=w["low_count"], low_over_pct=w["low_over_pct"])
    elif w.get("low_count") is not None:
        out.update(low_count=min(a["low_count"], w["low_count"]), low_over_pct=min(a["low_over_pct"], w["low_over_pct"]))
    if out.get("low_count") is not None:
        out["low_count"] = min(out["low_count"], out["count"])
    if a.get("models") and w.get("models"):
        out["models"] = [m for m in a["models"] if m in w["models"]]
        if not out["models"]:
            return None
    else:
        out["models"] = list(a.get("models") or w.get("models") or [])
    for k in LIMITS:
        both = [x[k] for x in (a, w) if x.get(k) is not None]
        out[k] = min(both) if both else None
    return out


def _keep_owners(svc, was: dict) -> list[str]:
    from .user_access import GONE, _ensure, clear_cache
    _ensure(svc.db)
    have = {r["account"]: r["owner"] for r in svc.db.query("SELECT account, owner FROM account_owners")}
    live = {r["name"] for r in svc.db.query("SELECT name FROM users")}
    out = []
    for account, owner, name in was.get("owners") or []:
        who = GONE if owner not in live or have.get(account, owner) != owner else owner
        if have.get(account) != who:
            svc.db.execute("INSERT OR REPLACE INTO account_owners (account, owner, name, set_ts, set_by) "
                           "VALUES (?,?,?,?,?)", (account, who, name, time.time(), "restore"))
            out.append(f"{name} belongs to {owner}, as before" if who != GONE else
                       f"{name} is closed to everybody until you say whose it is")
    clear_cache()
    return out


def _keep_used(svc, was: dict) -> int:
    from .user_limits import KEEP_S
    since = time.time() - KEEP_S
    have = {(r["ts"], r["request_id"], r["conn"]) for r in svc.db.query(
        "SELECT ts, request_id, conn FROM usage_events WHERE ts > ? AND COALESCE(user,'') != ''", (since,))}
    cols = {r["name"] for r in svc.db.query("PRAGMA table_info(usage_events)")} - {"id"}
    n = 0
    for r in was.get("used") or []:
        if float(r.get("ts") or 0) <= since or (r.get("ts"), r.get("request_id"), r.get("conn")) in have:
            continue
        r = {k: v for k, v in r.items() if k in cols}
        if r.get("status") == "reserved":                        # nobody ends it any more: it keeps its amounts
            r.update(status="error", settled_ts=r["ts"])
        svc.db.execute(f"INSERT INTO usage_events ({','.join(r)}) VALUES ({','.join('?' * len(r))})", tuple(r.values()))
        n += 1
    return n


def _keep_settings(svc, was: dict) -> list[str]:
    from .config import AgentLeasesConfig
    from .owners import nonadmin_user, owner_of
    from .user_access import raised
    cfg, said, off, back = svc.config_store.config, [], set(), {}
    blind = "settings" in was["unread"]
    users, projects = was.get("users") or {}, was.get("projects") or {}
    mine = lambda u: bool(u) and (nonadmin_user(svc, u) or users.get(u) is False)      # noqa: E731
    # keys that were a user's: they stay that user's, or are off
    keys = {(n, h): o for n, o, h in was.get("keys") or []}
    for c in cfg.clients or []:
        o = keys.get((c.name, (c.key_hash or "")[:16]))
        if was.get("on") and o and mine(o) and c.enabled:
            if not nonadmin_user(svc, o) or not cfg.users_auth.enabled:
                off.add(c.name)
            elif c.owner != o:
                back[c.name] = o
        elif c.enabled and c.owner in (was.get("shut") or []) and (c.name, (c.key_hash or "")[:16]) not in keys:
            off.add(c.name)                                      # there is no such key now
    said += [f"the key {n} is off: it was a user's" for n in sorted(off)]
    said += [f"the key {n} is {o}'s, as before" for n, o in sorted(back.items())]
    # what was given
    rows = [a.model_dump() for a in cfg.agent_leases.assignments]
    old = {(w["project"], w["user"], w["group"]): w for w in (was.get("leases") or {}).get("assignments") or []}
    whose = lambda p: projects.get(p) or owner_of(svc, p)        # noqa: E731
    new = rows
    if was.get("on") or cfg.users_auth.enabled:
        new = []
        for a in rows:
            if a["share"] or not mine(a["user"] or whose(a["project"])):
                new.append(a)
                continue
            w = None if blind else old.get((a["project"], a["user"], a["group"]))
            if w is not None and (a := _tighter(a, w)) is not None:
                new.append(a)
        if not blind:
            on = cfg.users_auth.model_copy(update={"enabled": True})
            a, b = (cfg.model_copy(update={"users_auth": on, "agent_leases": AgentLeasesConfig.model_validate(x)})
                    for x in (was.get("leases") or {}, {**cfg.agent_leases.model_dump(), "assignments": new}))
            if raised(a, b):                                     # a group made by hand has more in it than before
                new = [x for x in new if x["share"] or x["group"].startswith("conn.")
                       or not mine(x["user"] or whose(x["project"]))]
        for a in rows:
            if a not in new:
                n = next((x for x in new if (x["project"], x["user"], x["group"]) == (a["project"], a["user"], a["group"])), None)
                said.append(f"{a['user'] or a['project']}: {a['connection'] or a['group']} "
                            + ("with the lower numbers of before" if n else "is no longer given"))
    if not (off or back or new != rows):
        return said

    def mutate(raw):
        for r in _rows(raw, "clients"):
            if r.get("name") in off:
                r["enabled"] = False
            if r.get("name") in back:
                r["owner"] = back[r["name"]]
        if new != rows:
            raw.setdefault("agent_leases", {})["assignments"] = [
                {k: v for k, v in a.items() if v is not None and v is not False and v != "" and v != []} for a in new]
    svc.config_store.save(mutate)
    return said


def apply(svc, data: Path) -> list[str]:
    """At the start: the stricter of what stands now and of what was noted. Returns what it changed."""
    was, said = noted(data), []
    if not was:
        return said
    from . import users as U
    U.store_svc(svc)
    from .owner_orders import put_back
    put_back(svc)                                            # (the standing orders ask whether they still hold)
    for w in was:
        w.setdefault("unread", [])
        said += _keep_owners(svc, w)
        if not w.get("went_back"):                               # (what an admin changed since then stands)
            said += _keep_roles(svc, w)
            said += _keep_projects(svc, w)
        said += _keep_settings(svc, w)
        _keep_used(svc, w)
        from .key_makers import keep as keep_makers
        keep_makers(svc, w.get("makers"))
        if "settings" in w["unread"]:
            said.append("the settings from before could not be read: nothing is given to a user until you give it again")
        if "database" in w["unread"]:
            said.append("the database from before could not be read: what users had used counts from now on, "
                        "and who was an admin in the backup is one: look at Access → Users")
    (Path(data) / "update" / NOTE).unlink(missing_ok=True)
    if said:
        svc.control.raise_alert(
            f"user_access:kept:{int(time.time())}", "access", "warning", "What users may use, after the restore",
            "The stricter of both holds, of before and of the backup: " + "; ".join(said)[:900] +
            ". Look at Access → Users.", {})
    return said


def sync(svc) -> None:
    """Whose a key or a connection is changed outside the settings: the file says it too."""
    try:
        svc.config_store.hold_for_old()
    except Exception:                                            # noqa: BLE001
        log.exception("config.yaml was not written for an older version")
