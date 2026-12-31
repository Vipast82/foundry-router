"""What a user may use of a connection, in numbers (Access → Users, v0.181.426).

The numbers are on the user's rows (`agent_leases.assignments`: agents at once, calls and tokens a
day, dollars a day and a month) and are held here, in the budget ledger's one step without a wait
(budget.Ledger.reserve): a call is counted with all it can cost before it is sent, so calls that run
beside each other never pass a limit together. They hold while users are on, also with the budgets
off and with `agent_leases.enforce` off, and only for a user who is not an admin.

- **Counted by person and account** (`usage_events.user`, `.conn`): a second key, a renamed
  connection or a restart gives nothing new. Rolling 24 hours and 30 days.
- **Reserved**: the prompt's estimate and a fifth more, and the longest answer. Where a token or a
  dollar limit holds, the router sets the answer's length, and makes it shorter when no more is left.
  A call that broke off keeps its reservation; one that was never sent counts nothing.
- **A price that is not known** cannot be counted: such a model of a pay-per-call connection is closed
  to the user (user_access.given).
- **Agents at once**: every row that names the connection holds, so with a group made by hand beside
  the person's own row the lower number does. A sprint is one place, whatever roles work in it, and keeps
  it while it is quiet for up to five minutes. Every other running call is a place of its own, whatever
  session it names, until it is answered. A call without a place waits up to AGENT_WAIT_S; a sprint is
  not started while others have the places (agent_leases.lease), and one refused later goes on by itself.
"""

from __future__ import annotations

import time
from typing import Any, Optional

DAY, MONTH = 86400.0, 30 * 86400.0
KEEP_S = 35 * 86400.0            # the ledger's rows of users stay at least this long
RULE = "user_limit"
AGENTS = "user_agents"
ANSWER = 8192                    # the longest answer where the caller names none
SHORTEST = 256                   # less than this is no answer
MORE = 1.2                       # the prompt's estimate and a fifth more
AGENT_WAIT_S = 60
WINDOWS = (("max_calls_day", DAY), ("max_tokens_day", DAY), ("max_usd_day", DAY), ("max_usd_month", MONTH))
_SAID: dict = {}


# ------------------------------------------------------------------ what a model costs

def cost(svc, b: Any, model: str, prompt: int, answer: int, cached: int = 0) -> Optional[float]:
    """Dollars of one call there, None = the price is not known (nothing at all on a connection that
    is paid per call is no price either)."""
    from . import usage
    if getattr(b, "type", "") == "anthropic-api" or (getattr(b, "no_plan", False)
                                                    and usage.anthropic_price(model)):
        if usage.anthropic_price(model) is None:
            return None
        return usage.anthropic_api_cost(model, prompt, cached, answer, getattr(b, "cache_ttl", None) or "1h")
    meta = svc.registry.get(model) or {}
    cin, cout = meta.get("cost_per_1k_input"), meta.get("cost_per_1k_output")
    if cin is None or cout is None or float(cin) < 0 or float(cout) < 0 or not (float(cin) or float(cout)):
        return None
    return (int(prompt or 0) * float(cin) + int(answer or 0) * float(cout)) / 1000.0


def priced(svc, b: Any, model: str) -> bool:
    try:
        return cost(svc, b, model, 1000, 1000) is not None
    except Exception:                                            # noqa: BLE001
        return False


# ------------------------------------------------------------------ whose call, and its rows

def _svc():
    from .agent_guard import _SVC
    return _SVC


def mark(ctx) -> None:
    """Say on a call's ledger row whose call it is and which account it draws from (users on)."""
    svc = _svc()
    if svc is None:
        return
    from .claude_accounts import key_of
    from .user_access import caller
    kind, name = caller(svc)
    if kind != "user":
        return
    b = next((b for b in svc.config_store.config.backend_pool.internal.backends if b.name == ctx.backend), None)
    if b is not None:
        ctx.user, ctx.conn = name, key_of(b)


def rows_of(svc, user: str, conn: str) -> list:
    """The user's rows that hold for this account: [(row, "own" | group, the accounts it counts)]."""
    from .claude_accounts import key_of
    from .user_access import user_rows
    cfg = svc.config_store.config
    backends = cfg.backend_pool.internal.backends
    out, seen = [], set()
    for b in backends:
        if key_of(b) != conn:
            continue
        for a, g in user_rows(cfg.agent_leases, backends, b, user):
            if id(a) in seen or int(a.count) <= 0:
                continue
            seen.add(id(a))
            names = [] if g == "own" else next((x.backends or [] for x in cfg.agent_leases.groups if x.name == g), [])
            out.append((a, g, {conn} | {key_of(x) for x in backends if x.name in names}))
    return out


_SENT = "status IN ('reserved','settled','error')"
# a finished call counts what it used; one that runs, broke off or came without figures its reservation
_TOK = ("CASE WHEN status='settled' AND COALESCE(input_tokens,0)+COALESCE(output_tokens,0)>0 "
        "THEN input_tokens+output_tokens ELSE COALESCE(est_tokens,0)+COALESCE(max_out,0) END")
_USD = "COALESCE(usd, est_usd, 0)"
_WHAT = {"max_calls_day": "1", "max_tokens_day": _TOK, "max_usd_day": _USD, "max_usd_month": _USD}


def used(db, user: str, conns, key: str, window: float, now: Optional[float] = None) -> float:
    now = time.time() if now is None else now
    marks = ",".join("?" * len(conns))
    r = db.query_one(f"SELECT SUM({_WHAT[key]}) AS n FROM usage_events WHERE user=? AND conn IN ({marks}) "
                     f"AND ts > ? AND {_SENT}", (user, *sorted(conns), now - window))
    return float((r or {}).get("n") or 0)


def _free_in(db, user: str, conns, key: str, window: float, too_much: float, now: float) -> float:
    """Seconds until so much has left the window."""
    marks = ",".join("?" * len(conns))
    gone = 0.0
    for r in db.query(f"SELECT ts, {_WHAT[key]} AS n FROM usage_events WHERE user=? AND conn IN ({marks}) "
                      f"AND ts > ? AND {_SENT} ORDER BY ts", (user, *sorted(conns), now - window)):
        gone += float(r["n"] or 0)
        if gone >= too_much - 1e-12:
            return max(1.0, r["ts"] + window - now)
    return window


def _amount(key: str, n: float) -> str:
    return f"${n:,.2f}" if "usd" in key else f"{int(n):,}"


_WORDS = {"max_calls_day": "calls in 24 hours", "max_tokens_day": "tokens in 24 hours",
          "max_usd_day": "in 24 hours", "max_usd_month": "in 30 days"}


def denial(ledger, ctx, asks: bool = False):
    """Ledger.user_limits: the refusal this call would get now, None = it fits. Sets the call's
    longest answer and what it can cost (ctx.max_out, ctx.est_usd)."""
    from .budget import BudgetDenied, _fmt_wait
    from .connections import billed
    svc = _svc()
    if svc is None or not ctx.user:
        return None
    try:
        rows = rows_of(svc, ctx.user, ctx.conn)
        now = time.time()
        busy = _agents(ledger, ctx, rows, now)
        if busy:
            return BudgetDenied(busy, rule=AGENTS, code="user_limit", reset_s=AGENT_WAIT_S)
        b = next(x for x in svc.config_store.config.backend_pool.internal.backends if x.name == ctx.backend)
        paid = billed(b, ctx.model)            # (what is not paid per call costs no dollars)
        limits = [(k, w, float(getattr(a, k)), conns) for a, _g, conns in rows for k, w in WINDOWS
                  if getattr(a, k) is not None and (paid or "usd" not in k)]
        if not limits:
            return None
        ctx.est_tokens = int(ctx.raw_tokens * MORE)
        answer = 0 if ctx.no_answer else int(ctx.asked_out or ANSWER)
        dear = any("usd" in k for k, *_ in limits)
        base = cost(svc, b, ctx.model, ctx.est_tokens, 0) if dear else 0.0
        full = cost(svc, b, ctx.model, ctx.est_tokens, answer) if dear else 0.0
        if base is None or full is None:
            return BudgetDenied(f"{ctx.model} has no known price, so it cannot be counted against the dollar "
                                f"limit of {ctx.user}", rule=RULE, code="user_limit")
        per = (full - base) / answer if answer else 0.0
        fits = answer
        for key, window, limit, conns in limits:
            have = used(svc.db, ctx.user, conns, key, window, now)
            left = limit - have
            least = {"max_calls_day": 1.0, "max_tokens_day": float(ctx.est_tokens + min(answer, SHORTEST))}.get(
                key, base + per * min(answer, SHORTEST))
            if left + 1e-9 < least:
                wait = _free_in(svc.db, ctx.user, conns, key, window, least - left, now)
                big = least > limit
                if not asks:
                    _say(svc, ctx, key, limit, have, 100)
                return BudgetDenied(
                    f"{ctx.user} has used {_amount(key, have)} of {_amount(key, limit)} {_WORDS[key]} on this "
                    "connection" + (": this call alone needs more than that" if big else
                                    f": the next call of this size is possible in {_fmt_wait(wait)}"),
                    rule=RULE, code="user_limit", reset_s=None if big else wait)
            if answer and key == "max_tokens_day":
                fits = min(fits, int(left - ctx.est_tokens))
            elif answer and per > 0 and "usd" in key:
                fits = min(fits, int((left - base) / per + 1e-9))
            if not asks and limit and have >= 0.8 * limit:
                _say(svc, ctx, key, limit, have, 80)
        if any(k != "max_calls_day" for k, *_ in limits):
            ctx.max_out = fits
            ctx.est_usd = (base + per * fits) if dear else None
        return None
    except Exception as e:                                       # noqa: BLE001
        return BudgetDenied(f"what {ctx.user} has used could not be read ({type(e).__name__}): not sent",
                            rule=RULE, code="user_limit", reset_s=30)


def _place(c) -> str:
    """The place a call takes: its sprint's, else its bound session's; "" = one for the call itself."""
    if not c.project_id:
        return ""                              # (a session name the caller wrote says nothing)
    return f"{c.project_id}/{c.work_task_id}" if c.work_task_id else f"session {c.session_id}"


def _at_work(ledger, user: str, conns, now: float) -> tuple[set, int]:
    """(the sprints at work on these accounts, the other calls that run)"""
    running = [_place(c) for c in list(ledger._active.values()) if c.user == user and c.conn in conns]
    places = {p for p in running if p}
    for r in ledger.db.query(
            "SELECT project_id, work_task_id, session_id FROM usage_events WHERE user=? AND conn IN "
            f"({','.join('?' * len(conns))}) AND COALESCE(settled_ts, ts) > ? AND {_SENT} "
            "AND COALESCE(project_id,'')!='' AND COALESCE(session_id,'')!='' "
            "GROUP BY project_id, work_task_id, session_id", (user, *sorted(conns), now - 300)):
        if _bound(r["session_id"]):
            places.add(f"{r['project_id']}/{r['work_task_id']}" if r["work_task_id"] else f"session {r['session_id']}")
    return places, running.count("")


def _full(user: str, n: int) -> str:
    return (f"{user} may run {n} agent{'s' if n != 1 else ''} at once on this connection, and "
            f"{'they are' if n != 1 else 'it is'} at work: try again when one is done")


def _agents(ledger, ctx, rows: list, now: float) -> str:
    """Why this call has no place ("" = it has)."""
    mine = _place(ctx)
    for a, _g, conns in rows:
        places, calls = _at_work(ledger, ctx.user, conns, now)
        if mine and mine in {_place(c) for c in list(ledger._active.values()) if c.user == ctx.user and c.conn in conns}:
            continue                           # its sprint is at work there already
        if len(places - {mine}) + calls >= int(a.count):
            return _full(ctx.user, int(a.count))
    return ""


def room(svc, cfg, user: str, group: str, place: str, owner_of) -> Optional[str]:
    """For a sprint that asks to start: why this group has no place for it now ("" = it has, None =
    nothing of the group was given). Sprints that hold a lease and have not called yet count too."""
    from .agent_leases import live
    from .claude_accounts import key_of
    from .user_access import belongs, group_of
    backends = svc.config_store.config.backend_pool.internal.backends
    names = {g.name: set(g.backends or []) for g in cfg.groups}
    of = lambda g: {key_of(b) for b in backends if b.name in names.get(g, ()) or group_of(b) == g}      # noqa: E731
    leases = [(f"{r['project']}/{str(r['session']).split(':')[0]}", of(r["grp"])) for r in live(svc.db)
              if owner_of(r["project"]) == user]
    why = None
    for b in [b for b in backends if b.name in names.get(group, ()) or group_of(b) == group]:
        if belongs(svc, b) == user:
            return ""
        rows = rows_of(svc, user, key_of(b))
        if not rows:
            continue
        for a, _g, conns in rows:
            places, calls = _at_work(svc.ledger, user, conns, time.time())
            places |= {p for p, on in leases if on & conns}
            if len(places - {place}) + calls >= int(a.count):
                why = _full(user, int(a.count))
                break
        else:
            return ""
    return why


def _bound(session: str) -> bool:
    """Is it a sprint's session that has not ended?"""
    from .orchestration import _REGISTRY
    try:
        return _REGISTRY is None or _REGISTRY.lookup(session) is not None
    except Exception:                                            # noqa: BLE001
        return True


def picture_uncounted(svc, ctx) -> str:
    """A picture has no price and no token count here: on a connection that is paid per call it is not
    sent to a user with a limit of dollars or tokens ("" = it may go; calls are counted)."""
    from .connections import billed
    try:
        b = next(x for x in svc.config_store.config.backend_pool.internal.backends if x.name == ctx.backend)
        if billed(b, ctx.model) and any(getattr(a, k) is not None for a, _g, _c in rows_of(svc, ctx.user, ctx.conn)
                                        for k, _w in WINDOWS if k != "max_calls_day"):
            return f"a picture has no known price, so it cannot be counted against the limits of {ctx.user}"
        return ""
    except Exception as e:                                       # noqa: BLE001
        return f"what {ctx.user} may still use could not be read ({type(e).__name__}): not sent"


def settled_cost(ctx, prompt: int, answer: int, cached: int = 0) -> Optional[float]:
    """What a finished call cost, None = its reservation stands."""
    svc = _svc()
    if svc is None or ctx is None or not ctx.user or not (prompt or answer):
        return None
    try:
        b = next(x for x in svc.config_store.config.backend_pool.internal.backends if x.name == ctx.backend)
        return cost(svc, b, ctx.model, prompt, answer, cached)
    except Exception:                                            # noqa: BLE001
        return None


def _say(svc, ctx, key: str, limit: float, have: float, step: int) -> None:
    """Tell the admin once a day that a user is near or at a limit."""
    mark_ = f"user_limit:{ctx.user}:{ctx.conn}:{key}:{step}:{int(time.time() // DAY)}"
    if mark_ in _SAID:
        return
    if len(_SAID) > 1000:
        _SAID.clear()
    _SAID[mark_] = 1
    try:
        svc.control.raise_alert(
            mark_, "usage", "info" if step < 100 else "warning",
            f"{ctx.user} has {'used up' if step == 100 else 'used 80 % of'} a limit on {ctx.backend}",
            f"{_amount(key, have)} of {_amount(key, limit)} {_WORDS[key]}. The limit is under Access → Users.", {})
    except Exception:                                            # noqa: BLE001
        pass


def show(svc, user: str, conn: str) -> list:
    """The limits of a user on one account and what is used, for the pages."""
    out = []
    for a, g, conns in rows_of(svc, user, conn):
        for k, w in WINDOWS:
            if getattr(a, k) is not None:
                n = used(svc.db, user, conns, k, w)
                out.append({"limit": k, "most": getattr(a, k), "used": round(n, 4), "group": g})
    return out


def agents_of(svc, user: str, conn: str) -> dict:
    """{count, group}: the number that holds, and the group made by hand it comes from ("" = the
    person's own row)."""
    rows = rows_of(svc, user, conn)
    if not rows:
        return {"count": 0, "group": ""}
    a, g, _c = min(rows, key=lambda r: (int(r[0].count), r[1] != "own"))
    return {"count": int(a.count), "group": "" if g == "own" else g}
