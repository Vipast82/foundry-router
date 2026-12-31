"""While Claude or ChatGPT is stopped, work goes on with the next model of the persona's own list
(v0.181.419, usage_stop.py, docs/USAGE_GUARD.md).

A stop holds one provider. What runs by itself passes its models over and goes on with the next one
the owner listed for that persona, in his order, and waits only when none of them can take it. What
nobody can get round stays where it was: the ledger's last gate (`holds_call`) refuses every such
call to a stopped provider, so a way that does not ask here ends in a refusal.

  moved      a session that was passed on stays with that model to its end (table usage_moves), also
             when its first provider is let go on meanwhile: every change of model reads the whole
             conversation again. When its model is stopped or gone itself, the list decides anew.
  fits       a conversation goes only to a model that can hold it (`holds`: that model's own window
             less the answer it keeps free) and can see its pictures, and a session that was passed
             on goes on with its model only while that is so. When none can, the session waits and
             says which model was too small (table usage_waits). Nothing is cut.
  the line   a local server takes as many sprints as it has streams. A session that comes to it
             because of a stop waits in line while it is full (`take`): place and row are one step
             in the database. A session that has its row is never sent back into the line.
  came       the first model a request comes to (`begin`, `take`). Only that one writes or changes the
             session's row: one that answers because an earlier one failed is no move and stands in
             no line, and the session's next request starts with its own model again.
  aside      a call beside a session's own turns (a helper, a judge) passes a stopped model over
             too, but it moves no session and stands in no line.

`usage_guard.when_stopped` = "wait" is the older behaviour: nothing is passed on.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

SCHEMA = ["""CREATE TABLE IF NOT EXISTS usage_moves (session TEXT, persona TEXT, work TEXT, ts REAL,
      since REAL, provider TEXT, was TEXT, model TEXT, backend TEXT, local INTEGER DEFAULT 0,
      PRIMARY KEY (session, persona))""", """CREATE TABLE IF NOT EXISTS usage_waits (session TEXT,
      persona TEXT, ts REAL, provider TEXT, why TEXT, sig TEXT, small INTEGER DEFAULT 0,
      PRIMARY KEY (session, persona))"""]
KEEP_S = 14 * 86400              # a session's row is forgotten this long after its last call
PLACE_S = 600                    # a place on a local server is free again this long after one
FRESH_S = 360                    # ... and a place just taken counts while its first call waits for a stream
_ORDER: contextvars.ContextVar = contextvars.ContextVar(      # (persona, the order this request asks in)
    "foundry_usage_next_order", default=("", ()))
_ASIDE: contextvars.ContextVar = contextvars.ContextVar("foundry_usage_next_aside", default=False)
_CAME: contextvars.ContextVar = contextvars.ContextVar(       # {persona: the model this request came to}
    "foundry_usage_next_came", default=None)
_LINE_LOCK = threading.Lock()    # one at a time takes a place (never held while something is read long)
LINE = "the local model is taken by as many sprints as it can serve, so this waits in line for it"


@dataclass
class Need:
    """What a model must be able to take: the conversation, its tools and its pictures."""
    messages: list = field(default_factory=list)
    tools: Optional[Callable[[], Any]] = None        # asked only when a session would be passed on
    _tools: Any = None

    def specs(self):
        if self.tools is not None:
            try:
                self._tools = self.tools()
            except Exception:                                    # noqa: BLE001 (counted without them)
                log.warning("the tools of a call could not be counted", exc_info=True)
            self.tools = None
        return self._tools

    def pictures(self) -> bool:
        from .facade.ollama_api import _request_has_images
        return _request_has_images(self.messages)


@dataclass
class Way:
    """The models of one call in the order to ask them. on = a stopped one is passed over;
    held = the first stop that was met; left = why each later one cannot take the call."""
    ids: list
    on: bool = False
    held: dict = field(default_factory=dict)
    left: list = field(default_factory=list)

    def refusal(self, reason: str = "") -> str:
        """The answer when nobody is left. `reason`: a refusal that was met on the way."""
        from .usage_stop import held
        text = held(self.held["reason"].split(": ", 1)[-1].split(" (usage_hold")[0], self.held["provider"]) \
            if self.held else reason
        return text + (". Nobody else on this persona's list can take it now: " + "; ".join(self.left)
                       if self.left and text else "")


def begin(persona: Optional[dict]) -> None:
    """A request of this persona starts: no model was asked for it yet. (One dict for the request and
    every task it starts; a request inside another one keeps the outer persona's.)"""
    name = (persona or {}).get("virtual_name") or ""
    _CAME.set({k: v for k, v in (_CAME.get() or {}).items() if k != name})


def came_to(name: str) -> str:
    """The first model this request of the persona came to ("" = none yet)."""
    return (_CAME.get() or {}).get(name, "")


@contextlib.contextmanager
def aside():
    """Calls made in here are not the session's own turns: they move it to no other model."""
    tok = _ASIDE.set(True)
    try:
        yield
    finally:
        _ASIDE.reset(tok)


def _who(ctx=None) -> tuple[str, str]:
    """(this call's session, the work it belongs to). One sprint has one place on a local server:
    its reviews and sub-agents are sessions of their own and do not wait for each other."""
    from . import client_auth, request_context
    c = client_auth.current()
    sid = getattr(ctx, "session_id", "") or c.get("session_id") or c.get("session_key") or ""
    if not sid:
        conv = request_context.conversation()
        sid = f"conv:{conv}" if conv else ""
    return sid, work_of(getattr(ctx, "project_id", "") or c.get("project_id") or "",
                        getattr(ctx, "work_task_id", "") or c.get("work_task_id") or "", sid)


def work_of(project: str, task: str, session: str) -> str:
    return f"{project}/{task}" if project and task else session


class NextRules:
    """UsageGuard's way round a stop. The host gives db, svc, clock, cfg and usage_stop's rules."""

    def passes_on(self) -> bool:
        return self.cfg.enabled and getattr(self.cfg, "when_stopped", "next") == "next"

    def _goes_on(self, persona: Optional[dict]) -> bool:
        """May this very call be passed on? Not a person's, not a session with a pinned route, and
        only for a persona whose owner made a list."""
        from . import persona_list
        from .facade.ollama_api import is_strict
        from .orchestration import current_pinned_route
        from .usage_stop import automated
        return bool(persona) and self.passes_on() and automated() and not current_pinned_route() \
            and (is_strict(persona) or persona_list.has_list(persona))

    def _model_hold(self, model: str) -> dict:
        info = self.svc.pool.backend_info(model) or {}
        return self._route_hold((info.get("name") or "", model))

    def _row(self, session: str, persona: str) -> Optional[dict]:
        if not session or not persona:
            return None
        r = self.db.query_one("SELECT * FROM usage_moves WHERE session=? AND persona=?",
                              (session, persona))
        return r if r and self.clock() - float(r["ts"] or 0) < KEEP_S else None

    # ------------------------------------------------------------------ which model

    def way(self, persona: Optional[dict], ids, need: Optional[Need] = None) -> Way:
        """The persona's models `ids` as this call may ask them: a session that was passed on before
        has its own first, stopped ones are left out, and one that comes after a stopped one stays
        only if it can take the conversation. With "wait" and for a person's own call: unchanged."""
        ids = list(ids)
        name = (persona or {}).get("virtual_name") or ""
        from .usage_stop import automated, provider
        if not self.cfg.enabled or not ids or not automated():
            return Way(ids)
        beside = _ASIDE.get()
        session, work = _who()
        after = came_to(name)            # its first model failed: whoever is next waits for a stream
        row, own, back = None if beside else self._row(session, name), [], []
        if not beside:
            _ORDER.set((name, tuple(ids)))
        if row:
            own = [m for m in ids if m == row["model"]]
            back = [m for m in ids if m != row["model"] and provider(m) == row["provider"]]
            ids = own + [m for m in ids if m not in own and m not in back] + back
        if not self._goes_on(persona):
            return Way(ids)
        out, passed = Way([], True), False
        for m in ids:
            h = self._model_hold(m)
            if h["hold"]:
                out.held, passed = out.held or h, True
                continue
            if not passed and not beside and need is not None and self._most(m):
                why = self._too_small(persona, m, ids, need)     # (no connection left that takes it)
                if why:
                    out.left.append(why)
                    continue
            # (its first provider again, with nothing stopped before it: an ordinary session)
            if passed or (row and m not in back):
                why = self._cannot(persona, m, ids, need, None if beside or after or m in own else work)
                if why:
                    out.left.append(why)
                    continue
            out.ids.append(m)
        if out.held and session and not beside and not after:
            self._note_wait(persona, session, out)
        return out

    def _cannot(self, persona: dict, model: str, ids: list, need: Optional[Need],
                work: Optional[str]) -> str:
        """Why this model cannot go on with the conversation ("" = it can). `work` stands in the
        line for a local server; None = it has its place there, or needs none."""
        from .facade import ollama_api as oa
        info = self.svc.pool.backend_info(model) or {}
        if not info:
            return f"{model} is not reachable"
        local = not oa._is_paid_backend(info)
        if local and not oa.is_strict(persona) and \
                (persona.get("fallback_policy") or "").strip().lower() == "refuse":
            return f"{model} is a local model, and this persona is set to refuse those"
        if need is not None:
            if need.pictures() and oa._known_blind(self.svc, model):
                return f"{model} cannot see the pictures in it"
            why = self._too_small(persona, model, ids, need)
            if why:
                return why
        if local and work is not None and not self._free(info.get("name") or "", work):
            return f"{model}: {LINE}"
        return ""

    def holds(self, persona: Optional[dict], model: str) -> int:
        """How long a conversation this model can go on with: its own window less the answer that is
        kept free for it (the persona's output limit, at most a quarter). 0 = not known."""
        from . import lanes
        from .facade import ollama_api as oa
        try:
            window = int((self.svc.registry.get(model) or {}).get("context_length") or 0)
        except (TypeError, ValueError):
            return 0
        answer = lanes.output_cap(self.svc, model, oa._output_cap(self.svc, persona))
        room = window - min(int(answer or 0), window // 4) if window > 0 else 0
        most = self._most(model)                         # v0.181.425: what the connection itself takes
        return min(room, most) if room and most else most or room

    def _most(self, model: str) -> int:
        """The longest prompt that the connections of this model take which could get it now (0 = any)."""
        found = [s for s in (getattr(self.svc.pool, "_candidates", None) or (lambda m, every=False: []))(model, every=True)
                 if not self._route_hold((s.config.name, model))["hold"]]
        limits = [getattr(s.config, "max_prompt_tokens", None) or 0 for s in found]
        return max(limits) if limits and all(limits) else 0

    def _too_small(self, persona: dict, model: str, ids: list, need: Need) -> str:
        """Would this conversation have to be cut for `model`? What the persona's own window cuts
        off for its first model already does not count."""
        from . import context_guard
        from .facade import ollama_api as oa
        room = self.holds(persona, model)
        if not room:
            return ""
        size = context_guard.estimate(need.messages, need.specs(), model)
        if size <= room:
            return ""
        first = max((oa._guard_window(self.svc, persona, m) for m in ids
                     if self._model_hold(m)["hold"]), default=0)
        size = min(size, first - min(oa._GUARD_MAX_AUTO_RESERVE, first // 4)) if first else size
        if size <= room:
            return ""
        return (f"{model} can go on with {room:,} tokens and this conversation has about {size:,}, "
                "so it would have to be cut")

    def _wait(self, session: str, persona: str) -> Optional[dict]:
        return self.db.query_one("SELECT * FROM usage_waits WHERE session=? AND persona=?",
                                 (session, persona)) if session and persona else None

    def _sig(self, persona: dict) -> str:
        """What a session waits on: which models are left and what they can take."""
        from .facade import ollama_api as oa
        return json.dumps([[*r, bool(self._route_hold(r)["hold"]), self.holds(persona, r[1]),
                            oa._known_blind(self.svc, r[1])] for r in self._routes(persona)]
                          + [persona.get("fallback_policy") or ""])

    def _note_wait(self, persona: dict, session: str, way: Way) -> None:
        """Write down that nobody can take this session as it is, so that it is asked again only
        when something changed, and count in the stop's own alert the ones that are too long."""
        name = persona["virtual_name"]
        old = self._wait(session, name)
        if way.ids or not way.left or any(LINE in w or w.endswith("is not reachable") for w in way.left):
            if old:
                self.db.execute("DELETE FROM usage_waits WHERE session=? AND persona=?", (session, name))
            return
        p, now = way.held.get("provider") or "", self.clock()
        small = int(any(" tokens and this conversation has " in w for w in way.left))
        self.db.execute("INSERT INTO usage_waits (session, persona, ts, provider, why, sig, small) VALUES "
                        "(?,?,?,?,?,?,?) ON CONFLICT(session, persona) DO UPDATE SET ts=excluded.ts, "
                        "provider=excluded.provider, why=excluded.why, sig=excluded.sig, small=excluded.small",
                        (session, name, now, p, "; ".join(way.left)[:600], self._sig(persona), small))
        self.db.execute("DELETE FROM usage_waits WHERE ts<?", (now - KEEP_S,))
        s = self.stop(p) if p and small else {}
        if not s:
            return
        text = small_text(int(self.db.query_one(
            "SELECT COUNT(DISTINCT session) AS n FROM usage_waits WHERE provider=? AND small=1 AND ts>=?",
            (p, s["since"]))["n"]))
        for key in (s.get("alerts") or [])[:1]:
            r = self.db.query_one("SELECT detail FROM cc_alerts WHERE dedupe_key=?", (key,))
            if r and not str(r["detail"] or "").endswith(text):
                self.db.execute("UPDATE cc_alerts SET detail=?, updated_ts=? WHERE dedupe_key=?",
                                (str(r["detail"] or "").split(SMALL_MARK)[0] + text, now, key))

    # ------------------------------------------------------------------ the line for a local server

    def _streams(self, backend: str) -> Optional[int]:
        s = (getattr(self.svc.pool, "backends", None) or {}).get(backend)
        n = getattr(getattr(s, "config", None), "helpers_allowed", None)
        return None if n is None else int(n) + 1

    def _taken(self, backend: str, query=None) -> set:
        """The work that has a place on this server now: what holds a stream, and what was passed on
        to it and called within the last minutes."""
        led = getattr(self.svc, "ledger", None)
        if led is None:
            return set()
        now = self.clock()
        out = {v["work"] for v in led.sessions(backend, now).values()}
        late = led.sessions(backend, now, PLACE_S)
        for r in (query or self.db.query)(
                "SELECT session, work, since FROM usage_moves WHERE backend=? AND local=1 AND ts>=?",
                (backend, now - KEEP_S)):
            if r["session"] in late or now - float(r["since"] or 0) < FRESH_S:
                out.add(r["work"])
        return out

    def _free(self, backend: str, work: str = "") -> bool:
        n = self._streams(backend)
        return n is None or len(self._taken(backend) - {work}) < n

    def take(self, ctx) -> str:
        """Called for every call before it waits for a stream or is counted: write down that its
        session was passed on, and take its place in the line. The reason when there is none
        ("" = the call may go on). A call that comes after a failure of the request's first model
        does neither."""
        from .budget import SLOT_EXEMPT_CLIENTS
        from .usage_stop import _CHECKING, automated
        name = getattr(ctx, "persona", "") or ""
        if self.cfg.enabled:
            try:
                self.seat(ctx)           # v0.181.425: which Claude account it is with
            except Exception:                                    # noqa: BLE001 (the call goes on)
                log.warning("the account of a session was not written down", exc_info=True)
        if not name or not self.cfg.enabled or _CHECKING.get() or _ASIDE.get() or \
                getattr(ctx, "client_id", "") in SLOT_EXEMPT_CLIENTS or not automated(ctx):
            return ""
        if self._model_hold(ctx.model)["hold"]:
            return ""                    # the last gate refuses it
        if came_to(name) not in ("", ctx.model):
            return ""
        why = self._take(ctx, name)
        if not why and _CAME.get() is not None:
            _CAME.get()[name] = ctx.model
        return why

    def _take(self, ctx, name: str) -> str:
        from .usage_stop import held, provider
        session, work = _who(ctx)
        row = self._row(session, name)
        now = self.clock()
        if row and row["model"] == ctx.model:
            if now - float(row["ts"]) > 60:
                self.db.execute("UPDATE usage_moves SET ts=? WHERE session=? AND persona=?",
                                (now, session, name))
            return ""
        persona = self.svc.personas.get(name) if getattr(self.svc, "personas", None) else None
        if not self._goes_on(persona):
            return ""
        before = self._before(persona, ctx.model)
        # (its own first model is stopped, not one further down that a failure led past)
        first = self._model_hold(before[0]) if before else {}
        first = first if first.get("hold") else None
        if before is None or (first is None and not row):
            return ""                    # nothing was passed over: the list as always
        p = first["provider"] if first else row["provider"]
        if row and provider(ctx.model) == row["provider"]:
            # back at its first provider because nobody else was left: an ordinary session again
            self.db.execute("DELETE FROM usage_moves WHERE session=? AND persona=?", (session, name))
            return ""
        local = getattr(ctx, "paid", True) is False
        with _LINE_LOCK:
            n = self._streams(ctx.backend) if local else None
            taken = self._taken(ctx.backend) - {work} if n is not None else set()
            rows = sorted(taken)
            marks = ",".join("?" * len(rows)) or "''"
            # (the count is made again inside the statement: what was written since is seen)
            got = self.db.execute_count(
                "INSERT INTO usage_moves (session, persona, work, ts, since, provider, was, model, "
                "backend, local) SELECT ?,?,?,?,?,?,?,?,?,? WHERE ? < 0 OR ? + (SELECT COUNT(DISTINCT "
                f"work) FROM usage_moves WHERE backend=? AND local=1 AND since>=? AND work<>? AND work NOT IN ({marks})) < ? "
                "ON CONFLICT(session, persona) DO UPDATE SET work=excluded.work, ts=excluded.ts, "
                "since=excluded.since, provider=excluded.provider, was=usage_moves.model, "
                "model=excluded.model, backend=excluded.backend, local=excluded.local",
                (session or work, name, work, now, now, p, before[0] if before else "", ctx.model,
                 ctx.backend, int(local), -1 if n is None else n, len(rows), ctx.backend,
                 now - FRESH_S, work, *rows, -1 if n is None else n))
        if not got:
            h = first or {"provider": p, "reason": "it was passed on before"}
            return held(h["reason"].split(": ", 1)[-1], h["provider"]) + f". {ctx.model}: {LINE}"
        self.db.execute("DELETE FROM usage_moves WHERE ts<?", (now - KEEP_S,))
        self.db.log_event("info", "usage_guard", moved_line(name, session, p, ctx.model)[:300],
                          f"{work} on {ctx.backend}"[:300])
        return ""

    def _before(self, persona: dict, model: str) -> Optional[list]:
        """The models that are asked before this one, in the order of this request or else of the
        persona's list. None: it is not one of them."""
        from .facade.ollama_api import is_strict, strict_candidates
        name, ids = _ORDER.get()
        if name != persona["virtual_name"] or model not in ids:
            ids = strict_candidates(self.svc, persona) if is_strict(persona) else ()
        return list(ids[:ids.index(model)]) if model in ids else None

    # ------------------------------------------------------------------ what a coordinator is told

    async def hold_or_next(self, persona: str, work: str = "", session: str = "") -> dict:
        """hold_for(), and who takes over: hold is false when a later model of the persona's list can
        take the work now, and `next` names it. It only reads. `work`: the sprint that asks; the
        place it has itself is no reason to wait. `session`: its session; `on` says which model that
        one was passed on to."""
        row = self._row(session, persona) if session else None
        out = await self._hold_or_next(persona, work, session)
        w = self._wait(session, persona) if out.get("stopped") else None
        if w and float(w["ts"]) >= float(self.stop(out["stopped"]).get("since") or 0):
            p = self.svc.personas.get(persona)
            if w["sig"] == self._sig(p):         # nobody could take it, and nothing changed since
                h = self._route_hold(self._routes(p)[0])
                out = {**h, "reason": f"{h['reason']}; {w['why']}", "fits": False}
        return {**out, "on": {k: row[k] for k in ("backend", "model")} | {
            "local": bool(row["local"]), "holds": self.holds(self.svc.personas.get(persona), row["model"])}
                } if row else out

    def _routes(self, persona: Optional[dict]) -> list:
        """(backend, model) of the persona's own list, in the order its calls ask them: a persona
        that starts with the local model has that one first."""
        from . import persona_list
        from .facade import ollama_api as oa
        from .quota_gate import persona_routes
        own = persona_list.fixed(persona)
        if not own:
            return []
        out = persona_routes(self.svc, {**persona, "model_allowlist": json.dumps(own)})
        if not oa.is_strict(persona) and persona.get("execution_mode") != "main" \
                and persona.get("local_bias_strength") != "prefer_paid":
            out.sort(key=lambda r: oa._is_paid_backend(self.svc.pool.backend_info(r[1]) or {}))
        return out

    async def _hold_or_next(self, persona: str, work: str, session: str = "") -> dict:
        from .budget import context_from_info
        from .facade import ollama_api as oa
        from .guardrails import RequestGuardState
        p = self.svc.personas.get(persona)
        routes = self._routes(p) if p and self.cfg.enabled else []
        if not routes:
            return {"hold": False, "reason": ""}
        h = self._route_hold(routes[0])
        if not h["hold"] or not self.passes_on():
            return h
        line = False
        for name, model in routes[1:]:
            if self._route_hold((name, model))["hold"]:
                continue
            info = self.svc.pool.backend_info(model) or {}
            local = not oa._is_paid_backend(info)
            if local and not self._free(name, work):
                line = True
                continue
            if not local:
                # (judged as that session's call, not as the coordinator's, and nothing is counted)
                ctx = context_from_info(model, info)
                project, _, task = work.partition("/")
                ctx.persona, ctx.client_id, ctx.session_id = persona, "", session
                ctx.task_id = ctx.parent_task_id = ctx.run_id = ctx.role = ctx.purpose = ""
                ctx.project_id, ctx.work_task_id = project, task
                v = await self.svc.guardrails.check_paid_call(
                    model, info, self.svc.registry.get(model), RequestGuardState(),
                    self.svc.guardrails.effective(p), reserve=False, asks_as=ctx)
                if not v.allowed:        # at its own cutoff, say: the one after it is asked
                    continue
            return {"hold": False, "reason": "", "stopped": h["provider"],
                    "next": {"backend": name, "model": model, "local": local}}
        return {**h, "reason": f"{h['reason']}; {LINE}", "line": True} if line else h

    def takes_over(self, p: str) -> str:
        """For the alert of a stop: which model goes on for which persona, and who waits."""
        from . import persona_list
        if not self.passes_on():
            return ""
        by: dict = {}
        try:
            for x in self.svc.personas.list():
                routes = self._routes(x) if x.get("enabled") and persona_list.has_list(x) else []
                if not routes or self._route_hold(routes[0]).get("provider") != p:
                    continue
                m = next((m for b, m in routes[1:] if not self._route_hold((b, m))["hold"]), "")
                by.setdefault(m, []).append(x["virtual_name"])
        except Exception:                                        # noqa: BLE001 (the alert goes out)
            log.warning("who takes over for %s is not known", p, exc_info=True)
            return ""

        def names(v: list) -> str:
            return ", ".join(v[:12]) + (f" and {len(v) - 12} more" if len(v) > 12 else "")
        out = [f"{m} takes over for {names(v)}." for m, v in by.items() if m]
        if by.get(""):
            out.append(f"Nobody else is on the list of {names(by[''])}: their work waits.")
        return " " + " ".join(out) if out else ""

    def moved_since(self, s: dict) -> int:
        """How many sessions were passed on since this stop began."""
        r = self.db.query_one("SELECT COUNT(*) AS n FROM usage_moves WHERE provider=? AND since>=?",
                              (s["provider"], s["since"]))
        return int(r["n"]) if r else 0


SMALL_MARK = " Waiting because"


def small_text(n: int) -> str:
    return (f"{SMALL_MARK} no other model can hold their conversation: {n} session"
            f"{'' if n == 1 else 's'}.")


def moved_line(persona: str, session: str, p: str, model: str) -> str:
    from .usage_stop import PROVIDERS
    return (f"{PROVIDERS.get(p, p)} is stopped: {persona} goes on with {model} and stays with it"
            + (f" (session {session})" if session else ""))


# ---------------------------------------------------------------------- for the request paths

def provider_of(model: str) -> str:
    from .usage_stop import provider
    return provider(model)


def way_of(svc, persona, ids, need: Optional[Need] = None) -> Way:
    """`way` of the router's guard (the models as they are where there is none)."""
    fn = getattr(getattr(svc, "usage_guard", None), "way", None)
    return fn(persona, ids, need) if callable(fn) else Way(list(ids))


def take_of(svc, model: str) -> str:
    """`take` for the model a request came to, before anything is prepared for it."""
    from .budget import context_from_info
    fn = getattr(getattr(svc, "usage_guard", None), "take", None)
    info = svc.pool.backend_info(model) if callable(fn) else None
    return fn(context_from_info(model, info)) if info else ""


async def stays(svc, persona, eff, need: Optional[Need] = None) -> Optional[str]:
    """The model this session was passed on to, while it is on the persona's list and can take the
    call (None: the list decides)."""
    from . import persona_list
    from .guardrails import RequestGuardState
    from .usage_stop import automated
    guard = getattr(svc, "usage_guard", None)
    if not callable(getattr(guard, "_row", None)) or not guard.cfg.enabled or not automated():
        return None
    row = guard._row(_who()[0], (persona or {}).get("virtual_name") or "")
    info = svc.pool.backend_info(row["model"]) if row else None
    if not info or not persona_list.on_list(persona, row["model"]) or \
            guard._cannot(persona, row["model"], [], need, None):
        return None
    v = await svc.guardrails.check_paid_call(row["model"], info, svc.registry.get(row["model"]),
                                             RequestGuardState(), eff)
    return row["model"] if v.allowed else None


async def next_own(svc, persona, need: Need, eff, asked: str) -> tuple[Optional[str], Way]:
    """The model of a persona's own list that goes on when `asked`, the one it was sent to, is
    stopped: the first one in the owner's order (his pins, then the rest of the list) that is
    allowed now and can take the conversation. (None, why) when there is none."""
    from . import persona_list
    from .guardrails import RequestGuardState
    try:
        there = list(svc.pool.available_models())
    except Exception:                                            # noqa: BLE001
        there = []
    pins = [m for m in persona_list._jl((persona or {}).get("pinned_models"))
            if persona_list.on_list(persona, m)]
    ids = [m for want in pins + persona_list.fixed(persona) for m in there
           if m == want or m.split(":")[0] == want.split(":")[0]] if persona_list.has_list(persona) else []
    way = way_of(svc, persona, list(dict.fromkeys([asked, *ids])), need)
    for m in way.ids if way.on else ():
        if m == asked:
            continue
        v = await svc.guardrails.check_paid_call(m, svc.pool.backend_info(m), svc.registry.get(m),
                                                 RequestGuardState(), eff)
        if v.allowed:
            return m, way
        way.left.append(f"{m}: {v.reason}")
    return None, way
