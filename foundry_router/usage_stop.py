"""The stop behind the usage safeguards (v0.181.403, docs/USAGE_GUARD.md).

usage_guard.py measures. When one of its alarms about Claude or ChatGPT starts, that provider is
stopped here for everything that runs by itself, and stays stopped. The two are apart: a stop of
one leaves the other open, and the work goes on with the next model of its persona's own list
(usage_next.py; `when_stopped`). A stop is

  stopped   the router has written down what it can find out by itself (`collect`)
  cause     somebody wrote down what the cause was
  checked   a short trial conversation on that backend read its history from the cache
            (`run_check`)
  resumed   the stop is over; for an hour the limits are tighter (`allow`)

Nothing ends it by itself: no better numbers, no new week, no restart (it is a row in
ug_state). `override` ends it without a check, by a typed sentence, until a further
`again_after_pct` of the week is used. `quick` does the same in one step for 5 to 30 percent more (QUICK),
only after a stop because of speed (`long_way`). All of these, every looser setting of the guard and every
higher cutoff of a subscription need the owner (`the_owner`, asked in ConfigStore.save too): an
admin who signed in, or, on a router without users, the admin key of the protected page, asked for
again at that moment. No session, chat or tool can do it. When both are lost, usage_go_on.py does
it on the router's own machine.

Automated means (`automated`): a session bound to a project's work, any call with a coordinator's
key, and the router's own timed work. A person's own chat goes on.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Any, Optional

from .claude_accounts import ALL, join_rows

log = logging.getLogger(__name__)

SCHEMA = ["""CREATE TABLE IF NOT EXISTS ug_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL,
      actor TEXT, what TEXT, detail TEXT)""",
          """CREATE TABLE IF NOT EXISTS ug_past (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL,
      provider TEXT, stop TEXT)"""]
PROVIDERS = {"claude": "Claude", "gpt": "ChatGPT"}
MISSES = {"claude": 0, "gpt": 1}  # ChatGPT's cache is no promise: one call may miss it
PROOF_HEADER = "x-foundry-admin-proof"    # the admin key, typed again for this one request
COMMAND = "docker compose exec foundry-router python -m foundry_router.usage_go_on"
KEEP_PAST = 50                   # stops that are over stay readable, with what was found
ASSISTANT = "_assistant"         # the launch assistant's binding: a person's own question
WHY = {"cache": "conversations are read again on every call instead of from the cache",
       "daily": "too much of the week was used within a day",
       "runout": "at this pace the week is used up too early",
       "watch": "usage went up too fast right after it was let go on"}
QUICK = (5, 10, 20, 30)          # percent of the week that one quick unlock may give (the box offers these)
QUICK_KINDS = ("daily", "runout", "watch")       # stopped because of speed; every other kind: the long way
_NO_PROOF = {"owner", "orchestration"}    # scopes of a key that is no proof
KEYS_OPEN_S = 600
WAITS_CALLS = 10                 # so many answers without figures: nobody can read them
NO_READING = "this backend's usage cannot be read"
CHANGES_S = 48 * 3600
CHECK_KEEP_S = 24 * 3600         # a passed check is good this long, for the same settings
UNATTENDED: contextvars.ContextVar = contextvars.ContextVar(     # a run nobody waits for
    "foundry_unattended", default=False)
# a person's call that keeps to a stop all the same (owner_chat.py). It only ever adds to what is held
KEEPS_TO_STOP: contextvars.ContextVar = contextvars.ContextVar("usage_keeps_to_stop", default=False)
_CHECKING: contextvars.ContextVar = contextvars.ContextVar("usage_check", default=False)
# {backend: cutoff} while budget_caps.py puts cutoffs in force: a saving mode that ends gives
# back what the owner had set, and no more
BY_TOOL: contextvars.ContextVar = contextvars.ContextVar("chat_tool", default=False)
RESTORES: contextvars.ContextVar = contextvars.ContextVar("cutoff_restores", default=None)


class UsageLimitRefused(Exception):
    """A looser usage limit from somebody who did not prove to be the owner. No ValueError: a
    route that answers those as a wrong input would hide the code the page asks the key by."""

    def __init__(self, message: str, code: str = "sign_in_needed"):
        super().__init__(message)
        self.code = code


class StopError(Exception):
    def __init__(self, message: str, code: str = "bad_request", status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


def provider(model: str) -> str:
    """"claude", "gpt" or "" (another one): whose model this is, whatever serves it."""
    if _claude(model):
        return "claude"
    m = str(model or "").lower().rsplit("/", 1)[-1]
    if "gpt-oss" in m:
        return ""                        # open weights, served by anybody
    return "gpt" if re.search(r"(?:^|[^a-z])gpt|chatgpt|codex|^o[1-9](?:\b|-)", m) else ""


# who asks for these is paid by the token, whatever model it is
_METERED = re.compile(r"(?:^|\.)(?:anthropic\.com|openai\.com|openai\.azure\.com|openrouter\.ai|"
                      r"amazonaws\.com|googleapis\.com|ai\.azure\.com|cognitiveservices\.azure\.com|"
                      r"ai-gateway\.vercel\.sh|models\.github\.ai)$")
_OWN = re.compile(r"(?:claude-)?(?:opus|sonnet|haiku|fable|mythos)\b|claude-\d|"
                  r"gpt-(?:3\.5|[4-9]|\d\d)|chatgpt|codex|o[1-9](?:-|$)")
_LOCAL = re.compile(r"\d+b\b|distill|4all|gguf|\bq\d|gemma|qwen|llama|mistral|alpaca|vicuna|"
                    r"\bopen\b|opus-mt")


def host_of(b: Any) -> str:
    from urllib.parse import urlsplit
    try:
        return (urlsplit(str(getattr(b, "url", "") or "").strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def metered(b: Any) -> bool:
    """Is this the address of a service that is paid by the token, whatever it was saved as? At
    Amazon only Bedrock is: anybody can run a server of their own there."""
    h = host_of(b)
    return bool(_METERED.search(h)) and (not h.endswith("amazonaws.com") or "bedrock" in h)


def _bare(model: str) -> str:
    return re.sub(r"^(?:[a-z]{2,6}\.)?anthropic\.", "", str(model or "").lower().rsplit("/", 1)[-1])


def own_name(model: str) -> bool:
    """Is this a model of Claude's or ChatGPT's own, and none that is only named after one?"""
    m = _bare(model)
    return bool(_OWN.match(m)) and not _LOCAL.search(m)


def named_after(model: str) -> bool:
    """A local model with another's name in its own (`Qwen3-14B-Claude-Distill`)."""
    return bool(_LOCAL.search(_bare(model)))


def disguised(model: str, backend: Any) -> str:
    """The provider whose own model this is ("" = none) although nothing says how its backend's
    calls are paid: it is set up as one that costs nothing, or as some other server. That can be
    a proxy in front of a plan. The owner's `no_plan` says that it is none."""
    if backend is None or takes_plan(backend) or getattr(backend, "no_plan", False):
        return ""
    return provider(_bare(model)) if own_name(model) and not _METERED.search(host_of(backend)) else ""


def account_provider(account: str) -> str:
    """The same for an account of ug_weekly ("<backend>:<its provider>")."""
    tail = account.rpartition(":")[2]
    return "claude" if tail.startswith("claude") else \
        "gpt" if tail.startswith(("codex", "openai", "chatgpt")) else ""


def cache_alarm_id(backend: str, p: str) -> str:
    """The alarm about history read again; a backend can serve models of several providers."""
    return f"cache:{backend}" + ("" if p == "claude" else f"|{p or 'other'}")


def alarm_backend(aid: str) -> str:
    kind, _, what = aid.partition(":")
    return what.rpartition("|")[0] or what if kind == "cache" else what.rpartition(":")[0]


def by_cache(row: dict) -> bool:
    """Has this stop, or this permission to go on, to do with a prompt cache that does not work? A
    row of a version that did not write it down counts as one that has."""
    if not row:
        return False
    if "kind" not in row:                                # allow:<provider>
        return bool(row.get("cache", row.get("how") == "override"))
    return row["kind"] == "cache" or bool(row.get("unchecked")) or any(
        i.startswith("cache:") for i in (row.get("alarm") or "", *row.get("beside", ["cache:"]),
                                         *(x.get("id") or "cache:" for x in row.get("also") or [])))


def confirm_text(p: str) -> str:
    return f"Let {PROVIDERS[p]} go on without a check"


def held(why: str, p: str = "claude") -> str:
    """The answer a stopped call gets."""
    who = PROVIDERS[p]
    # (the words in brackets are read by programs. A coordinator before v0.181.403 knows
    # "budget_denied" and the time, also when its client hands on the text alone)
    return (f"{who} is stopped: {why} (usage_hold; budget_denied, reset_seconds 1800). This "
            f"session keeps its work and waits until the owner lets {who} go on")


# --------------------------------------------------------------------------- who may

def owner_proof(cfg, headers: dict, svc=None) -> dict:
    """What client_auth notes about a request with PROOF_HEADER, on a router without users: the
    name of the admin key that was typed again, or that it was no admin key."""
    from .client_auth import identify
    from .orchestration import get_registry
    c, _ = identify(cfg, {"authorization": "Bearer " + str(headers.get(PROOF_HEADER) or "")})
    reg = get_registry()
    ok = bool(c) and "admin" in c["scopes"] and not _NO_PROOF & set(c["scopes"]) \
        and bool(getattr(cfg.client_auth, "protect_admin", False)) \
        and not c.get("projects") \
        and not (reg is not None and reg.binds(c["client_id"]))     # a coordinator's own key
    if ok and svc is not None:                                   # nor one that a program made (key_makers.py)
        from .key_makers import by_program as made_by_program
        ok = not made_by_program(svc, c["client_id"])
    return {"owner_proof": f"the admin key '{c['client_id']}'"} if ok else {"owner_proof_wrong": True}


def the_owner() -> str:
    """Who proves in this request to be the router's owner ("" = nobody): an admin's own sign-in,
    or the admin key typed again for it (`owner_proof`). A key that is only sent along, also one
    that signed in on the page, a session, the chats (Full admin too) and a tool are none."""
    from . import client_auth
    if BY_TOOL.get():
        return ""                        # a chat's call, also behind a card the admin confirmed
    c = client_auth.current()
    user = str(c.get("user") or "")
    if c.get("full_admin_chat") or c.get("internal"):
        return ""
    if not c.get("users_on") and c.get("owner_proof"):
        return str(c["owner_proof"])
    if not c.get("via_cookie") or c.get("role") != "admin" or not user \
            or user.startswith("key:"):
        return ""
    return user


def who_may(cfg) -> dict:
    """What proves the owner on this router: {code, need}."""
    from . import client_auth
    if getattr(getattr(cfg, "users_auth", None), "enabled", False):
        return {"code": "sign_in_needed", "need": (
            "only an admin who signed in with their name and password on this page can do this "
            "(Access -> Users): no key, session or chat can")}
    if getattr(getattr(cfg, "client_auth", None), "protect_admin", False):
        return {"code": "admin_key_needed", "need": (
            "that is not an admin key of this router, or it is one that a coordinator uses or a program made. "
            f"Without another one, run on the router's own machine: {COMMAND} --new-key" if client_auth.current().get(
                "owner_proof_wrong") else "only the owner can do this: the page asks for the admin "
            "key again, for this one step. No session or chat can")}
    return {"code": "protect_first", "need": (
        "protect the page first: make a key with the admin scope and tick 'protect the web UI' "
        "(Access -> Clients & Keys), or switch on users (Access -> "
        "Users). Until then the router cannot tell the owner from a program")}


async def typed_again(request, svc, secret: Any) -> str:
    """The owner's name, when the password that came with this very request is theirs: of the admin
    who is signed in, or, without users, an admin key. Never one that is sent along, and never for a
    tool, a chat or a session. A wrong one counts as a wrong try to sign in, and makes wait like one."""
    from starlette.concurrency import run_in_threadpool

    from . import client_auth, users as U
    cfg, c, addr = svc.config_store.config, client_auth.current(), U.peer(request)
    who, store = who_may(cfg), U.store_svc(svc)
    secret = secret if isinstance(secret, str) else ""
    if who["code"] == "protect_first" or BY_TOOL.get() or c.get("full_admin_chat") \
            or c.get("internal") or c.get("project_id"):
        raise StopError(who["need"], who["code"], 403)
    if who["code"] == "sign_in_needed":
        name = the_owner()
        if not name:
            raise StopError(who["need"], who["code"], 403)
        if not U._secure(request) and not U._ua(request).allow_http_login:
            raise StopError("this router takes no password over plain HTTP: open the page over HTTPS",
                            "https_only", 403)
        async with U._login_slots():
            await run_in_threadpool(store.again, name, secret, addr)
        return name
    tries = (f"a:{U.limit_key(addr)}",)
    mark = store._begin(tries)
    got = owner_proof(cfg, {PROOF_HEADER: secret.strip()[:512]}, svc)
    if not got.get("owner_proof"):
        raise U.UserError("that is not an admin key of this router, or it is one that a coordinator "
                          "uses or a program made", "wrong_password", 403)
    store._ok(tries, mark)
    return got["owner_proof"]


def takes_plan(b: Any) -> str:
    """How a Claude plan's usage is read behind this backend: "meridian", "cliproxy", "other" (a
    subscription of another kind), or "" for one that is no subscription."""
    from .pool.protocols import anthropic_address
    kind = getattr(b, "type", "")
    if kind == "anthropic-compatible":
        return "meridian"
    if kind == "anthropic-api":
        return "" if anthropic_address(getattr(b, "url", "")) else "meridian"
    if getattr(b, "effective_flavor", None) == "cliproxyapi":
        return "cliproxy"
    return "other" if getattr(b, "is_subscription", False) else ""


def usage_root(url: str) -> str:
    """The address the usage is asked at: without the /v1 of the other dialect."""
    return re.sub(r"/v1/?$", "", str(url or "").rstrip("/"))


def claude_backends(svc) -> list:
    """The pool's backends in front of a Claude plan whose usage Meridian tells, whatever their
    type says."""
    from .usage_guard import claude_model
    return [s for s in (getattr(svc.pool, "backends", None) or {}).values()
            if takes_plan(s.config) == "meridian"
            or (takes_plan(s.config) == "other"
                and any(claude_model(m) for m in getattr(s, "models", None) or []))]


def plan_cutoffs(cfg) -> dict:
    from .guardrails import effective_cutoff
    return {b.name: effective_cutoff(cfg, b.name) for b in cfg.backend_pool.internal.backends
            if takes_plan(b)}


# (setting, does a higher value allow more?)
_GUARD_UP = {"daily_share_pct", "cache_share_pct", "cache_fresh_tokens", "cache_min_calls",
             "runout_from_pct", "again_after_pct", "trial_calls", "watch_pct", "watch_tokens",
             "reading_gap_minutes", "local_fresh_tokens"}
_GUARD_DOWN = {"enabled", "pace_alarm", "cache_window_minutes", "watch_minutes"}
# ChatGPT's own limits, and Claude's, which holds for ChatGPT too while its own is not set. Always
# compared by what holds for ChatGPT, never by what is written down
GPT_LIMITS = {"gpt_daily_share_pct": "daily_share_pct", "gpt_runout_from_pct": "runout_from_pct"}


def gpt_limit(guard: dict, key: str) -> Any:
    own = guard.get(key)
    return guard.get(GPT_LIMITS[key]) if own is None else own


def _reads(cfg, b) -> tuple:
    """How a backend's plan is watched: (does a call cost something, how its usage is read)."""
    from .budget import is_paid
    return is_paid(b), takes_plan(b)


def loosens(old, new, kept: Optional[dict] = None, own: Optional[dict] = None) -> str:
    """What about the subscriptions' limits this new configuration would allow that the old one
    does not ("" = nothing). `kept` = the owner's cutoffs, also of backends that are gone; `own` = the
    limits of single Claude accounts (claude_accounts.own_limits)."""
    from .claude_accounts import OWN_LIMITS, key_of, own_of
    a, b = old.usage_guard, new.usage_guard
    for k in type(b).model_fields:
        x, y = getattr(a, k), getattr(b, k)
        if (k in _GUARD_UP and y > x) or (k in _GUARD_DOWN and y < x):
            return f"usage_guard.{k}"
    if a.when_stopped == "wait" and b.when_stopped != "wait":        # other models are used up then
        return "usage_guard.when_stopped"
    a, b = a.model_dump(), b.model_dump()
    for k in GPT_LIMITS:
        if gpt_limit(b, k) > gpt_limit(a, k):
            return f"usage_guard.{k}"
    before, after = plan_cutoffs(old), plan_cutoffs(new)
    kept = kept or {}
    lowest = min(before.values(), default=min(kept.values(), default=None))
    for name, pct in after.items():          # a new or renamed one gets no more than the others
        was = before.get(name, kept.get(name, lowest))
        if was is not None and pct > max(was, (RESTORES.get() or {}).get(name, 0)):
            return f"the cutoff of {name}"
    olds = {b.name: b for b in old.backend_pool.internal.backends}
    roots = {usage_root(b.url): b for b in olds.values() if takes_plan(b)}
    for b in new.backend_pool.internal.backends:
        # the same server as one that costs nothing, or whose usage nobody reads any more
        was_b = olds.get(b.name) or roots.get(usage_root(b.url))
        if was_b is not None and any(x and not y for x, y in zip(_reads(old, was_b),
                                                                 _reads(new, b))):
            return f"the kind of {b.name}"
        same = olds.get(b.name)
        if b.no_plan and not (same is not None and same.no_plan
                              and usage_root(same.url) == usage_root(b.url)):
            return f"'no subscription behind it' of {b.name}"
        # v0.181.425: whose usage is read for it, by the account and not by the connection's name. One that is
        # new is judged by the figures of the profile it uses
        if takes_plan(b) and (b.usage_profile or "") not in (
                {x.usage_profile or "" for x in olds.values() if key_of(x) == key_of(b)} or {""}):
            return f"the profile whose usage is read for {b.name}"
        for k in ("daily_share_pct", "runout_from_pct") if takes_plan(b) else ():
            was, now = (getattr(same, k, None) if same is not None else None), getattr(b, k, None)
            was = getattr(old.usage_guard, k) if was is None else was
            if (getattr(new.usage_guard, k) if now is None else now) > was:
                return f"the {k} of {b.name}"
        for k in ("call_budget_5h", "call_budget_daily") if takes_plan(b) == "other" else ():
            x, y = getattr(was_b, k, None), getattr(b, k)
            had = getattr(was_b, "call_budget_5h", None) or getattr(was_b, "call_budget_daily", None)
            if (x and (not y or y > x)) or (y and not had):      # nobody can read it: its guard
                return f"the call budget of {b.name}"
    was_own, had = own_of(old), {key_of(b) for b in olds.values()}      # an account keeps its own under any name
    for key, now in own_of(new).items():
        for k in OWN_LIMITS:
            low = [x[k] for x in (was_own.get(key) or {}, (own or {}).get(key) or {}) if x.get(k) is not None]
            if low and (getattr(new.usage_guard, k) if now.get(k) is None else now[k]) > min(low) \
                    and (key not in had or was_own.get(key) != now):
                return f"the {k} of a Claude account"
    for k in ("usage_profile", "quota_path"):
        if getattr(new.meridian, k, None) != getattr(old.meridian, k, None):
            return f"meridian.{k}"
    if old.backend_pool.mode == "internal" and new.backend_pool.mode != "internal" and (
            before or kept or any(_reads(old, b)[0] for b in olds.values())):
        return "backend_pool.mode"       # another pool has no cutoffs and no readings
    if new.backend_pool.paid_may_take_over and not old.backend_pool.paid_may_take_over:
        return "backend_pool.paid_may_take_over"
    if old.users_auth.enabled and not new.users_auth.enabled:
        return "the sign-in of users"    # (a key alone would count as the owner afterwards)
    if old.subscription_usage.fail_closed and not new.subscription_usage.fail_closed:
        return "subscription_usage.fail_closed"
    for k in ("conserve_premium_at", "conserve_strong_at", "conserve_fable_at"):
        if getattr(new.meridian, k) > getattr(old.meridian, k):
            return f"meridian.{k}"
    if new.meridian.min_window_fraction < old.meridian.min_window_fraction:
        return "meridian.min_window_fraction"
    if old.meridian.usage_credits == "never" and new.meridian.usage_credits != "never":
        return "meridian.usage_credits"
    return ""


def by_program(cfg) -> bool:
    """Is this request a coordinator's, a session's or a chat's, on a page that is protected and
    without users? It can hold the admin scope, and still nothing it makes may pass as the owner."""
    from . import client_auth
    from .orchestration import get_registry
    c, reg = client_auth.current(), get_registry()
    return bool(c) and not cfg.users_auth.enabled and cfg.client_auth.protect_admin and bool(
        BY_TOOL.get() or c.get("full_admin_chat") or c.get("internal")
        or _NO_PROOF & set(c.get("scopes") or [])
        or (reg is not None and reg.binds(c.get("client_id") or "")))


def _new_proof(old, new) -> str:
    """What a program would change here to pass as the owner afterwards ("" = nothing)."""
    if not by_program(old):
        return ""
    if not new.client_auth.protect_admin:
        return "the protection of the page"
    if new.users_auth.enabled:
        return "the sign-in of users"
    a, b = ({k.name: (k.key, k.key_hash) for k in x.clients
             if k.enabled and "admin" in k.scopes and not _NO_PROOF & set(k.scopes)}
            for x in (old, new))
    return next((f"the admin key '{n}'" for n in b if b[n] != a.get(n)), "")


def proof_need(what: str) -> str:
    return (f"{what} would prove who the owner is, and this key is one that a coordinator, a "
            "session or a chat uses. Use an admin key without the orchestration scope. When there "
            f"is none, run on the router's own machine: {COMMAND} --new-key. For ten minutes this "
            "page can then make one")


def guard_save(old, new, kept: Optional[dict] = None, keys_open: bool = False,
               own: Optional[dict] = None) -> None:
    """ConfigStore.save asks here before it writes: a looser limit needs the owner. `keys_open`:
    the command on the router's machine let the next minutes make an admin key."""
    if the_owner():
        return
    what = loosens(old, new, kept, own)
    if what:
        who = who_may(old)
        raise UsageLimitRefused(f"{what} guards the subscriptions: {who['need']}", who["code"])
    from .user_access import raised
    if what := raised(old, new):                                           # v0.181.426
        who = who_may(old)
        raise UsageLimitRefused(f"{what}: {who['need']}", who["code"])
    a, b = getattr(old, "updates", None), getattr(new, "updates", None)     # v0.181.404
    if b is not None and b.auto and (a is None or not a.auto or a.auto_at != b.auto_at):
        who = who_may(old)
        raise UsageLimitRefused(f"the router installing releases by itself: {who['need']}", who["code"])
    if getattr(getattr(old, "owner_tools", None), "enabled", False) and _places(old) != _places(new):
        who = who_may(old)                                                 # v0.181.407
        raise UsageLimitRefused(f"where alerts go, while the Owner seat is on: {who['need']}", who["code"])
    what = "" if keys_open else _new_proof(old, new)
    if what:
        raise UsageLimitRefused(proof_need(what), "own_key_needed")


def _places(cfg) -> list:
    a = getattr(cfg, "alerts", None)
    return [getattr(a, "enabled", True), getattr(a, "page_url", ""),
            *(w.model_dump(exclude={"webhook_token"}) for w in getattr(a, "ways", None) or [])]


# --------------------------------------------------------------------------- what is automated

def automated(ctx=None) -> bool:
    """Does this call run by itself (and not for a person who waits for it)? `ctx` = the
    ledger's; without one, the request's."""
    from . import client_auth, request_context
    if UNATTENDED.get():
        return True
    c = client_auth.current()
    project = getattr(ctx, "project_id", "") or c.get("project_id") or ""
    if project:
        return (getattr(ctx, "work_task_id", "") or c.get("work_task_id")) != ASSISTANT
    if "orchestration" in (c.get("scopes") or []):
        return True
    if c.get("client_id") == "foundry:health":
        return False                     # one word, to see whether the backend answers
    if not (getattr(ctx, "request_id", "") or request_context.request_id()):
        return True                      # no request: the router's own timed work
    # a sub-agent nobody has bound yet: one of its headers names the bound session it is from
    from .orchestration import get_registry
    reg = get_registry()
    if reg is None:
        return False
    heads = request_context.client_headers() or {}
    for h in (*client_auth.SESSION_FALLBACK_HEADERS, "x-parent-session-id"):
        # (a user's own header is kept as "user:<name>:<id>")
        b = reg.lookup(str(heads[h]).rsplit(":", 1)[-1]) if heads.get(h) else None
        if b and b.get("project_id") and b.get("task_id") != ASSISTANT:
            return True
    return reg.binds(c.get("client_id") or "")       # a coordinator's key, whatever its scopes


# --------------------------------------------------------------------------- the stop

class StopRules:
    """UsageGuard's stop. The host gives db, svc, clock, cfg, _lock, _get, _put, alarms, pace,
    _calls, _start and _end."""

    def _drop(self, key: str) -> None:
        self.db.execute("DELETE FROM ug_state WHERE key=?", (key,))

    def _note(self, actor: str, what: str, detail: str = "") -> None:
        self.db.execute("INSERT INTO ug_log (ts, actor, what, detail) VALUES (?,?,?,?)",
                        (self.clock(), actor[:80], what[:200], detail[:4000]))
        self.db.log_event("warning", "usage_guard", f"{what} ({actor})"[:300], detail[:1000])

    def stop(self, p: str = "claude", a: Optional[str] = None) -> dict:
        """The stop of this provider that is on, or {}: of the account `a`, or without one the first there
        is. What one connection is held by: claude_accounts.stop_on."""
        by = self._by("stop", p) if p and self.cfg.enabled else {}
        if a is None or p != "claude":
            a = next(iter(by), "")
        elif a not in by:
            a = ALL
        return {**by[a], "account": a} if a in by else {}

    def stops(self) -> list[dict]:
        return [{**s, "account": a, "name": self.who(p, a)} for p in PROVIDERS
                for a, s in (self._by("stop", p) if self.cfg.enabled else {}).items()]

    def _why(self, s: dict) -> str:
        """The reason, with the account when there are several. ("Claude is stopped: " stays in front of
        it: coordinators read that.)"""
        who = self.who(s["provider"], s.get("account") or "")
        return s["why"] + (f" on {who[len(PROVIDERS[s['provider']]) + 2:-1]}" if who != PROVIDERS[s["provider"]] else "")

    def hold(self, p: str = "", name: Optional[str] = None) -> dict:
        """{hold, reason, since}: is this provider ("" = any) stopped for what runs by itself? With a
        connection's name: is this one?"""
        on = [s for s in self.stops() if not p or s["provider"] == p] if name is None else \
            [s for s in [self.stop_on(name, p)] if s]
        return {"hold": bool(on), "reason": "; ".join(
                    f"{PROVIDERS[s['provider']]} is stopped: {self._why(s)}" for s in on),
                **({"since": on[0]["since"], "state": on[0]["state"], "account": on[0].get("account") or ""}
                   if on else {})}

    def holds_call(self, ctx) -> str:
        """Why the ledger refuses this call ("" = it does not). The last gate, for every way a
        call can take; nothing has been sent yet."""
        p, name = provider(ctx.model), getattr(ctx, "backend", "") or ""
        if not p or not self.cfg.enabled or _CHECKING.get() or not (automated(ctx) or KEEPS_TO_STOP.get()):
            return ""
        if getattr(ctx, "paid", True) is False:
            s = (getattr(self.svc.pool, "backends", None) or {}).get(name)
            if s is None or not disguised(ctx.model, s.config):
                return ""
        self.judge_trial(name, p)
        s = self.stop_on(name, p)
        if s:
            return held(self._why(s), p)
        return held(NO_READING, p) if self.unguarded(name, p) else ""

    def refusal(self, persona: dict) -> str:
        """The same before a route is chosen: "" also when a later model of the persona's list may
        take the call (usage_next.way decides which). A session pinned to a route is judged by it."""
        from .orchestration import current_pinned_route
        if not self.cfg.enabled or not automated():
            return ""
        pin = current_pinned_route()
        h = self._route_hold((pin["backend"], pin["model"])) if pin else self.hold_for(persona)
        if h["hold"] and not pin and self._others(persona):
            return ""
        return held(h["reason"].split(": ", 1)[-1], h["provider"]) if h["hold"] else ""

    def _route_hold(self, route: tuple) -> dict:
        from .budget import is_paid
        (name, model), p = route, provider(route[1])
        s = (getattr(self.svc.pool, "backends", None) or {}).get(name)
        if not p or (s is not None and not is_paid(s.config)
                     and not disguised(model, s.config)):
            return {"hold": False, "reason": ""}
        h = {**self.hold(p, name), "provider": p}
        if not h["hold"] and self.cfg.enabled and self.unguarded(name, p):
            return {"hold": True, "provider": p,
                    "reason": f"{PROVIDERS[p]} is stopped: {NO_READING}"}
        return h

    def hold_for(self, persona) -> dict:
        """hold() for a session of this persona (its name or row): only one whose first route is
        a model of a stopped provider is held. Whether another one goes on: usage_next.py."""
        p = persona if isinstance(persona, dict) else self.svc.personas.get(persona)
        routes = self._routes(p) if p and self.cfg.enabled else []
        return self._route_hold(routes[0]) if routes else {"hold": False, "reason": ""}

    def _others(self, persona: dict) -> bool:
        """Has this call somebody else to go to: a model on the list that is not held, or the one
        its session was passed on to?"""
        from .usage_next import _who
        row = self._row(_who()[0], persona.get("virtual_name") or "")
        return any(not self._route_hold(r)["hold"] and (self._goes_on(persona) or (
            row is not None and r[1] == row["model"])) for r in self._routes(persona))

    def hold_any(self) -> dict:
        """Is anything stopped, a backend without figures included?"""
        h = self.hold()
        if not h["hold"] and self.cfg.enabled and any(self.unguarded(n, p)
                                                      for n, p in self.plans()):
            return {"hold": True, "reason": NO_READING}
        return h

    # ------------------------------------------------------------------ it starts

    def _allowed(self, p: str, acct: str, aid: str) -> bool:
        """Was it let go on although this alarm is on? A cache alarm after a passed check is new
        trouble; a pace stays high for a day."""
        a = self._allow(p, acct)
        return bool(a) and (a.get("how") == "override" or not aid.startswith("cache:"))

    def _trip(self, p: str, a: str, kind: str, aid: str, title: str, detail: str) -> None:
        """`a` = the account it is about ("*" = all of Claude)."""
        now, who = self.clock(), self.who(p, a)
        sid, taken = int(now), {s.get("id") for s in self._by("stop", p).values()}
        while sid in taken:              # two accounts in one second: the page tells them apart by it
            sid += 1
        key = f"usage_stop:{p}:{sid}"
        # (let go on although the cache did not work, and stopped again: still no matter of speed)
        unchecked = by_cache(self._allow(p, a))
        beside = self._cache_now(p, a) + [x["id"] for x in self._alarms_of(p, a) if x["id"] != aid]
        self._set_allow(p, a, None)
        stop = {
            "id": sid, "provider": p, "account": a, "state": "stopped", "since": now, "kind": kind,
            "why": WHY[kind], "backend": alarm_backend(aid), "alarm": aid, "title": title,
            "detail": detail, "also": [], "beside": beside, "unchecked": unchecked,
            "alerts": [key], "evidence": {}, "cause": {},
            "check": {}, "used": self._used(p, a)}
        self._set_stop(p, a, stop)
        self._note("router", f"{who} is stopped: {WHY[kind]}", f"{title}. {detail}")
        how = HOW
        try:
            if not self.long_way(stop) and who_may(self.svc.config_store.config)["code"] != "protect_first":
                how = HOW_QUICK
        except Exception:                                        # noqa: BLE001 (the alert goes out)
            log.warning("whether %s can go on in one step is not known", who, exc_info=True)
        self.svc.control.raise_alert(key, "usage", "critical", f"{who} is stopped: {title}",
                                     detail + self.figures_age(p, a) + STOPPED.replace(
                                         "{who}", who).replace("{how}", how) + (
                                         self.next_account(p, a) or self.takes_over(p) or WAITS.replace("{who}", who)),
                                     {"facts": self.facts(p, aid)})

    def _used(self, p: str, a: str = "") -> dict:
        return {n: v["used"] or 0 for n, v in self._pace_of(p, a).items()}

    def _alarms_of(self, p: str, a: str) -> list[dict]:
        """The alarms that are on about this account, and those that belong to none ("*": only these)."""
        return [x for x in self.alarms() if x.get("provider") == p
                and (p != "claude" or self.alarm_account(p, x["id"]) in (a, ALL))]

    def next_account(self, p: str, a: str) -> str:
        """For the alert of a stop: the Claude account that goes on."""
        n = self.free_account() if p == "claude" and a != ALL and self.passes_on() else ""
        only = [q for q, name in self.pinned() if self.mine(p, a, name)] if n else []
        return n and (f" The work goes on with {self.who(p, n)}." + (
            f" These personas use only {self.label(a)} and wait or go on with their next model: "
            f"{', '.join(only[:12])}." if only else ""))

    def judge_stop(self) -> None:
        for p in PROVIDERS:
            # (what belongs to no account first: it stops them all by one stop)
            loose = [ALL] if any(self.alarm_account(p, x["id"]) == ALL for x in self.alarms()
                                 if x.get("provider") == p) or ALL in self._by("allow", p) else []
            for a in dict.fromkeys([*loose, *self.judged(p)]):
                self._judge_stop(p, a)

    def _judge_stop(self, p: str, acct: str) -> None:
        """Once a minute, after the alarms were judged: stop when this provider was let go on and
        that is used up, and when an alarm is on that nobody has let go on."""
        if self.stop(p, acct):
            return
        on = self._alarms_of(p, acct)
        allow, who = self._allow(p, acct), self.who(p, acct)
        if not allow:
            if on:                       # (the guard was off while it started)
                self._trip(p, acct, on[0]["id"].partition(":")[0], on[0]["id"], on[0]["title"],
                           on[0]["detail"])
            return
        now, used, base = self.clock(), self._used(p, acct), dict(allow.get("used") or {})
        low = {a: min(base.get(a, u), u) for a, u in used.items()}      # a new week, a new account
        if {**base, **low} != base:
            base.update(low)
            self._set_allow(p, acct, {**allow, "used": base})
        more = max(((u - base[a], a) for a, u in used.items()), default=(0.0, ""))
        if allow.get("how") == "resumed" and now < float(allow.get("until") or 0):
            if more[0] >= self.cfg.watch_pct:
                self._trip(p, acct, "watch", f"daily:{more[1]}",
                           f"{more[0]:g}% of the week used since {who} was let go on",
                           f"In the first {self.cfg.watch_minutes} minutes after a resume the "
                           f"limit is {self.cfg.watch_pct:g}%. " + self.through(
                               more[1].rpartition(":")[0], p))
            return
        most = float(allow.get("pct") or self.cfg.again_after_pct)      # (pct: a quick unlock's own)
        over = more[0] >= most
        if not on:
            if allow.get("how") not in ("override", "quick") or now - float(allow["ts"]) >= 86400:
                return self._set_allow(p, acct, None)
            if over:                     # let go on without a check: the share counts by itself
                self._trip(p, acct, "watch", f"daily:{more[1]}", f"{more[0]:g}% of the week used since "
                           f"{who} was let go on without a check", "Its limit for the first day is "
                           f"{most:g}%. " + self.through(
                               more[1].rpartition(":")[0], p))
            return
        a, again = on[0], False
        for x in on:                     # no weekly figures, or not of this backend: the tokens
            name = alarm_backend(x["id"])
            s = (getattr(self.svc.pool, "backends", None) or {}).get(name)
            if not over and x["id"].startswith("cache:") and (
                    not used or s is None or not takes_plan(s.config)) \
                    and self._again_since(name, p, float(allow["ts"])) >= max(
                        1, self.cfg.cache_fresh_tokens):
                a, over, again = x, True, True
        if over:
            self._trip(p, acct, a["id"].partition(":")[0], a["id"], a["title"],
                       f"Since {who} was let go on, " + ("as much history was read again as before. "
                       if again else f"a further {more[0]:g}% of the week was used. ")
                       + a["detail"])

    def _again_since(self, name: str, p: str, ts: float) -> int:
        s = (getattr(self.svc.pool, "backends", None) or {}).get(name)
        return sum(c["fresh"] for c in self._calls(s.config, self.clock(), ts, 86400)
                   if c["again"] and provider(c["model"]) == p) if s else 0

    # ------------------------------------------------------------------ on trial

    def note_settings(self, trial: bool = True) -> None:
        """Compare every backend that costs something and persona route with what was seen last: a new or
        changed one is on trial. Called when the configuration was saved and once a minute."""
        if not self.cfg.enabled:
            return
        now, last = self.clock(), float(self._get("noted").get("ts") or 0)
        for name, b in self._saved_backends().items():
            seen = self._get(f"seen:{name}")
            sig = settings_sig(b)
            if seen.get("sig") == sig:
                continue
            if seen.get("sig"):
                for p in (*PROVIDERS, ""):
                    self._end(cache_alarm_id(name, p), f"{name}: its settings were changed",
                              "Calls from now on are judged anew.")
                seen["from"] = now
            seen["sig"] = sig
            if trial:
                seen["trial"] = {"from": float(seen.get("from") or 0),
                                 "why": "new settings" if seen.get("from") else "a new backend"}
            self._put(f"seen:{name}", seen)
        # v0.181.404: another version of the router can change how calls are cached, too
        from . import __version__
        if self._get("version").get("v") != __version__:
            for name in self._saved_backends() if trial else ():
                if not self._get(f"seen:{name}").get("trial"):
                    self.put_on_trial(name, now, f"the router is v{__version__} now")
            self._put("version", {"v": __version__})
        rows = self.svc.personas.list() if getattr(self.svc, "personas", None) else []
        was, sigs = self._get("personas"), {}
        for p in rows:
            sigs[p["virtual_name"]] = json.dumps([p.get(k) for k in (
                "backend", "routing", "model_allowlist", "pinned_models", "reasoning_effort",
                "enabled")], default=str)
        if was and trial:
            from .quota_gate import persona_routes
            for p in rows:
                if was.get(p["virtual_name"]) == sigs[p["virtual_name"]] or not p.get("enabled"):
                    continue
                for name, model in persona_routes(self.svc, p):
                    if provider(model):
                        # (saved since the last look, a minute ago at most)
                        self.put_on_trial(name, max(last, now - 60),
                                          f"the route of {p['virtual_name']} was changed")
        if sigs != was:
            self._put("personas", sigs)
        self._put("noted", {"ts": now})

    def note_cutoffs(self, before: Any = None) -> None:
        """Remember per backend the cutoff its owner set last (`ok`), or
        what was in force when this was first looked at. A saving mode lowers the one in force
        and not this one; when it ends, budget_caps.py goes back to it and never above.
        `before` = the cutoffs before the save that was made just now."""
        own = before is not None and the_owner() and RESTORES.get() is None
        cfg = self.svc.config_store.config
        for name, pct in (plan_cutoffs(cfg) if hasattr(cfg, "backend_pool") else {}).items():
            r = self._get(f"cut:{name}")
            if not r:
                self._put(f"cut:{name}", {"ok": max(pct, self._document_cutoff(name)),
                                          "now": pct})
            elif own and before.get(name) != pct:
                self._put(f"cut:{name}", {"ok": pct, "now": pct})
            elif r["now"] != pct:
                self._put(f"cut:{name}", {**r, "now": pct})

    def _document_cutoff(self, name: str) -> float:
        """The Router settings document's cutoff: a saving mode may be on already."""
        try:
            doc = (self.svc.automation.deployed("_router") or {}).get("doc") or {}
            return float(((doc.get("settings") or {}).get("backends") or {})[name]["cutoff_pct"])
        except Exception:                                        # noqa: BLE001
            return 0.0

    def open_keys(self, actor: str) -> None:
        self._put("keys_open", {"until": self.clock() + KEYS_OPEN_S})
        self._note(actor, "a new admin key may be made for ten minutes")
        self.svc.control.raise_alert(
            f"usage_keys_open:{int(self.clock())}", "usage", "warning",
            "A new admin key may be made for ten minutes",
            "The command on the router's own machine allowed it. Any key with the admin scope can "
            "make one in this time.", {})

    def keys_open(self) -> bool:
        return self.clock() < float(self._get("keys_open").get("until") or 0)

    def owner_cutoffs(self) -> dict:
        """{backend: the cutoff its owner set last}, also of backends that are gone."""
        return {r["key"][4:]: float(self._get(r["key"]).get("ok") or 0) for r in self.db.query(
            "SELECT key FROM ug_state WHERE key LIKE 'cut:%'")}

    def owner_cutoff(self, name: str) -> float:
        return float(self._get(f"cut:{name}").get("ok") or 0)

    def set_owner_cutoff(self, name: str, pct: float) -> None:
        now = plan_cutoffs(self.svc.config_store.config).get(name, pct)
        self._put(f"cut:{name}", {"ok": pct, "now": now})

    def _saved_backends(self) -> dict:
        """As the configuration has them now: right after a save the pool still has the old."""
        from .budget import is_paid
        pool = getattr(self.svc.config_store.config, "backend_pool", None)
        if pool is None:
            return self._backends()
        return {b.name: b for b in pool.internal.backends if b.enabled and is_paid(b)}

    def put_on_trial(self, name: str, from_ts: float, why: str, until: float = 0) -> None:
        seen = self._get(f"seen:{name}")
        old = seen.get("trial") or {}
        self._put(f"seen:{name}", {**seen, "trial": {
            "from": max(from_ts, float(seen.get("from") or 0)), "why": why,
            "until": max(until, float(old.get("until") or 0))}})

    def judge_trial(self, name: str, p: str) -> dict:
        """A backend on trial is judged before each call: after `trial_calls` follow-up calls
        (twice as many for ChatGPT, whose cache may miss one), or, in the first time after a
        resume, after `watch_tokens` read again."""
        cfg = self.cfg
        t = self._get(f"seen:{name}").get("trial") if name else None
        s = (getattr(self.svc.pool, "backends", None) or {}).get(name)
        if not t or s is None or self.stop_on(name, p) \
                or self._get(f"alarm:{cache_alarm_id(name, p)}").get("on"):
            return {}                    # (one that is on and let go on is judge_stop's)
        newest = self.db.reader().query_one(
            "SELECT MAX(ts) AS ts FROM perf_samples WHERE backend=?", (name,))
        state = (json.dumps(t), (newest or {}).get("ts"))
        if self._judged.get((name, p)) == state or not self._lock.acquire(blocking=False):
            return {}                    # nothing new, or somebody else is judging right now
        try:
            self._judged[(name, p)] = state
            now = self.clock()
            calls = [c for c in self._calls(s.config, now, float(t["from"]),
                                            86400 if t["from"] else None)
                     if provider(c["model"]) == p]
            bad = [c for c in calls if c["again"]]
            n, fresh = len(calls), sum(c["fresh"] for c in bad)
            share = 100.0 * len(bad) / n if n else 0.0
            watched, need = now < float(t.get("until") or 0), cfg.trial_calls * (1 + MISSES[p])
            if (share > cfg.cache_share_pct and n >= need) or (
                    watched and len(bad) >= 2 + MISSES[p] and fresh >= cfg.watch_tokens
                    and share > cfg.cache_share_pct / 2):
                self._alarm(name, p, s.config, {
                    "calls": n, "again": len(bad), "fresh": fresh, "share": round(share, 1),
                    "cached": sorted({c["cached"] for c in bad}),
                    "models": sorted({c["model"] for c in bad})}, f"on trial: {t['why']}")
            elif n >= 2 * need and share <= cfg.cache_share_pct / 2 and not watched:
                seen = self._get(f"seen:{name}")
                seen.pop("trial", None)
                self._put(f"seen:{name}", seen)
            return {"calls": n, "again": len(bad), "fresh": fresh}
        finally:
            self._lock.release()

    # ------------------------------------------------------------------ a backend without figures

    def unguarded(self, name: str, p: str = "claude") -> str:
        """Why nobody can tell how much of its plan with this provider is used ("" = somebody
        can, or it has none). The last figure counts for `reading_gap_minutes`."""
        from .quota_gate import _same_address
        pool = getattr(self.svc.pool, "backends", None) or {}
        s = pool.get(name)
        if s is None:
            return ""
        if any(disguised(m, s.config) == p for m in getattr(s, "models", None) or []):
            return (f"it serves {PROVIDERS[p]}'s own models and nothing says how they are paid: "
                    "set the kind that fits (Meridian, CLIProxyAPI), or tick 'no subscription "
                    "behind it' in its settings")
        kind = takes_plan(s.config)
        if not kind:
            return ""
        if p == "claude" and self.signed_out(name):
            return "it is signed out of Claude: sign in again under Backends"
        r, gap = self._get(f"reading:{p}:{name}"), self.cfg.reading_gap_minutes * 60
        if kind == "other" and not r.get("ts"):
            twin = _same_address(pool, s.config)     # a second backend before the same server
            if twin is not None and (p == "claude" or takes_plan(twin) == "cliproxy"):
                r = self._get(f"reading:{p}:{twin.name}")
            elif p == "gpt":             # nobody can read it: its call budget guards it
                return "" if s.config.call_budget_5h or s.config.call_budget_daily else (
                    "nobody can read its weekly usage: set its flavor to CLIProxyAPI with the "
                    "management key, or give it a call budget")
        if not self._tried and not r.get("tried"):
            return ""                    # nobody has asked yet: it is asked within a minute
        now = self.clock()
        if (r.get("ts") and now - r["ts"] <= gap) or (r.get("no_plan") and now - r["no_plan"] <= gap):
            return ""                    # (no_plan: when it last had no sign-in, only a key)
        if r.get("waits") and self.cfg.enabled and sum(
                x["n"] for x in self.db.query(
                    "SELECT model, COUNT(*) AS n FROM usage_events WHERE backend=? AND ts>=? AND "
                    "status='settled' GROUP BY model", (name, r["waits"]))
                if provider(x["model"]) == p) < WAITS_CALLS:
            return ""                    # a new sign-in: only a call can bring its first figures
        return str(r.get("error") or "its server names no weekly usage")

    def _keep_reading(self, name: str, p: str, now: float, used: Optional[float],
                      error: str, no_plan: bool = False, waits: bool = False, forget: bool = False,
                      five: Optional[dict] = None) -> None:
        r = {**self._get(f"reading:{p}:{name}"), "error": error[:300], "tried": now}
        if forget:                       # the ones before may have been another account's too
            r.pop("ts", None), r.pop("used", None), r.pop("five", None)
        if no_plan or not error:         # a failed look keeps the last answer for a while
            r["no_plan"] = now if no_plan else 0
            r["waits"] = (r.get("waits") or now) if waits else 0
        if used is not None:
            r.update(ts=now, used=round(used, 1), error="")
        if not error:
            r.pop("five", None)
            r.update({"five": {**five, "ts": now}} if five else {})
        self._put(f"reading:{p}:{name}", r)

    def plans(self) -> list[tuple]:
        """[(backend, provider)] of every plan that is behind a backend."""
        out = []
        for name, s in (getattr(self.svc.pool, "backends", None) or {}).items():
            kind, has = takes_plan(s.config), {provider(m) for m in getattr(s, "models", None)
                                               or []}
            hid = {disguised(m, s.config) for m in getattr(s, "models", None) or []}
            out += [(name, p) for p in PROVIDERS if p in hid or (kind and p in (
                has | {"claude"} if kind == "meridian" else has))]
        return out

    def check_readings(self) -> list[str]:
        """The backends in front of a plan without usage figures; each has an alert."""
        out = []
        for name, p in self.plans():
            key, who = f"usage_unguarded:{p}:{name}", PROVIDERS[p]
            why = self.unguarded(name, p) if self.cfg.enabled else ""
            told = self._get(f"told:{p}:{name}")
            if why:
                out.append(name)
                if not told and not (p == "claude" and self.signed_out(name)):     # (has its own alert)
                    self._put(f"told:{p}:{name}", {"ts": self.clock()})
                    self.svc.control.raise_alert(
                        key, "usage", "critical", f"{name}: {who} without a usage guard",
                        f"Its weekly usage cannot be read ({why}), so no limit can protect it. "
                        f"What runs by itself gets no {who} there until it can be read; your own "
                        "chats go on.", {"facts": {"provider": who, "connection": name}})
            elif told:
                self._drop(f"told:{p}:{name}")
                self.svc.control._resolve(key, "its usage is read again")
        return out

    # ------------------------------------------------------------------ what the router finds out

    def collect(self, p: str = "claude", a: Optional[str] = None) -> dict:
        """What the router knows by itself about the stop."""
        s, now = self.stop(p, a), self.clock()
        b = self._backends().get(s.get("backend") or "")
        out: dict = {"ts": now, "backend": {}, "cache": {}, "users": [], "changes": []}
        if b is not None:
            from .pool.protocols import anthropic_address
            out["backend"] = {"name": b.name, "type": b.type}
            if p == "claude":            # (says something about a proxy in front of a plan only)
                from .pool.caching import way
                own = anthropic_address(b.url)
                out["backend"].update(
                    address="Anthropic's own" if own else "not Anthropic's own",
                    names_conversations=None if own else bool(way(b.effective_flavor).sends))
            calls = [c for c in self._calls(b, now, now - 6 * 3600, 6 * 3600)
                     if provider(c["model"]) == p]
            bad = [c for c in calls if c["again"]]
            total = sum(c["prompt"] for c in calls)
            out["cache"] = {"calls": len(calls), "again": len(bad),
                            "fresh": sum(c["fresh"] for c in bad),
                            "cached_pct": round(100.0 * sum(c["cached"] for c in calls) / total, 1)
                            if total else None}
        out["users"] = self.users(p, a=s.get("account") or "")
        from .usage_guard import _iso
        since = _iso(now - CHANGES_S)
        try:
            out["changes"] = [
                {"ts": r["ts"], "what": ", ".join(json.loads(r["sections"] or "[]")),
                 "how": r["source"]} for r in self.db.query(
                    "SELECT ts, source, sections FROM config_versions WHERE ts >= ? "
                    "ORDER BY id DESC LIMIT 30", (since,))]
            out["changes"] += [
                {"ts": r["updated_at"], "what": f"persona {r['virtual_name']}", "how": "saved"}
                for r in self.db.query("SELECT virtual_name, updated_at FROM personas WHERE "
                                       "updated_at >= ? ORDER BY updated_at DESC LIMIT 30",
                                       (since,))]
        except Exception:                                        # noqa: BLE001
            log.warning("the changes before the stop were not read", exc_info=True)
        return out

    def users(self, p: str = "claude", hours: float = 24, top: int = 8, a: str = "") -> list[dict]:
        """Who used the most new tokens of this provider: a sprint, or a person's own chat."""
        from .usage_guard import _iso
        rows = self.db.reader().query(
            "SELECT backend, project_id, work_task_id, persona, client_id, conversation, "
            "COUNT(*) AS n, SUM(COALESCE(prompt_tokens,0) - COALESCE(cached_tokens,0)) AS fresh, "
            "SUM(COALESCE(cached_tokens,0)) AS cached, model FROM perf_samples WHERE ts >= ? "
            "GROUP BY model, backend, project_id, work_task_id, persona, client_id, conversation "
            "ORDER BY fresh DESC", (_iso(self.clock() - hours * 3600),))
        by: dict[tuple, dict] = {}
        runs = {c.name for c in getattr(self.svc.config_store.config, "clients", None) or []
                if "orchestration" in (c.scopes or [])}
        for r in rows:
            if provider(r["model"]) != p or not self.mine(p, a, r["backend"] or ""):
                continue
            client, own = r["client_id"] or "", False
            who = "/".join(x for x in (r["project_id"], r["work_task_id"]) if x)
            if not who and client.startswith("foundry:") or not (who or client):
                who = "the router's own work"
            elif not who and client in runs:
                who = "a session without a sprint"
            elif not who:
                who, own = "a chat of a person", True
            x = by.setdefault((who, client, r["persona"] or "", r["backend"] or ""), {
                "who": who, "own": own, "persona": r["persona"] or "", "client": client,
                "backend": r["backend"] or "", "sessions": 0, "calls": 0, "fresh": 0,
                "cached": 0})
            x["sessions"] += 1
            x["calls"] += r["n"]
            x["fresh"] += max(0, r["fresh"] or 0)
            x["cached"] += r["cached"] or 0
        return sorted(by.values(), key=lambda x: -x["fresh"])[:top]

    async def collect_all(self) -> None:
        """Fill in the evidence of a new stop, with what a Meridian says itself."""
        for s in self.stops():
            if not s.get("evidence"):
                await self._collect_one(s)

    async def _collect_one(self, s: dict) -> None:
        p, a = s["provider"], s["account"]
        ev = await asyncio.to_thread(self.collect, p, a)
        b = self._backends().get(s.get("backend") or "")
        if b is not None and takes_plan(b) == "meridian":
            ev["meridian"] = await meridian_says(self.svc, b)
        with self._lock:
            now = self._by("stop", p).get(a) or {}
            if now.get("id") == s["id"]:
                self._set_stop(p, a, {**now, "evidence": ev})

    # ------------------------------------------------------------------ it ends

    def _need_stop(self, p: str, a: Optional[str], *states: str) -> dict:
        """The stop of this account. Without an account only when there is just one."""
        if p not in PROVIDERS:
            raise StopError(f"provider must be one of: {', '.join(PROVIDERS)}")
        by = self._by("stop", p) if self.cfg.enabled else {}
        if not a and p == "claude" and len(by) > 1:
            raise StopError("more than one Claude account is stopped: say which one ("
                            + ", ".join(map(self.label, by)) + ")", "which_account", 409)
        s = {**by[a], "account": a} if a in by and p == "claude" else {} if a and p == "claude" else self.stop(p)
        if not s:
            raise StopError(f"{PROVIDERS[p]} is not stopped", "not_stopped", 409)
        if states and s["state"] not in states:
            raise StopError({"cause": "write down the cause first",
                             "checked": "the check has not passed yet"}[states[0]],
                            "wrong_state", 409)
        return s

    def set_cause(self, actor: str, text: str, change: str = "", p: str = "claude",
                  a: Optional[str] = None) -> dict:
        text, change = str(text or "").strip()[:2000], str(change or "").strip()[:2000]
        with self._lock:
            s = self._need_stop(p, a)
            if len(text) < 10:
                raise StopError("say in a sentence what the cause was")
            if s["kind"] != "cache" and len(change) < 10:
                raise StopError("say what you changed so that it does not happen again: fewer "
                                "agents, a fix, or a new limit")
            s.update(cause={"text": text, "change": change, "by": actor, "ts": self.clock()})
            if s["state"] == "stopped":
                s["state"] = "cause"
            self._set_stop(p, s["account"], s)
            self._note(actor, f"wrote down why {self.who(p, s['account'])} was stopped",
                       text + (f" Changed: {change}" if change else ""))
        return s

    def check_backend(self, s: dict) -> str:
        """The backend the check runs on: the stop's own, or, when that is gone, the first other
        one that serves a model of this provider."""
        pool, p = getattr(self.svc.pool, "backends", None) or {}, s["provider"]
        serves = [n for n, st in pool.items() if n in self._backends() and self.mine(p, s.get("account") or "", n)
                  and any(provider(m) == p for m in getattr(st, "models", None) or [])]
        if s.get("backend") in serves:
            return s["backend"]
        if not serves:
            raise StopError(f"no backend that is on serves a {PROVIDERS[p]} model",
                            "no_backend", 409)
        return sorted(serves)[0]

    async def run_check(self, actor: str, p: str = "claude", a: Optional[str] = None) -> dict:
        """The trial conversation. Its follow-up calls must read the history from the cache."""
        s = self._need_stop(p, a, "cause", "checked")
        a = s["account"]
        if self._check_runs:
            raise StopError("a check is running", "busy", 409)
        self._check_runs = True
        try:
            name = self.check_backend(s)
            st = self.svc.pool.backends[name]
            model = self._check_model(name, st, p)
            got = await asyncio.create_task(trial_conversation(
                self.svc.pool, name, model, MISSES[p]))
            got.update(backend=name, model=model, by=actor, ts=self.clock(),
                       sig=settings_sig(st.config))
            with self._lock:
                now = self._by("stop", p).get(a) or {}
                if now.get("id") != s["id"]:
                    raise StopError("the stop has ended meanwhile", "not_stopped", 409)
                now = {**now, "check": got, "state": "checked" if got["ok"] else "cause"}
                self._set_stop(p, a, now)
            self._note(actor, f"the {self.who(p, a)} check " + ("passed" if got["ok"] else "failed"),
                       f"{name}, {model}: {got['why'] or 'the history came from the cache'}")
            return now
        finally:
            self._check_runs = False

    def _check_model(self, name: str, st: Any, p: str = "claude") -> str:
        """The provider's model used most on this backend lately, else the first it serves; the
        dearest family only where there is no other."""
        serves = [m for m in getattr(st, "models", None) or [] if provider(m) == p]
        serves = [m for m in serves if "fable" not in m.lower()] or serves
        from .usage_guard import _iso
        for r in self.db.reader().query(
                "SELECT model, COUNT(*) AS n FROM perf_samples WHERE backend=? AND ts >= ? "
                "GROUP BY model ORDER BY n DESC", (name, _iso(self.clock() - 7 * 86400))):
            if r["model"] in serves:
                return r["model"]
        return sorted(serves)[0]

    def resume(self, actor: str, p: str = "claude", a: Optional[str] = None) -> dict:
        with self._lock:
            s = self._need_stop(p, a, "checked")
            acct = s["account"]
            c, now = s["check"], self.clock()
            b = self._backends().get(c["backend"])
            if b is None or settings_sig(b) != c["sig"] or now - c["ts"] > CHECK_KEEP_S:
                s["state"] = "cause"
                self._set_stop(p, acct, s)
                raise StopError("the backend was changed since the check, or the check is older "
                                "than a day: run it again", "check_again", 409)
            until = now + self.cfg.watch_minutes * 60
            for a in self._alarms_of(p, acct):
                if a["id"].startswith("cache:"):
                    self._end(a["id"], f"{alarm_backend(a['id'])}: checked and let go on",
                              "Its calls are judged anew.", stays=False)
            for name in self._backends():
                has = {provider(m) for m in getattr(self.svc.pool.backends[name], "models", None)
                       or []}
                if has and p not in has or not self.mine(p, acct, name):
                    continue
                self._put(f"seen:{name}", {**self._get(f"seen:{name}"), "from": now})
                self.put_on_trial(name, now, "the first time after a stop", until)
            self._finish(s, actor, "resumed", {"until": until})
        return self.view()

    def override(self, actor: str, confirm: str, p: str = "claude", a: Optional[str] = None) -> dict:
        self._need_stop(p, a)
        if str(confirm or "").strip() != confirm_text(p):
            raise StopError(f"type exactly: {confirm_text(p)}", "confirm")
        with self._lock:
            s = self._need_stop(p, a)
            self._finish(s, actor, "override", {"cache": self._cache_in(s)})
        return self.view()

    # ------------------------------------------------------------------ it ends in one step

    def _cache_in(self, s: dict) -> bool:
        """Has this stop anything to do with a prompt cache that does not work, then or now?"""
        return by_cache(s) or bool(self._cache_now(s["provider"], s.get("account") or ""))

    def _cache_now(self, p: str, acct: str = "") -> list[str]:
        """The alarms about this provider's cache that are on, and its backends that hardly used
        theirs today (check_shares). When that cannot be told, it counts: a stop is written down
        in any case."""
        from .usage_guard import _iso
        try:
            day = _iso(self.clock())[:10]
            return [a["id"] for a in self._alarms_of(p, acct) if a["id"].startswith("cache:")] + [
                cache_alarm_id(n, p) for n, q in self.plans()
                if q == p and self.mine(p, acct, n) and self._get(f"share:{n}").get("day") == day]
        except Exception:                                        # noqa: BLE001
            log.warning("the cache alarms of %s could not be read", p, exc_info=True)
            return ["cache:?"]

    def _week(self, p: str, acct: str = "") -> dict:
        """The account of this provider that has used the most of its week, with its cutoff. One
        that is at its cutoff only when they all are: the others can go on."""
        cfg, rows = self.svc.config_store.config, []
        cuts = plan_cutoffs(cfg) if hasattr(cfg, "backend_pool") else {}
        one = self.accounts().get(acct) if p == "claude" else None
        for a, v in self._pace_of(p, acct).items():
            if v["used"] is not None:
                # (an account with two connections: the lower cutoff)
                cut = min((cuts[n] for n in one["connections"] if n in cuts), default=None) if one else \
                    cuts.get(a.rpartition(":")[0])
                rows.append({"used": v["used"], "resets_at": v.get("resets_at"), "cutoff": cut,
                             "left": None if cut is None else round(max(0.0, cut - v["used"]), 1)})
        return max(rows, key=lambda r: (r["left"] != 0, r["used"]), default={})

    def long_way(self, s: dict, week: Optional[dict] = None) -> str:
        """Why this stop cannot be ended in one step ("" = it can)."""
        p, a = s["provider"], s.get("account") or ""
        who, week = self.who(p, a), self._week(p, a) if week is None else week
        if self._cache_in(s):
            return ("When the prompt cache does not work, a week can be used up in hours. So the cause "
                    "has to be found first")
        if s["kind"] not in QUICK_KINDS:
            return "This stop was not about how fast the week is used"
        if not week:
            return f"There are no weekly figures of {who}, so nothing would tell when to stop again"
        if week["left"] is not None and week["left"] <= 0:
            return (f"Your cutoff of {week['cutoff']:g}% is reached: {who} would get nothing more before "
                    "the week starts over")
        return ""

    def boxes(self) -> list[dict]:
        """What every page says about each stop that is on."""
        out = []
        for s in self.stops():
            week = self._week(s["provider"], s["account"])
            out.append({"provider": s["provider"], "account": s["account"], "name": s["name"], "id": s["id"],
                        "since": s["since"], "why": s["why"], "title": s["title"],
                        "long_way": self.long_way(s, week), "waiting": self._waiting(s["provider"]),
                        "moved": self.moved_since(s), "amounts": list(QUICK),
                        **week})
        return out

    def _waiting(self, p: str) -> int:
        """How many sprints wait for this provider, as their coordinators reported them last. A
        sprint that was stopped while it worked does not say for which one: it counts when only
        one is stopped."""
        n, alone = 0, len({s["provider"] for s in self.stops()}) == 1
        try:
            for r in self.db.reader().query(
                    "SELECT data FROM cc_tasks WHERE data LIKE '%usage alarm has stopped%' OR data LIKE ?",
                    (f"%waiting: {PROVIDERS[p]} is stopped%",)):
                d = _known(r["data"])
                n += str(d.get("next_action") or "").startswith(f"waiting: {PROVIDERS[p]} is stopped") \
                    or alone and str(d.get("pause_reason") or "").startswith("a usage alarm has stopped")
        except Exception:                                        # noqa: BLE001 (no control center here)
            return 0
        return n

    def quick(self, actor: str, pct: Any, stop_id: Any, p: str = "claude", acct: Optional[str] = None) -> dict:
        """Let it go on for a further `pct` percent of the week. Only the stop the owner saw
        (`stop_id`), only one that is about speed, and only once."""
        if type(pct) is not int or pct not in QUICK:
            raise StopError(f"it can go on for {', '.join(map(str, QUICK[:-1]))} or {QUICK[-1]} percent more")
        if p not in PROVIDERS:
            raise StopError(f"provider must be one of: {', '.join(PROVIDERS)}")
        with self._lock:
            by, given = self._by("stop", p) if self.cfg.enabled else {}, self._by("allow", p)
            if not acct and p == "claude" and len(by) > 1:
                self._need_stop(p, None)                         # says that there are several
            if not acct:                 # the one that is stopped, or was let go on by this very press
                acct = next(iter(by), None) or next((k for k, v in given.items() if v.get("stop") == stop_id), "")
            who, a = self.who(p, acct), given.get(acct) or {}
            s = {**by[acct], "account": acct} if acct in by else {}
            if not s and a.get("how") == "quick" and a.get("stop") == stop_id:
                raise StopError(f"{who} goes on already: {a['by']} let it, for {a['pct']}% more. Nothing "
                                "was added", "already", 409)
            if not s:
                raise StopError(f"{who} is not stopped any more. Nothing was changed", "not_stopped", 409)
            if type(stop_id) is not int or s["id"] != stop_id:
                raise StopError(f"{who} was stopped anew since this page was drawn. Nothing was changed: "
                                "read the new reason first", "changed", 409)
            week = self._week(p, acct)
            why = self.long_way(s, week)
            if why:
                raise StopError(f"{why}. Nothing was changed", "long_way", 409)
            self._finish(s, actor, "quick", {"pct": pct, "stop": stop_id})
        until, cut = week["used"] + pct, week["cutoff"]
        rest = next(filter(None, map(self.stop_on, (self.accounts().get(acct) or {}).get("connections", ()))), {}) \
            if p == "claude" else {}
        return {"provider": p, "account": acct, "name": who, "pct": pct, "until": round(until, 1),
                **({"held_by": self.label(rest.get("account") or "")} if rest else {}),
                "cutoff": cut if cut is not None and cut <= until else None}

    def _finish(self, s: dict, actor: str, how: str, extra: dict) -> None:
        now, p, acct = self.clock(), s["provider"], s.get("account") or ""
        who = self.who(p, acct)
        self._set_allow(p, acct, {"how": how, "ts": now, "by": actor, "used": self._used(p, acct),
                                  **extra})
        self.db.execute("INSERT INTO ug_past (ts, provider, stop) VALUES (?,?,?)", (
            now, p, json.dumps({**s, "name": who, "ended": now, "how": how, "by": actor,
                                **({"pct": extra["pct"]} if "pct" in extra else {})}, default=str)))
        self.db.execute("DELETE FROM ug_past WHERE id NOT IN (SELECT id FROM ug_past ORDER BY id "
                        "DESC LIMIT ?)", (KEEP_PAST,))
        mine = self._alarms_of(p, acct)
        self._set_stop(p, acct, None)
        others = {k for x in self._by("stop", p).values() for k in x.get("alerts") or []}
        for a in mine:
            for key in a.get("alerts") or []:
                self.svc.control._resolve(key, f"{actor} let {who} go on")
        for key in [k for k in s.get("alerts") or [] if k not in others]:
            self.svc.control._resolve(key, f"{actor} let {who} go on")
        self._note(actor, f"{who} goes on after a passed check" if how == "resumed"
                   else f"{who} goes on for {extra['pct']}% more (quick, without a check)" if how == "quick"
                   else f"{who} goes on WITHOUT a check", s["title"])

    def past(self, limit: int = 10) -> list[dict]:
        """The stops that are over, newest first, each with what was found, written and checked."""
        return [json.loads(r["stop"]) for r in self.db.query(
            "SELECT stop FROM ug_past ORDER BY id DESC LIMIT ?", (limit,))]

    def log(self, limit: int = 30) -> list[dict]:
        return self.db.query("SELECT ts, actor, what, detail FROM ug_log ORDER BY id DESC LIMIT ?",
                             (limit,))


STOPPED = (" Everything that runs by itself (sprints, reviews, helpers, the Lead) gets no {who} "
           "until you let it go on, {how}. Your own chats go on. It does not end by itself.")
WAITS = " The work waits until then: a sprint keeps its files and its session."
HOW = "under Alerts & digest: write down the cause and run the check there"
HOW_QUICK = "with your password in the box at the top of the router's page"


def _claude(model: str) -> bool:
    from .usage_guard import claude_model
    return claude_model(model)


# had: connections.py, the Claude subscription. acct:, pair: which account is which (claude_accounts.py)
KEPT_KEYS = ("stop:", "allow:", "allow_by:", "cut:", "had:", "acct:", "pair:", "lim:")


def read_kept(path: Any) -> list:
    """The stops, the owner's cutoffs and the Claude subscription that was there, in a database
    that a backup is about to replace."""
    import sqlite3
    try:
        con = sqlite3.connect(str(path))
        try:
            return [(k, v) for k, v in con.execute("SELECT key, value FROM ug_state")
                    if k.startswith(KEPT_KEYS)]
        finally:
            con.close()
    except sqlite3.Error:
        return []                        # none yet


def put_back(db, rows: list) -> None:
    """After a restore the stops are those from before it, and not the backup's."""
    db.execute("CREATE TABLE IF NOT EXISTS ug_state (key TEXT PRIMARY KEY, value TEXT)")
    for k in KEPT_KEYS[:3]:
        db.execute("DELETE FROM ug_state WHERE key LIKE ?", (k + "%",))
    for k, v in rows:
        db.execute("INSERT OR REPLACE INTO ug_state (key, value) VALUES (?,?)", (k, v))


def paid_allowed(config_file: Any) -> bool:
    """Does this configuration let paid connections take over (connections.py)?"""
    import yaml
    try:
        raw = yaml.safe_load(Path(config_file).read_text(encoding="utf-8")) or {}
        return (raw.get("backend_pool") or {}).get("paid_may_take_over") is True
    except (OSError, ValueError, AttributeError, yaml.YAMLError):
        return False


def keep_paid(config_store, rows: list, was: bool) -> bool:
    """An older configuration that comes back does not let paid Claude in where the owner had not:
    with a Claude subscription, now or before, the switch is on only if it was on just before."""
    if was or not any(str(k).startswith("had:") for k, _ in rows) \
            or not config_store.config.backend_pool.paid_may_take_over:
        return False
    config_store.save(lambda raw: raw["backend_pool"].update(paid_may_take_over=False))
    return True


def stricter(a: dict, b: dict) -> dict:
    """The guard's settings `b` with every limit that `a` has tighter."""
    out = dict(b)
    for k, x in a.items():
        if k in out and x is not None and out[k] is not None:
            if k in _GUARD_UP:
                out[k] = min(x, out[k])
            elif k in _GUARD_DOWN:
                out[k] = max(x, out[k])
            elif k == "when_stopped" and x == "wait":
                out[k] = x
    for k, claude in GPT_LIMITS.items():
        x, y = gpt_limit(a, k), gpt_limit(b, k)
        if x is None or y is None:
            continue
        # as it is written in one of the two when that says the same, or else as a number
        same = [g.get(k) for g in (b, a) if (out.get(claude) if g.get(k) is None else g[k]) == min(x, y)]
        if k in out or k in a:
            out[k] = same[0] if same else min(x, y)
    return out


def tighter_own(a: str, b: str) -> str:
    """Two versions of an account's own limits (json): the lower of each."""
    from .claude_accounts import OWN_LIMITS
    x, y = _known(a) or {}, _known(b) or {}
    ok = {k: min(v) for k in OWN_LIMITS if (v := [r["ok"][k] for r in (x, y) if (r.get("ok") or {}).get(k) is not None])}
    return b if ok == (y.get("ok") or {}) else json.dumps({**y, "ok": ok})


def keep_limits(config_store, db, data: Any) -> list:
    """The first start after an update, or after a going back (update_copy.py): every stop, cutoff
    and limit that was there before is still there, or is put back. Only ever tighter. Returns
    what had to be put back."""
    from .update_copy import LIMITS, read_limits
    snap, done = read_limits(data), []
    if not snap:
        return done
    db.execute("CREATE TABLE IF NOT EXISTS ug_state (key TEXT PRIMARY KEY, value TEXT)")
    have = {r["key"]: r["value"] for r in db.query("SELECT key, value FROM ug_state")}

    def put(k: str, v: str) -> None:
        db.execute("INSERT OR REPLACE INTO ug_state (key, value) VALUES (?,?)", (k, v))
    for row in snap.get("rows") or []:
        k, v = str(row[0]), str(row[1])
        if k.startswith("stop:") and k[5:] in PROVIDERS and k not in have and _known(v):
            put(k, v)
            db.execute("DELETE FROM ug_state WHERE key IN (?,?)", ("allow:" + k[5:], "allow_by:" + k[5:]))
            done.append(f"{PROVIDERS[k[5:]]} is stopped, as before")
        elif k.startswith("stop:") and k in have and _known(v) and _known(have[k]):
            put(k, join_rows(k, v, have[k]))                     # every account that was stopped, as before
            if by_cache(_known(v)):
                put(k, json.dumps({**_known(join_rows(k, v, have[k])), "unchecked": True}))      # the long way
        elif k.startswith(("had:", "acct:", "pair:", "lim:")) and k not in have:
            put(k, v)
        elif k.startswith("lim:") and (low := tighter_own(v, have[k])) != have[k]:
            put(k, low)
            done.append("the limits of one Claude account")
        elif k.startswith("cut:"):
            old, new = _known(v).get("ok"), _known(have.get(k)).get("ok")
            if old and (not new or float(old) < float(new)):
                put(k, json.dumps({**_known(v), **_known(have.get(k)), "ok": old}))
                if new:
                    done.append(f"your cutoff of {k[4:]}: {float(old):g}% and not {float(new):g}%")
    if "paid" in snap and keep_paid(config_store, snap.get("rows") or [], snap["paid"] is True):
        done.append("paid connections do not take over from a subscription, as before")
    cfg = config_store.config
    now = cfg.usage_guard.model_dump()
    was = {k: v for k, v in (snap.get("usage_guard") or {}).items() if type(v) in (int, float, bool)}
    tight = {k: v for k, v in stricter(was, now).items() if v != now[k]}
    cuts = {n: float(pct) for n, pct in (snap.get("cutoffs") or {}).items()
            if type(pct) in (int, float) and 0 < pct < plan_cutoffs(cfg).get(n, 0)}

    def mutate(raw):
        if tight:
            raw["usage_guard"] = {k: v for k, v in {**(raw.get("usage_guard") or {}), **tight}.items()
                                  if v is not None}              # (not set: the same as Claude's)
        for b in (((raw.get("backend_pool") or {}).get("internal") or {}).get("backends") or []):
            if b.get("name") in cuts:
                b["usage_limit_pct"] = cuts[b["name"]]
    if tight or cuts:
        config_store.save(mutate)
        say = lambda v: "the same as Claude's" if v is None else v      # noqa: E731
        done += [f"usage_guard.{k}: {say(v)} and not {say(now[k])}" for k, v in tight.items()]
        done += [f"the cutoff of {n}: {v:g}%" for n, v in cuts.items()]
    (Path(data) / "update" / LIMITS).unlink(missing_ok=True)
    return done


def _known(value: Any) -> dict:
    try:
        v = json.loads(value) if value else {}
    except (TypeError, ValueError):
        v = {}
    return v if isinstance(v, dict) else {}


def settings_sig(b: Any) -> str:
    """What decides how a backend's calls are cached: another value = other calls."""
    return json.dumps([getattr(b, k, None) for k in (
        "type", "url", "meridian_profile", "meridian_agent",
        "cache_ttl")])


# --------------------------------------------------------------------------- Meridian's own word

async def meridian_says(svc, b: Any) -> dict:
    """{reasons: {text: count}} from Meridian's own log: why it began conversations anew."""
    key = b.api_key
    heads = {"Authorization": f"Bearer {key}", "x-api-key": key} if key else {}
    try:
        r = await svc.meridian_usage.client.get(usage_root(b.url) + "/telemetry/logs",
                                                headers=heads, timeout=10)
        r.raise_for_status()
        text = r.text[:2_000_000]
    except Exception as e:                                       # noqa: BLE001
        return {"error": f"not read: {type(e).__name__}", "reasons": {}}
    n: dict[str, int] = {}
    for m in re.finditer(r"lineage=([\w-]{1,40})(?:[^\"\\\n]{0,200}?\bdiverged=([\w:.-]{1,120}))?",
                         text):
        what = m[1] + (f" ({m[2]})" if m[2] else "")
        n[what] = n.get(what, 0) + 1
    return {"reasons": dict(sorted(n.items(), key=lambda kv: -kv[1])[:8])}


# --------------------------------------------------------------------------- the check

CHECK_CALLS = 4
FROM_CACHE = 0.7                 # so much of the call before must come from the cache
_TOOL = {"type": "function", "function": {
    "name": "read_part", "description": "Reads one part of the list.",
    "parameters": {"type": "object", "properties": {"part": {"type": "integer"}},
                   "required": ["part"]}}}


def _filler(seed: str, lines: int) -> str:
    """About 20 tokens a line, and never the same text in two checks."""
    return "\n".join(f"{seed} entry {i}: the crate with number {i * 7919 % 9973} stands in "
                     f"row {i * 31 % 97}." for i in range(lines))


async def trial_conversation(pool, backend: str, model: str, misses: int = 0) -> dict:
    """A few calls as a coding session makes them: tools, a long first message, and tool results
    that are added to the history. {ok, why, calls: [{prompt, cached}], tokens}."""
    from . import client_auth, request_context
    client_auth._client.set({"client_id": "foundry:usage-check", "internal": True,
                             "scopes": ["inference"], "personas": []})
    request_context._request_id.set(f"usage-check-{int(time.time())}")
    request_context.pin_backend(backend)
    _CHECKING.set(True)
    seed = secrets.token_hex(4)
    msgs: list[dict] = [
        {"role": "system", "content": f"You check a list ({seed}). Use the tool read_part, one "
                                      "part per turn, and say nothing else."},
        {"role": "user", "content": _filler(seed, 330) + "\n\nRead part 1 with the tool."}]
    calls, why = [], ""
    for i in range(CHECK_CALLS):
        try:
            r, served = await asyncio.wait_for(
                pool.chat(model, list(msgs), tools=[_TOOL], max_tokens=1024), 180)
        except Exception as e:                                   # noqa: BLE001
            from .errors import describe_exception
            why = f"call {i + 1} failed: {describe_exception(e)}"[:300]
            break
        if served != backend:
            why = f"call {i + 1} was answered by {served}"
            break
        before = calls[-1]["prompt"] if calls else 0
        calls.append({"prompt": int(r.prompt_tokens or 0), "cached": int(r.cached_tokens or 0)})
        if before and calls[-1]["cached"] < FROM_CACHE * before:
            misses -= 1
            if misses < 0:
                why = (f"call {i + 1} took {calls[-1]['cached']:,} of the {before:,} tokens before it "
                       "from the cache: the history is still read again")
                break
        part = "\n" + _filler(f"{seed}-{i + 1}", 90) + f"\n\nNow part {i + 2}."
        if r.tool_calls:
            tc = r.tool_calls[0]
            msgs.append({"role": "assistant", "content": r.content or "", "tool_calls": [
                {"id": tc.get("id") or f"call_{i}", "type": "function", "function": {
                    "name": tc.get("name") or "read_part",
                    "arguments": tc.get("arguments") or {}}}]})
            msgs.append({"role": "tool", "tool_call_id": tc.get("id") or f"call_{i}",
                         "name": tc.get("name") or "read_part", "content": part})
        else:
            msgs += [{"role": "assistant", "content": r.content or "Read."},
                     {"role": "user", "content": part}]
    if why and calls and not any(c["cached"] for c in calls):
        why += (". No call named any tokens from the cache: a server that never says so cannot "
                "pass this check, and only going on without it is left")
    if not why and not all(c["prompt"] for c in calls):
        why = "the server does not say how many tokens it read"
    return {"ok": not why and len(calls) == CHECK_CALLS, "why": why, "calls": calls,
            "tokens": sum(c["prompt"] for c in calls)}
