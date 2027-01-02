"""Projects a coordinator's key does not list (Access -> Clients & Keys).

A coordinator's key made by hand with a list of projects keeps to that list (project_limits,
machines.workstation_projects). A list from before that may lack a project its PC runs. So the
first start of this release notes, one time, the projects such a key's coordinator reported last
that the router has sessions of with that key: they go on until an admin adds them to the list or
says that the list is right. Nothing that is reported or bound later is noted. A key that gets
another value, other scopes or another owner, is turned off or loses a project has nothing noted any
more, and a project that was on the list once is not noted again: `settle`, at every save. Why it
ended stays in `ended`, for the answer, the page and the alert.

`missing` compares the lists with what the coordinators report; `check` raises the alert.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time

log = logging.getLogger(__name__)
TABLE = """CREATE TABLE IF NOT EXISTS key_projects (
    client TEXT PRIMARY KEY, print TEXT NOT NULL DEFAULT '', listed TEXT NOT NULL DEFAULT '[]',
    noted TEXT NOT NULL DEFAULT '[]', confirmed TEXT NOT NULL DEFAULT '[]', ended TEXT NOT NULL DEFAULT '{}',
    ts REAL NOT NULL)"""
KIND = "key_projects"
AGAIN_S = 86400.0                # a dismissed alert comes back after a day
REPORT_S = 7 * 86400.0           # a coordinator that is silent for longer reports nothing


def _now() -> float:
    return time.time()


def _print(c) -> str:
    """What makes it the same key: its value, scopes and owner ("": its value cannot be told)."""
    from .machines import _key_value
    v = _key_value({"key": getattr(c, "key", None), "key_hash": c.key_hash})
    return v and ".".join(hashlib.sha256(json.dumps(x).encode()).hexdigest()
                          for x in (v, sorted(c.scopes), str(c.owner or "")))


PARTS = ("it got a new key", "its scopes were changed", "it got another owner")       # of _print


def _by_hand(svc, name: str = "") -> dict:
    """{name: client}: the coordinators' keys made by hand with a list of projects (or this one)."""
    from .machines import enrolled_workstation
    from .project_limits import owner_limited
    return {c.name: c for c in svc.config_store.config.clients or []
            if name in ("", c.name) and c.enabled and c.projects and "orchestration" in c.scopes
            and not enrolled_workstation(svc, c.name) and not owner_limited(svc, {"client_id": c.name})}


def _read(text):
    try:
        return json.loads(text or "null")
    except (TypeError, ValueError):
        return None


def _names(v) -> list:
    return [p for p in v if p and isinstance(p, str)] if isinstance(v, list) else []


def _reported(svc, name: str) -> list:
    out: set = set()
    for r in svc.db.query("SELECT detail FROM cc_sources WHERE kind='coordinator' AND client_id=? "
                          "AND last_seen >= ?", (name, _now() - REPORT_S)):
        d = _read(r["detail"])                   # (an unreadable one reports nothing)
        out |= {str(p)[:120] for p in _names(d.get("projects") if isinstance(d, dict) else None)}
    return sorted(out)[:50]


def _same(r: dict, c) -> bool:
    """Is it the key it was, with no project less on its list?"""
    had = _read(r["listed"])
    return bool(r["print"]) and r["print"] == _print(c) and isinstance(had, list) and set(_names(had)) <= set(c.projects)


def _row(svc, c) -> dict:
    """What is noted and confirmed for this key as it is now."""
    r = svc.db.query_one("SELECT * FROM key_projects WHERE client=?", (c.name,))
    if not r or not _same(r, c):
        return {"noted": [], "confirmed": []}
    return {k: [p for p in _names(_read(r[k])) if p not in c.projects] for k in ("noted", "confirmed")}


def _keep(svc, c, noted: list, confirmed: list, ended: dict | None = None) -> None:
    svc.db.execute("INSERT OR REPLACE INTO key_projects (client, print, listed, noted, confirmed, ended, ts) VALUES "
                   "(?,?,?,?,?,?,?)", (c.name, _print(c), json.dumps(list(c.projects)), json.dumps(noted),
                                       json.dumps(confirmed), json.dumps(ended or {}), _now()))


def _ended(r) -> dict:
    """{why, projects}: what this key went on with until it was changed ({} = nothing ended so)."""
    d = _read(r["ended"]) if r else None
    return {"why": str(d.get("why") or ""), "projects": _names(d.get("projects"))} if isinstance(d, dict) and d else {}


def _changed(r: dict, c) -> str:
    """What happened to the key since its row was written ("" = nothing that matters here)."""
    if not c.enabled:
        return "it was turned off"
    for old, new, why in zip(r["print"].split("."), _print(c).split("."), PARTS):
        if old != new:
            return why
    return "" if _same(r, c) else "a project was taken off its list"


def settle(svc) -> None:
    """After every save of the clients, so nothing that happens between two checks is missed: what is
    on the list now leaves `noted` for good, and for a key that changed it ends."""
    now = {c.name: c for c in svc.config_store.config.clients or []}
    for r in svc.db.query("SELECT * FROM key_projects WHERE client != ''"):
        c, why = now.get(r["client"]), ""
        if c is None:                            # another name in the file: the same key, told by its print
            c = next((x for x in now.values() if r["print"] and _print(x) == r["print"]), None)
            why = f"its name was changed from {r['client']}"
            svc.db.execute("DELETE FROM key_projects WHERE client=?", (r["client"],))
        if c is None or not c.projects:
            svc.db.execute("DELETE FROM key_projects WHERE client=?", (r["client"],))
        elif why := why or _changed(r, c):
            off = [p for p in _names(_read(r["noted"])) if p not in c.projects]
            if off or _ended(r):
                _keep(svc, c, [], [], {"why": why, "projects": off} if off else _ended(r))
            else:
                svc.db.execute("DELETE FROM key_projects WHERE client=?", (r["client"],))
        elif set(_names(_read(r["listed"]))) != set(c.projects):
            _keep(svc, c, **_row(svc, c), ended=_ended(r))


def saved(svc):
    """config_store.on_saved"""
    def cb(before: dict, after: dict) -> None:
        if (before or {}).get("clients") != (after or {}).get("clients"):
            settle(svc)
    return cb


def first_start(svc) -> None:
    """Before anything is served. The row without a name says that it was done."""
    svc.db.execute(TABLE)
    if svc.db.query_one("SELECT 1 FROM key_projects WHERE client=''"):
        return settle(svc)                       # the file may have been changed by hand
    try:
        keys = _by_hand(svc)
    except Exception:                                            # noqa: BLE001 (then nothing is noted)
        log.exception("the coordinators' keys could not be read")
        keys = {}
    for name, c in keys.items():
        try:
            seen = {r["p"] for r in svc.db.query(
                "SELECT DISTINCT project_id AS p FROM work_sessions WHERE client_id=?", (name,))}
            noted = [p for p in _reported(svc, name) if p in seen and p not in c.projects]
            if noted and _print(c):
                _keep(svc, c, noted, [])
                svc.db.log_event("info", "client_auth", f"client {name}: {', '.join(noted)} not on its list of projects")
        except Exception:                                        # noqa: BLE001 (then nothing is noted for it)
            log.exception("client %s: its list of projects could not be compared", name)
    svc.db.execute("INSERT OR REPLACE INTO key_projects (client, ts) VALUES ('', ?)", (_now(),))


def noted(svc, name: str) -> list:
    """The projects beside its list that this key goes on with for now."""
    if not name or not svc.db.query_one("SELECT 1 FROM key_projects WHERE client=?", (name,)):
        return []
    c = _by_hand(svc, name).get(name)
    return _row(svc, c)["noted"] if c is not None else []


def missing(svc) -> dict:
    """{client: {noted, others, ended?}}: the projects its coordinator runs that its list lacks;
    `others` are not let through, and `ended` says why some of them were and are no more. (What the same PC runs with another key is nothing this one lacks.)"""
    from .machines import pc_projects
    out = {}
    for name, c in _by_hand(svc).items():
        r = _row(svc, c)
        mine = {*c.projects, *pc_projects(svc, name), *r["noted"], *r["confirmed"]}
        others = [p for p in _reported(svc, name) if p not in mine]
        if r["noted"] or others:
            out[name] = {"noted": r["noted"], "others": others}
            if say := ended(svc, name, others):
                out[name]["ended"] = say
    return out


def ended(svc, name: str, projects: list) -> str:
    """One sentence when these projects went on with the key until it was changed ("" = they did not)."""
    e = _ended(svc.db.query_one("SELECT ended FROM key_projects WHERE client=?", (name,))) if name else {}
    off = [p for p in e.get("projects") or [] if p in projects]
    return (f"{', '.join(off)} went on with the key {name} until the key was changed ({e['why']}): add "
            f"{'it' if len(off) == 1 else 'them'} to the key's list on Access → Clients & Keys") if off else ""


def ended_for(svc, name: str) -> str:
    """The same about all its list still lacks, for the answer its coordinator gets at start."""
    c = _by_hand(svc, name).get(name)
    e = _ended(svc.db.query_one("SELECT ended FROM key_projects WHERE client=?", (name,))) if c is not None else {}
    return ended(svc, name, [p for p in e.get("projects") or [] if p not in c.projects]) if e else ""


def confirm(svc, name: str) -> list:
    """An admin says that the list is right: what it lacks now ends. Returns those projects."""
    c, m = _by_hand(svc).get(name), missing(svc).get(name)
    if c is None or not m:
        return []
    off = sorted({*m["noted"], *m["others"]})
    _keep(svc, c, [], sorted({*off, *_row(svc, c)["confirmed"]}))
    svc.db.log_event("info", "client_auth", f"client {name}: kept to its list of projects, without {', '.join(off)}")
    check(svc)
    return off


def words(name: str, m: dict) -> str:
    return (f"The coordinator with the key {name} runs projects that are not on the key's list. "
            + (f"{', '.join(m['noted'])}: goes on for now, as before the update. " if m["noted"] else "")
            + (f"{', '.join(m['others'])}: not let through. " if m["others"] else "")
            + (f"{m['ended']}. " if m.get("ended") else "")
            + "On Access -> Clients & Keys, add them to the list or press Keep to the list.")


def check(svc) -> dict:
    """The alert for each such key, until its list is complete or confirmed. When a changed key ends
    what went on, that is an alert of its own: a new one, whatever was answered to the first."""
    settle(svc)
    found, db, keys, used = missing(svc), svc.control.db, _by_hand(svc), set()
    for c in svc.config_store.config.clients or []:
        if c.name not in keys and c.enabled and c.projects and "orchestration" in c.scopes:
            db.execute("DELETE FROM key_projects WHERE client=?", (c.name,))       # enrolled, or a user's key now
    for name, m in found.items():
        key, title = f"{KIND}:{name}", f"The key {name} lacks a project its coordinator runs"
        if m.get("ended"):
            key, title = key + ":ended", f"The key {name} was changed: a project its coordinator runs is not let through"
        used.add(key)
        row = db.query_one("SELECT status, updated_ts, detail FROM cc_alerts WHERE dedupe_key=?", (key,))
        if row and row["status"] == "dismissed":
            if _now() - float(row["updated_ts"] or 0) < AGAIN_S:
                continue
            svc.control._resolve(key, "it still lacks one")
        elif row and row["status"] in ("new", "acknowledged") and row["detail"] != words(name, m)[:2000]:
            db.execute("UPDATE cc_alerts SET detail=? WHERE dedupe_key=?", (words(name, m)[:2000], key))
        svc.control.raise_alert(key, KIND, "warning", title, words(name, m), {})
    for r in db.query("SELECT dedupe_key FROM cc_alerts WHERE kind=? AND status IN ('new', 'acknowledged', 'dismissed')",
                      (KIND,)):
        if r["dedupe_key"] not in used:
            svc.control._resolve(r["dedupe_key"], "its list is complete or confirmed, or another alert says it")
    return found
