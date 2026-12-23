"""The Owner door (v0.181.382; docs/plans/OWNER_SEAT_PLAN.md, phase 1).

The operator chat's tools as a tool server (MCP) at `<mcp base>/owner`, for an "Owner" agent in
Kilo or OpenCode on the owner's own machine. One catalog behind every door: the tools, their
checks and their classes are the chat engine's (chat_engine.py); this module only decides who
may come in, which calls run at once, and where a change waits.

- Off until `owner_tools.enabled`. It answers an admin's own client key only (admin scope, not
  limited to projects or personas, not a user's key), and only on the home network. The shared
  Foundry-MCP token does not open it: that one is handed to other programs.
- Reads, drafts and previews run at once. A call of a class that needs a confirm card in the chat
  makes a card here too, confirmed on the router's Automation page; the reply says where. A class
  listed in `owner_tools.direct_classes` runs at once instead: there the screen in front of the
  owner asked first (the agent's own "ask" rule). `admin` and `router_config` are never direct.
- Full admin is not here: `admin_call` is not offered and a call that needs Full admin is refused.
- Every call is in the chat's audit log under the key's name, in the thread `owner-door`.

Also here: the owner's memory (standing preferences, standing approvals, things never to do, past
decisions; read at the start of an Owner conversation) and the inbox (what waits for the owner,
gathered from the control center's tables).
"""

from __future__ import annotations

import ipaddress
import uuid
from typing import Any, Optional

from .chat_engine import AUTO_CLASSES, CONFIRM_CLASSES, OWNER_DOOR as DOOR, ChatError, Ctx, _s, _uj

LEFT_OUT = ("ask_operator", "admin_call")
NEVER_DIRECT = ("admin", "router_config")
KINDS = ("preference", "approval", "never", "decision")
KIND_LABEL = {"preference": "How the owner wants things done", "approval": "Standing approvals",
              "never": "Never do", "decision": "Decisions taken"}
TEXT_MAX, ENTRIES_MAX, IMPORT_MAX = 500, 300, 60_000
WAITING_MAX = 50             # changes that may wait at the door at once: the drawer shows them all
INBOX_HOURS = 168            # sprints the inbox looks at: the control center's own window
PAGE = "/ui/automation#owner"
SCOPE_KEY = "foundry.owner"            # the ASGI scope key the guard puts the caller under

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS owner_memory (
      id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, text TEXT, state TEXT, created_ts REAL,
      updated_ts REAL, by_who TEXT)""",
]

INSTRUCTIONS = (
    "Foundry's Owner tools: the software factory's own controls (projects, sprints, decisions, "
    "settings, tracks, memory). At the start of a conversation call owner_brief once: it gives the "
    "owner's standing preferences and approvals, what waits for them, and one line per project. At "
    "the start of each later turn call owner_inbox. A tool whose description starts with [read], "
    "[draft] or [preview] runs at once. Any other tool changes something: unless the reply has a "
    "result, it says `waiting` and gives a link; tell the owner in plain words what waits and give "
    "them that link, and do not say it was done. Never work around a refusal.")


# ---------------------------------------------------------------------------- settings

def cfg(svc):
    return getattr(svc.config_store.config, "owner_tools", None)


def enabled(svc) -> bool:
    return bool(getattr(cfg(svc), "enabled", False))


def may_be_direct() -> list:
    return [c for c in CONFIRM_CLASSES if c not in NEVER_DIRECT]


def direct_classes(svc) -> list:
    """The classes that run at once at this door, in the catalog's order. A name that is no class,
    or one that may never be direct, counts for nothing."""
    want = set(getattr(cfg(svc), "direct_classes", None) or [])
    return [c for c in may_be_direct() if c in want]


def clean_direct(value: Any) -> list:
    """What the page may save as `direct_classes`, or ChatError."""
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ChatError("direct_classes must be a list of class names")
    bad = [x for x in value if x not in may_be_direct()]
    if bad:
        raise ChatError(f"{', '.join(sorted(set(bad)))}: not a class that may run at once at the "
                        f"Owner door (those are: {', '.join(may_be_direct())})")
    return [c for c in may_be_direct() if c in set(value)]


# ---------------------------------------------------------------------------- who may come in

def address_ok(addr: str) -> bool:
    """A loopback or private address. No address (a proxy that did not say for whom) is none."""
    from .users import PRIVATE, networks
    try:
        ip = ipaddress.ip_address((addr or "").split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True
    return any(ip in n for n in networks(list(PRIVATE)) if n.version == ip.version)


def caller(svc, headers: dict, peer: str, through: bool = False) -> tuple[Optional[dict], int, str]:
    """(who, 200, "") for an admin's own key from the home network, else (None, status, why).
    `through`: the request carries a proxy's headers and did not come through a trusted proxy.
    Its address is then the proxy's (a tunnel on the router's machine looks like loopback), so
    it is refused: an Owner agent calls the router itself."""
    if not enabled(svc):
        return None, 404, ("the Owner tools are switched off (the router's Automation page, Chat, "
                           "Owner)")
    if through:
        return None, 403, ("this request came through a proxy that is not one of the router's "
                           "trusted proxies; the Owner tools are called directly, on the home "
                           "network")
    from . import proxy_trust
    if proxy_trust.gateway_of(peer):
        # Docker can show every caller as its bridge gateway: that address is nobody's
        return None, 403, ("this request arrived from the router container's Docker gateway "
                           f"address ({peer}), which can stand for any caller; run the router "
                           "on the host's network, or reach it through a trusted proxy on its "
                           "Docker network")
    if not address_ok(peer):
        return None, 403, "the Owner tools answer on the home network only"
    from . import client_auth
    conf = svc.config_store.config
    c, presented = client_auth.identify(conf, headers)
    if c is None:
        return None, 401, ("send an admin's own Foundry client key as 'Authorization: Bearer <key>'"
                           + (" (this one is not a client key; the shared Foundry-MCP token does "
                              "not open the Owner tools)" if presented else ""))
    name = str(c.get("client_id") or "")
    if c.get("internal") or c.get("full_admin_chat") or c.get("lanes_key") or name.startswith("agent:"):
        return None, 403, "this is not an admin's own client key"
    if not name.strip():                # a card is confirmed by a different sign-in, told by name
        return None, 403, "this client key has no name; give it one (Access -> Clients & Keys)"
    try:
        from .owners import key_owner_user, key_refused
        if key_owner_user(svc, name) is not None:
            return None, 403, "a user's key is never an admin's; use a key that belongs to an admin"
        why = key_refused(svc, name, bool(conf.users_auth.enabled))
    except Exception:                                            # noqa: BLE001
        why = "this key's owner could not be checked"
    if why:
        return None, 403, why
    if "admin" not in (c.get("scopes") or []):
        return None, 403, f"the key {name!r} has no admin scope"
    if c.get("projects") or c.get("personas"):
        return None, 403, f"the key {name!r} is limited to projects or personas"
    return {"client_id": name, "scopes": list(c.get("scopes") or []), "peer": peer}, 200, ""


def base_of(scope, headers: dict) -> str:
    """The address the caller reached the router on, for the link to the page ("" when it
    cannot be told: the reply then gives the path alone)."""
    from . import proxy_trust
    pub = proxy_trust.own_origin(scope)
    if pub:
        return pub.rstrip("/")
    host = str(headers.get("host") or "")
    if not host or len(host) > 255 or not all(ch.isalnum() or ch in ".-:[]" for ch in host):
        return ""
    return f"{proxy_trust.scheme_of(scope)}://{host}"


# ---------------------------------------------------------------------------- the tools

GOAL_TOOLS = ("owner_goals", "owner_goal_add", "owner_goal_close")


def offered(eng) -> list:
    """The catalog at the door. The goal tools are listed only while goals are switched on."""
    from . import owner_goals
    hide = LEFT_OUT if owner_goals.on(eng.svc) else (*LEFT_OUT, *GOAL_TOOLS)
    return [t for t in eng.tools.values() if t.name not in hide]


_JSON = {"string": "string", "boolean": "boolean", "integer": "integer", "number": "number",
         "array": "array", "object": "object"}


def input_schema(tool) -> dict:
    """The tool's arguments as JSON Schema. Unknown arguments are still dropped with a note by
    the engine's own check, which is the one that counts."""
    props = {}
    for name, spec in (tool.args or {}).items():
        p: dict = {}
        t = _JSON.get(spec.get("type", "any"))
        if t:
            p["type"] = t
        if t == "array":
            p["items"] = spec.get("items") if isinstance(spec.get("items"), dict) else {}
            p["maxItems"] = int(spec.get("max_items", 50))
        if t == "string":
            p["maxLength"] = int(spec.get("max", 4000))
        if spec.get("enum") is not None:
            p["enum"] = list(spec["enum"])
        if spec.get("desc"):
            p["description"] = str(spec["desc"])
        props[name] = p
    return {"type": "object", "properties": props, "required": list(tool.required)}


def how(tool, direct: list) -> str:
    """What a call of this tool does at the door, said in front of its description."""
    if tool.cls in AUTO_CLASSES:
        return f"[{tool.cls}]"
    if tool.cls in direct:
        return f"[{tool.cls}: changes something, runs at once]"
    return f"[{tool.cls}: changes something, waits for the owner's OK on the router's page]"


def mcp_tools(svc) -> list:
    import mcp.types as types
    direct = direct_classes(svc)
    return [types.Tool(
        name=t.name, description=f"{how(t, direct)} {t.description}"[:1000], inputSchema=input_schema(t),
        annotations=types.ToolAnnotations(readOnlyHint=t.cls in ("read", "preview")))
        for t in offered(svc.chat)]


def _link(who: dict) -> str:
    return (str(who.get("base") or "").rstrip("/") + PAGE) if who.get("base") else PAGE


async def call(svc, who: dict, name: str, args: Optional[dict]) -> dict:
    """One call at the door: the engine's own check, then at once, or a card that waits."""
    eng = svc.chat
    turn = "od-" + uuid.uuid4().hex[:12]
    ctx = Ctx(eng, who["client_id"], [], list(who.get("scopes") or []), DOOR, turn)
    tool = eng.tools.get(name)
    if tool is None or name in LEFT_OUT:
        eng._audit(DOOR, turn, "refused", ctx.actor, f"{_s(name, 80)}: not a tool of the Owner door")
        return {"ok": False, "error": f"unknown tool {_s(name, 80)!r}", "code": "unknown_tool"}
    clean, why = eng.validate_call({"id": "c1", "tool": name, "args": args or {}}, ctx)
    if clean is None:
        eng._audit(DOOR, turn, "refused", ctx.actor, f"{name}: {why}")
        return {"ok": False, "error": why, "code": "refused"}
    if clean.get("admin_only") or clean.get("needs"):
        eng._audit(DOOR, turn, "refused", ctx.actor, f"{name}: needs Full admin")
        return {"ok": False, "code": "full_admin_only",
                "error": "this call needs Full admin, which is only in the chat on the router's own "
                         "page: " + _link(who)}
    forced = bool(tool.force_confirm is not None and tool.force_confirm(clean["args"]))
    at_once = tool.cls in AUTO_CLASSES or (tool.cls in direct_classes(svc) and not forced)
    if not at_once:
        if len(cards(eng, limit=100)) >= WAITING_MAX:
            eng._audit(DOOR, turn, "refused", ctx.actor, f"{name}: {WAITING_MAX} changes wait already")
            return {"ok": False, "code": "too_many_waiting",
                    "error": f"{WAITING_MAX} changes wait for the owner's OK already; they decide "
                             f"them first at {_link(who)}"}
        cid = eng._make_confirm(ctx, [clean])
        return {"ok": True, "waiting": True, "card": cid, "class": tool.cls, "summary": clean["summary"],
                "confirm_at": _link(who), "notes": clean["notes"],
                "say": f"Nothing has changed yet. \"{clean['summary']}\" waits for the owner's OK: "
                       f"they confirm or decline card {cid} at {_link(who)} (the router's "
                       f"Automation page, Chat, Owner). owner_card tells you what became of it."}
    r = await eng._execute(clean, ctx, turn + "-1")
    out = {k: v for k, v in r.items() if k not in ("call", "id")}
    if clean["notes"]:
        out["notes"] = clean["notes"]
    return out


# ---------------------------------------------------------------------------- cards of the door

def cards(eng, pending_only: bool = True, limit: int = 30) -> list:
    """The door's confirm cards, newest first. One whose time ran out is marked so."""
    now = eng.clock()
    late = "thread_id=? AND status='pending' AND expires_ts IS NOT NULL AND expires_ts < ?"
    if eng.db.query_one("SELECT 1 AS x FROM chat_confirms WHERE " + late, (DOOR, now)):
        # (the page asks every few seconds: no write when there is nothing to mark)
        eng.db.execute("UPDATE chat_confirms SET status='expired' WHERE " + late, (DOOR, now))
    rows = eng.db.query("SELECT * FROM chat_confirms WHERE thread_id=?" + (
        " AND status='pending'" if pending_only else "") + " ORDER BY created_ts DESC LIMIT ?",
        (DOOR, max(1, min(100, limit))))
    return [{**eng._confirm_out(r), "asked_by": r["actor"]} for r in rows]


def drawer_cards(eng, decided: int = 5) -> list:
    """What the page's drawer shows: every card that waits, then the last few decided."""
    rows = cards(eng, limit=100)
    done = eng.db.query("SELECT * FROM chat_confirms WHERE thread_id=? AND status!='pending' "
                        "ORDER BY created_ts DESC LIMIT ?", (DOOR, decided))
    return rows + [{**eng._confirm_out(r), "asked_by": r["actor"]} for r in done]


def asked_by(eng, card_id: str) -> str:
    """The key a door card was asked under ("" for a card that is not the door's)."""
    r = eng.db.query_one("SELECT actor FROM chat_confirms WHERE confirm_id=? AND thread_id=?",
                         (str(card_id or ""), DOOR))
    return str((r or {}).get("actor") or "")


def same_key(s: dict, asker: str) -> bool:
    """Is this page session signed in with the very key a card was asked under? Such a
    session may look at the card and decline it, never confirm it: the drawer's yes comes from
    a different sign-in (another admin key, or an admin's own user sign-in). By the key's name.

    While users are on a key can also sign in where users do; that session is `key:<name>`
    (users.key_session), a user's own is `user:<name>`, and a user name holds no colon."""
    cid = str(s.get("client_id") or "")
    if s.get("user_session"):
        if not cid.startswith("key:"):
            return False
        cid = cid[4:]
    return bool(asker) and cid == asker


def call_ids(eng, card_id: str) -> list:
    """The ids of a door card's calls, read by the card's own id."""
    r = eng.db.query_one("SELECT * FROM chat_confirms WHERE confirm_id=? AND thread_id=?",
                         (str(card_id or ""), DOOR))
    if not r:
        raise ChatError("no such card of the Owner door", "not_found", 404)
    return [str(c.get("id")) for c in eng._confirm_out(r).get("calls") or []]


def card(eng, card_id: str) -> dict:
    r = eng.db.query_one("SELECT * FROM chat_confirms WHERE confirm_id=? AND thread_id=?",
                         (str(card_id or ""), DOOR))
    if not r:
        raise ChatError("no such card of the Owner door", "not_found", 404)
    if r["status"] == "pending" and r["expires_ts"] and r["expires_ts"] < eng.clock():
        eng.db.execute("UPDATE chat_confirms SET status='expired' WHERE confirm_id=?", (r["confirm_id"],))
        r = {**r, "status": "expired"}
    out = eng._confirm_out(r)
    return {"card": out["confirm_id"], "status": out["status"], "asked_by": r["actor"],
            "decided_by": out.get("decided_by"),
            "calls": [{"tool": c.get("tool"), "summary": c.get("summary")} for c in out.get("calls") or []],
            "results": [{k: x.get(k) for k in ("tool", "ok", "error", "result", "changed") if k in x}
                        for x in out.get("results") or []]}


# ---------------------------------------------------------------------------- the owner's memory

def ensure(db) -> None:
    from . import owner_goals
    for sql in SCHEMA:
        db.execute(sql)
    owner_goals.ensure(db)


def _row(r: dict) -> dict:
    return {"id": r["id"], "kind": r["kind"], "text": r["text"], "on": r["state"] == "on",
            "updated_ts": r["updated_ts"], "by": r["by_who"]}


def memory(db, every: bool = False) -> list:
    rows = db.query("SELECT * FROM owner_memory" + ("" if every else " WHERE state='on'") + " ORDER BY id")
    order = {k: i for i, k in enumerate(KINDS)}
    return sorted((_row(r) for r in rows), key=lambda r: (order.get(r["kind"], 9), r["id"]))


def _entry(kind: Any, text: Any) -> tuple:
    kind = str(kind or "").strip().lower()
    text = " ".join(str(text or "").split())
    if kind not in KINDS:
        raise ChatError(f"kind must be one of {', '.join(KINDS)}")
    if not text:
        raise ChatError("the entry has no text")
    if len(text) > TEXT_MAX:
        raise ChatError(f"an entry holds at most {TEXT_MAX} characters; this one has {len(text)}")
    return kind, text


def _room(db, more: int) -> None:
    n = db.query_one("SELECT COUNT(*) AS n FROM owner_memory WHERE state='on'")["n"]
    if n + more > ENTRIES_MAX:
        raise ChatError(f"the owner's memory holds at most {ENTRIES_MAX} entries ({n} now); switch "
                        "some off first")


def _there(db, kind: str, text: str, but: Any = None) -> None:
    """One entry per kind and text, switched on or off (an entry is never deleted)."""
    r = db.query_one("SELECT id, state FROM owner_memory WHERE kind=? AND text=? AND id IS NOT ?",
                     (kind, text, but))
    if r:
        raise ChatError("this entry is in the owner's memory already" + (
            "" if r["state"] == "on" else f", switched off (entry {r['id']}): switch it on"),
            "duplicate", 409)


def memory_add(db, kind: Any, text: Any, by: str, now: float) -> dict:
    kind, text = _entry(kind, text)
    _there(db, kind, text)
    _room(db, 1)
    db.execute("INSERT INTO owner_memory (kind, text, state, created_ts, updated_ts, by_who) VALUES "
               "(?,?,?,?,?,?)", (kind, text, "on", now, now, _s(by, 80)))
    return _row(db.query_one("SELECT * FROM owner_memory ORDER BY id DESC LIMIT 1"))


def memory_edit(db, entry_id: Any, by: str, now: float, text: Any = None, kind: Any = None,
                on: Optional[bool] = None) -> dict:
    r = db.query_one("SELECT * FROM owner_memory WHERE id=?", (entry_id,))
    if not r:
        raise ChatError(f"no entry {entry_id!r} in the owner's memory", "not_found", 404)
    k, t = _entry(kind if kind is not None else r["kind"], text if text is not None else r["text"])
    if (k, t) != (r["kind"], r["text"]):
        _there(db, k, t, r["id"])
    state = r["state"] if on is None else ("on" if on else "off")
    if state == "on" and r["state"] != "on":
        _room(db, 1)
    db.execute("UPDATE owner_memory SET kind=?, text=?, state=?, updated_ts=?, by_who=? WHERE id=?",
               (k, t, state, now, _s(by, 80), r["id"]))
    return _row(db.query_one("SELECT * FROM owner_memory WHERE id=?", (r["id"],)))


def parse_import(text: Any) -> list:
    """[(kind, text)] from lines of the form `kind: text`. Empty lines and lines that start with #
    are skipped. Any other line that does not fit refuses the whole import, with its number."""
    if not isinstance(text, str):
        raise ChatError("text must be the lines to import")
    if len(text) > IMPORT_MAX:
        raise ChatError(f"at most {IMPORT_MAX} characters at a time")
    out, bad = [], []
    for i, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        kind, sep, rest = line.partition(":")
        try:
            if not sep:
                raise ChatError("it has no 'kind:' in front")
            out.append(_entry(kind, rest))
        except ChatError as e:
            bad.append(f"line {i}: {e}")
    if bad:
        raise ChatError("nothing was imported. " + "; ".join(bad[:10]) + (
            f"; and {len(bad) - 10} more" if len(bad) > 10 else "")
            + f". Each line is `kind: text`, kind one of {', '.join(KINDS)}.")
    if not out:
        raise ChatError(f"no entry in the text. Each line is `kind: text`, kind one of {', '.join(KINDS)}.")
    return out


def memory_import(db, text: Any, by: str, now: float) -> dict:
    """All lines or none (one transaction). An entry that is there already, switched on or
    off, is left as it is and counted, and so is a line that stands twice in the paste."""
    rows = parse_import(text)
    have = {(r["kind"], r["text"]) for r in memory(db, every=True)}
    new = [x for x in dict.fromkeys(rows) if x not in have]
    _room(db, len(new))
    if new:
        db.executemany("INSERT INTO owner_memory (kind, text, state, created_ts, updated_ts, by_who) "
                       "VALUES (?,?,?,?,?,?)",
                       [(kind, entry, "on", now, now, _s(by, 80)) for kind, entry in new])
    return {"added": len(new), "already_there": len(rows) - len(new)}


def memory_view(db) -> dict:
    """{kind: {label, entries: [{id, text}]}} of what is on: the form the Owner reads."""
    out = {k: {"label": KIND_LABEL[k], "entries": []} for k in KINDS}
    for r in memory(db):
        out[r["kind"]]["entries"].append({"id": r["id"], "text": r["text"]})
    return {k: v for k, v in out.items() if v["entries"]}


# ---------------------------------------------------------------------------- the inbox

FOLD = ("question", "permission", "approval", "lead_needs_victor", "decision", "blocker", "failure")
ON_THE_PAGE = "the control center on the router's page"


async def inbox(svc, projects: Optional[list] = None) -> dict:
    """What waits for the owner, from the control center's own tables (the page's Inbox builds
    the same list in the browser): cards of this door, open decisions, open questions and
    permission requests of a session, approvals, sprints stopped on a person, slots waiting for
    a sign-in, Studio hand edits, games with no agents, and new alerts. Sprints are those of
    the last week, as on the page. Each item says which tool answers it, or that it is answered
    on the page. It is read anew at every call, so what was answered at one door is gone at the
    others. One part that cannot be read leaves the others standing."""
    cc, eng, projects = svc.control, svc.chat, list(projects or [])
    items: list = []
    unread: list = []
    by_req: set = set()
    by_task: set = set()

    def add(item: dict, task: bool = False) -> None:
        items.append(item)
        if task and item.get("task"):
            by_task.add((item.get("project") or "", item["task"]))

    for c in cards(eng, limit=100):
        add({"kind": "card", "id": c["confirm_id"], "since_ts": c.get("created_ts"),
             "text": "waits for your OK on the router's page: " + "; ".join(
                 _s(x.get("summary"), 160) for x in c.get("calls") or []),
             "confirm_at": PAGE, "answer_with": ON_THE_PAGE})
    got = cc.decisions_inbox(projects)
    pf, pa = cc._pfilter(projects)
    lst = lambda v: v if isinstance(v, list) else []            # noqa: E731
    for q in cc.db.query("SELECT request_id, project_id, task_id, kind, data, created_ts FROM "
                         "cc_pending WHERE status='open'" + pf + " ORDER BY created_ts", pa):
        d = _uj(q.get("data"), {})
        d = d if isinstance(d, dict) else {}
        ask = q.get("kind") == "question"
        asked = [_s(x.get("question") if isinstance(x, dict) else x, 300)
                 for x in lst(d.get("questions"))][:4]
        text = " / ".join(x for x in asked if x) if ask else (
            f"permission: {_s(d.get('permission'), 80)} "
            + ", ".join(_s(x, 80) for x in lst(d.get("patterns"))[:4])).strip()
        by_req.add(q.get("request_id"))
        add({"kind": "question" if ask else "permission", "project": q.get("project_id"),
             "task": q.get("task_id"), "id": q.get("request_id"),
             "text": text or f"a {q.get('kind') or 'question'} of the session",
             "since_ts": q.get("created_ts"),
             "answer_with": "answer_question" if ask else ON_THE_PAGE}, True)
    tasks = cc.db.query("SELECT project_id, task_id, state, data FROM cc_tasks WHERE "
                        "received_ts >= ?" + pf + " ORDER BY received_ts DESC",
                        (cc.clock() - INBOX_HOURS * 3600, *pa))
    for t in tasks:
        d = _uj(t["data"], {})
        d = t["data"] = d if isinstance(d, dict) else {}
        ap = d.get("approval") if isinstance(d.get("approval"), dict) else {}
        if isinstance(ap.get("kinds"), list) and ap["kinds"]:
            add({"kind": "approval", "project": t["project_id"], "task": t["task_id"],
                 "id": str(ap.get("revision") or "")[:12],
                 "text": f"{t['task_id']} waits for your {', '.join(map(str, ap['kinds']))} approval"
                         + (f" (stage {ap.get('stage')})" if ap.get("stage") else ""),
                 "answer_with": ON_THE_PAGE}, True)
    for d in got.get("decisions") or []:
        add({"kind": "decision", "project": d.get("project_id"), "task": d.get("task_id"),
             "id": d.get("decision_id"), "text": _s(d.get("question"), 400),
             "options": [str(o) for o in (d.get("options") or [])][:8],
             "recommended": _s(d.get("recommended") or d.get("recommendation"), 200),
             **({"why_it_came_to_you": _s(d.get("escalation_reason"), 300)}
                if d.get("escalation_reason") else {}),
             "since_ts": d.get("opened_ts"), "deadline_ts": d.get("deadline_ts"),
             "answer_in_flight": bool(d.get("answer_action")), "answer_with": "answer_decision"}, True)
    for t in tasks:                     # stopped on a person, and not listed above already
        if t["state"] in ("COMPLETE", "CANCELLED", "PAUSED") or (t["project_id"], t["task_id"]) in by_task:
            continue
        d = t["data"]
        sit = d.get("situation") if isinstance(d.get("situation"), dict) else None
        human = sit.get("who") == "human" if sit and sit.get("label") else t["state"] in ("BLOCKED", "FAILED")
        if human:
            add({"kind": "stopped", "project": t["project_id"], "task": t["task_id"], "id": t["task_id"],
                 "text": _s((sit or {}).get("label") or f"stopped: {t['state'].lower()}", 160)
                         + (": " + _s(d.get("blocker") or (sit or {}).get("detail"), 300)
                            if d.get("blocker") or (sit or {}).get("detail") else ""),
                 "answer_with": "task_action"}, True)
    from starlette.concurrency import run_in_threadpool
    try:
        from .slot_pool import signins
        for x in await run_in_threadpool(signins, svc, projects, True) or []:
            if x and x.get("name"):
                whose = f"{x['owner']}'s" if x.get("owner") else "its owner's"
                add({"kind": "signin", "project": x.get("project"), "id": x.get("name"),
                     "text": f"slot {x.get('slot') or x.get('name')} needs {whose} Roblox sign-in"
                             + (": " + _s(x.get("detail"), 200) if x.get("detail") else ""),
                     "since_ts": x.get("ts"), "answer_with": ON_THE_PAGE})
    except Exception:                                            # noqa: BLE001 (the rest stands)
        unread.append("slot sign-ins")
    try:
        for pid, blk in ((cc.studio_edits_view(projects).get("studio_edits") or {}).items()):
            for e in (blk or {}).get("items") or []:
                if e and e.get("id") and e.get("state") == "open":
                    add({"kind": "studio_edits", "project": pid, "id": e["id"],
                         "text": f"Studio hand edits to {len(e.get('scripts') or [])} script(s) wait for "
                                 "your answer", "since_ts": e.get("created"),
                         "answer_with": ON_THE_PAGE})
    except Exception:                                            # noqa: BLE001
        unread.append("Studio hand edits")
    try:
        from .agent_leases import no_agents
        for n in await run_in_threadpool(no_agents, svc, projects) or []:
            if n and n.get("project"):
                add({"kind": "no_agents", "project": n["project"], "id": n["project"],
                     "text": _s(n.get("text"), 300) or "no agents assigned",
                     "answer_with": ON_THE_PAGE})
    except Exception:                                            # noqa: BLE001
        unread.append("games with no agents")
    for a in cc.alerts(projects, "new", 40):
        if a.get("severity") == "info":
            continue                    # a notice, nothing to do
        if (a.get("request_id") and a["request_id"] in by_req) or (
                a.get("kind") in FOLD and a.get("task_id")
                and (a.get("project_id") or "", a["task_id"]) in by_task):
            continue                    # said above, with its sprint
        add({"kind": "alert", "project": a.get("project_id"), "task": a.get("task_id"),
             "id": a.get("alert_id"), "severity": a.get("severity"),
             "text": _s(a.get("title"), 200) + (": " + _s(a.get("detail"), 200) if a.get("detail") else ""),
             "since_ts": a.get("created_ts"), "answer_with": ON_THE_PAGE})
    from . import owner_goals
    if owner_goals.on(svc) and not projects:        # goals are the whole router's
        try:
            for g in owner_goals.reached(svc.db):
                add({"kind": "goal", "project": g.get("project") or None, "id": str(g["id"]),
                     "text": f"goal reached: {_s(g['text'], 300)} ({g['progress'].get('says') or 'done'})",
                     "since_ts": g.get("done_ts"), "answer_with": "owner_goal_close"})
        except Exception:                                        # noqa: BLE001
            unread.append("goals")
    counts: dict = {}
    shown: list = []
    for x in items:                     # every kind keeps its place: at most 25 of one kind
        counts[x["kind"]] = counts.get(x["kind"], 0) + 1
        if counts[x["kind"]] <= 25:
            shown.append(x)
    out = {"waiting": len(items), "counts": counts, "items": shown,
           "lead_answered_itself_7d": got.get("resolved_by_lead_7d", 0)}
    if len(shown) < len(items):
        out["not_listed"] = len(items) - len(shown)
    if unread:
        out["could_not_read"] = unread
    return out


async def brief(svc) -> dict:
    """The start of an Owner conversation: the owner's memory, the inbox, one block per project."""
    eng = svc.chat
    try:
        projects = eng._block_projects([])
    except Exception as e:                                       # noqa: BLE001
        projects = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
    try:
        box = await inbox(svc)
    except Exception as e:                                       # noqa: BLE001 (the memory stands)
        box = {"error": f"the inbox could not be read: {type(e).__name__}: {str(e)[:160]}"}
    from . import owner_goals
    more: dict = {}
    if owner_goals.on(svc):
        try:
            more["goals"] = [{**{k: g[k] for k in ("id", "text", "state", "project", "done_when_says")},
                              "stands": {k: g["progress"][k] for k in ("says", "met", "of")
                                         if k in g["progress"]}}
                             for g in owner_goals.goals(eng.db)]
        except Exception as e:                                   # noqa: BLE001 (the rest stands)
            more["goals"] = {"error": f"the goals could not be read: {type(e).__name__}: {str(e)[:160]}"}
    return {"memory": memory_view(eng.db), **more, "inbox": box, "projects": projects,
            "how_changes_go": {"at_once": [*AUTO_CLASSES, *direct_classes(svc)],
                               "wait_for_the_owner_on_the_page": [
                                   c for c in CONFIRM_CLASSES if c not in direct_classes(svc)]}}


# ---------------------------------------------------------------------------- the catalog

def register(eng) -> None:
    """The Owner's own tools, in the one catalog but for the door only (chat_engine hides them
    from the chat on the router's page). The owner's memory is the whole router's, not one
    project's."""
    ensure(eng.db)
    before = set(eng.tools)

    @eng._add("owner_brief", "The start of an Owner conversation, called once: the owner's standing "
              "preferences, standing approvals, things never to do and past decisions; everything "
              "that waits for the owner; one block per project.", "read")
    async def owner_brief(ctx: Ctx, a: dict):
        return await brief(ctx.svc)

    @eng._add("owner_inbox", "Everything that waits for the owner right now, across projects: open "
              "decisions, questions and permission requests of a session, approvals, sprints stopped "
              "on a person, slot sign-ins, Studio hand edits, alerts, standing goals that were "
              "reached, and changes that wait for their OK on the router's page. Each item names the tool that answers it, or says it "
              "is answered on the page.", "read")
    async def owner_inbox(ctx: Ctx, a: dict):
        return await inbox(ctx.svc, ctx.projects)

    @eng._add("owner_memory", "The owner's memory: how they want things done, standing approvals, "
              "things never to do, decisions taken. all=true also lists the entries switched off.",
              "read", {"all": {"type": "boolean"}})
    async def owner_memory(ctx: Ctx, a: dict):
        rows = memory(eng.db, bool(a.get("all")))
        return {"entries": rows, "kinds": KIND_LABEL}

    @eng._add("owner_memory_add", "Add one entry to the owner's memory, in the owner's own words. "
              "Only what the owner said should hold from now on; never a guess about them.", "memory",
              {"kind": {"type": "string", "enum": list(KINDS)}, "text": {"type": "string", "max": TEXT_MAX}},
              ("kind", "text"), summary=lambda a: f"remember ({a.get('kind')}): {_s(a.get('text'), 200)}",
              check=lambda a, ctx: _problem(lambda: _entry(a.get("kind"), a.get("text"))))
    async def owner_memory_add(ctx: Ctx, a: dict):
        r = memory_add(eng.db, a["kind"], a["text"], ctx.actor, eng.clock())
        return {"result": r, "changed": [f"owner memory entry {r['id']} added"]}

    @eng._add("owner_memory_edit", "Change one entry of the owner's memory, or switch it off or on "
              "again (nothing is deleted).", "memory",
              {"id": {"type": "integer"}, "text": {"type": "string", "max": TEXT_MAX},
               "kind": {"type": "string", "enum": list(KINDS)}, "on": {"type": "boolean"}}, ("id",),
              summary=lambda a: f"owner memory entry {a.get('id')}: " + ", ".join(
                  [f"text -> {_s(a.get('text'), 160)}"] * (a.get("text") is not None)
                  + [f"kind -> {a.get('kind')}"] * (a.get("kind") is not None)
                  + [("switch on" if a.get("on") else "switch off")] * (a.get("on") is not None)) or "nothing")
    async def owner_memory_edit(ctx: Ctx, a: dict):
        r = memory_edit(eng.db, a["id"], ctx.actor, eng.clock(), a.get("text"), a.get("kind"), a.get("on"))
        return {"result": r, "changed": [f"owner memory entry {r['id']} changed"]}

    @eng._add("owner_card", "What became of a change that waited for the owner's OK on the router's "
              "page: pending, confirmed (with each call's result), declined or expired.", "read",
              {"card_id": {"type": "string", "max": 40}}, ("card_id",))
    async def owner_card(ctx: Ctx, a: dict):
        return card(eng, a["card_id"])

    from . import owner_goals as OG

    @eng._add("owner_goals", "The owner's standing goals: what they want reached, how each is "
              "checked, and where it stands. The router checks them by itself about once a minute; "
              "a reached goal waits in owner_inbox until the owner closes it. all=true also lists "
              "the last closed ones.", "read", {"all": {"type": "boolean"}})
    async def owner_goals(ctx: Ctx, a: dict):
        OG.need_on(ctx.svc)
        return {"goals": OG.goals(eng.db, bool(a.get("all"))),
                "done_when": {c: OG.CHECK_SAYS[c] for c in OG.CHECKS}}

    def _goal_problem(a: dict, ctx: Ctx) -> str:
        def go():
            OG.need_on(ctx.svc)
            OG.clean(eng.db, a.get("text"), a.get("done_when"), a.get("project"), a.get("sprints"))
        return _problem(go)

    @eng._add("owner_goal_add", "Add a standing goal, in the owner's own words, with how the router "
              "can tell it is reached. done_when: sprints_complete (give project and sprints), "
              "queue_empty (give project: every sprint of it complete or cancelled), or by_hand "
              "(no check; the owner closes it). The words are a label; only done_when is checked, "
              "and no model judges it.", "memory",
              {"text": {"type": "string", "max": OG.TEXT_MAX},
               "done_when": {"type": "string", "enum": list(OG.CHECKS)},
               "project": {"type": "string", "max": 64},
               "sprints": {"type": "array", "items": {"type": "string"}, "max_items": OG.SPRINTS_MAX}},
              ("text", "done_when"),
              summary=lambda a: f"standing goal: {_s(a.get('text'), 200)} (done when: {a.get('done_when')}"
                                + (f", {a.get('project')}" if a.get("project") else "")
                                + (": " + ", ".join(map(str, (a.get("sprints") or [])[:12]))
                                   if isinstance(a.get("sprints"), list) and a.get("sprints") else "") + ")",
              check=_goal_problem)
    async def owner_goal_add(ctx: Ctx, a: dict):
        OG.need_on(ctx.svc)
        r = OG.add(eng.db, a.get("text"), a.get("done_when"), a.get("project"), a.get("sprints"),
                   ctx.actor, eng.clock())
        return {"result": r, "changed": [f"goal {r['id']} added"]}

    @eng._add("owner_goal_close", "Close a standing goal: the owner has seen it reached, or no "
              "longer wants it. Nothing is deleted.", "memory",
              {"id": {"type": "integer"}, "why": {"type": "string", "max": OG.WHY_MAX}}, ("id",),
              summary=lambda a: f"close goal {a.get('id')}" + (f": {_s(a.get('why'), 160)}" if a.get("why") else ""),
              check=lambda a, ctx: _problem(lambda: (OG.need_on(ctx.svc), OG.standing(eng.db, a.get("id")))))
    async def owner_goal_close(ctx: Ctx, a: dict):
        OG.need_on(ctx.svc)
        r = OG.close(eng.db, a.get("id"), a.get("why"), ctx.actor, eng.clock())
        return {"result": r, "changed": [f"goal {r['id']} closed"]}

    eng.door_only = frozenset(set(eng.tools) - before)
    eng.router_wide = frozenset(set(eng.router_wide) | eng.door_only)


def _problem(fn) -> str:
    try:
        fn()
    except ChatError as e:
        return str(e)
    return ""
