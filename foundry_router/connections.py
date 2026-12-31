"""The connections to model servers (v0.181.406, docs/PROMPT_CACHE.md).

A model that a subscription serves is not taken over by a connection that is paid per use: not
when the subscription is full, stopped, switched off or down. A Claude model is known by what it
is, not by its spelling: while there is a Claude subscription, no connection paid per use serves
one, under whatever name (`anthropic/claude-...` at OpenRouter). That stays so when the
subscription is taken out of the list, renamed or saved as another kind. The owner can allow both
(`backend_pool.paid_may_take_over`). Any other model that only a paid connection has works as
always.

And every added, changed or removed connection is an alert, whoever did it: who, and which
settings by name. Never a key.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import uuid
from typing import Any, Optional

from .usage_stop import host_of, metered, named_after, own_name, takes_plan, usage_root

log = logging.getLogger(__name__)

SETTING = "paid connections may take over"
_DATE = re.compile(r"-20\d{6}$")
_KNOWN = "subscription_models"           # kv: {backend: the models it listed last}
_HAD = "had:claude:"                     # ug_state, which outlives a restore and an update
# names at OpenRouter behind which it picks the model itself, Claude among them
_PICKS = re.compile(r"~?openrouter/(auto|fusion|pareto|bodybuilder)|~unbiased/pareto|.*@preset/")


def same_name(model: str) -> str:
    """A model's name without the date that Anthropic's own API can put at its end."""
    return _DATE.sub("", str(model).lower())


def _at(b: Any, *domains: str) -> bool:
    h = host_of(b)
    return any(h == d or h.endswith("." + d) for d in domains)


def _in_the_house(b: Any) -> bool:
    """An address of the own network."""
    h = host_of(b)
    try:
        return ipaddress.ip_address(h).is_private
    except ValueError:
        return "." not in h or h.endswith((".local", ".lan", ".internal", ".home.arpa", ".localhost"))


def per_use(b: Any) -> bool:
    """Is every call on this connection paid by the token? At Anthropic's own address, at
    OpenRouter and at the other known services it is, whatever kind the connection was saved as."""
    from .budget import is_paid
    return metered(b) or (is_paid(b) and not takes_plan(b))


def is_plan(b: Any) -> bool:
    return bool(takes_plan(b)) and not per_use(b) and not getattr(b, "no_plan", False)


def billed(b: Any, model: str) -> bool:
    """Is a call for this model paid by the token there? Also at a server saved as one that costs
    nothing, when the owner ticked "no subscription behind it" and it has the real model."""
    return per_use(b) or (bool(getattr(b, "no_plan", False)) and (own_name(model) or is_claude(model)))


def is_claude(model: str) -> bool:
    """By its name, and not a local model that is only named after one."""
    from .usage_guard import claude_model
    return claude_model(model) and not named_after(model)


def claude_at(b: Any, model: str) -> str:
    """How this connection's model is one of Claude: "is a Claude model", "can pick a Claude
    model" (OpenRouter's own routers), or "". OpenRouter names the maker, so there a model of
    another maker is none, whatever else its name says."""
    from .openrouter import is_openrouter
    m = str(model or "").strip().lower()
    if is_openrouter(b) or _at(b, "openrouter.ai"):
        if _PICKS.match(m):
            return "can pick a Claude model"
        maker, named, _ = m.lstrip("~").partition("/")
        if named:
            return "is a Claude model" if maker == "anthropic" else ""
    return "is a Claude model" if is_claude(m) or _at(b, "anthropic.com") else ""


def why_held(pool: Any, *models: str) -> str:
    """Why one of these models, that nothing serves now, is kept back at a paid connection, for
    the end of a message: ". <why>" or ""."""
    of = getattr(pool, "held_back", None)
    for m in models if callable(of) else ():
        why = of(str(m))
        if isinstance(why, str) and why:
            return f". {why}"
    return ""


def router_model_held(pool: Any, cfg: Any) -> str:
    """Why the router's own model (agent_brain), which has an address of its own beside the
    list, may not be called ("" = it may). The same address in the list says what it is; one in
    the own network that is not in the list can be another way to the subscription."""
    from .config import BackendConfig
    if cfg.provider == "ollama" or not callable(getattr(pool, "blocked", None)):
        return ""
    root = usage_root(cfg.endpoint).lower()
    known = [*(s.config for s in pool.backends.values()), *pool.disabled]
    b = next((b for b in known if usage_root(b.url).lower() == root), None) or BackendConfig(
        name="the router model's address", url=cfg.endpoint, type="anthropic-compatible"
        if cfg.provider == "meridian" else "openai-compatible")
    if b.name not in {x.name for x in known} and _in_the_house(b):
        return ""
    return pool.blocked(b, cfg.model)


def _example(b: Any) -> bool:
    from .ui.setup_wizard import EXAMPLE_HOSTS
    return host_of(b) in EXAMPLE_HOSTS


class Models:
    """What each subscription serves, also while it is down, and after a restart."""

    def __init__(self, db) -> None:
        self.db, self.by = db, {}
        try:
            known = json.loads(db.kv_get(_KNOWN) or "{}")
            self.by = {str(n): set(map(str, ms)) for n, ms in known.items()}
        except Exception:                                        # noqa: BLE001 (none kept yet)
            self.by = {}
        self.subs: dict[tuple[str, str], None] = {}   # the Claude subscriptions there are, or
        # were, by name and address: what is said of one address says nothing about another
        try:
            db.execute("CREATE TABLE IF NOT EXISTS ug_state (key TEXT PRIMARY KEY, value TEXT)")
            for r in db.query("SELECT key FROM ug_state WHERE key LIKE ? ORDER BY rowid", (_HAD + "%",)):
                root, _, name = r["key"][len(_HAD):].partition(" ")
                self.subs[(name, root)] = None
        except Exception:                                        # noqa: BLE001
            log.warning("whether there was a Claude subscription could not be read", exc_info=True)

    @property
    def had(self) -> str:
        """The Claude subscription that is, or was, in the list: the last one that came ("" = none)."""
        return next(reversed(self.subs), ("", ""))[0]

    @staticmethod
    def _key(b: Any) -> tuple[str, str]:
        return b.name, usage_root(b.url)

    def knows(self, b: Any) -> bool:
        return self._key(b) in self.subs

    def remember(self, b: Any) -> None:
        """A subscription that listed a Claude model, has one in its settings (a server without a
        list of its own), or whose Claude usage was read, is never forgotten: from then on only
        the owner's switch lets paid Claude in. An address that never answered and names no model
        is none, nor is an example of a new router. And the owner can say of this very server that
        there is no subscription behind it (guard_save asks for the proof)."""
        key = self._key(b)
        gone = getattr(b, "no_plan", False) and key in self.subs
        if not gone and (key in self.subs or not is_plan(b) or not (
                any(map(is_claude, self.by.get(b.name) or ())) or self._was_read(b.name)
                or (any(map(is_claude, b.models or ())) and not _example(b)))):
            return
        row = f"{_HAD}{key[1]} {key[0]}"
        try:
            if gone:
                del self.subs[key]
                self.db.execute("DELETE FROM ug_state WHERE key=?", (row,))
            else:
                self.subs[key] = None
                self.db.execute("INSERT OR REPLACE INTO ug_state (key, value) VALUES (?,'{}')", (row,))
        except Exception:                                        # noqa: BLE001
            log.warning("the Claude subscription was not remembered", exc_info=True)

    def _was_read(self, name: str) -> bool:
        """Did the usage safeguards ever get a figure of a Claude plan from it (also before the
        update that brought this)?"""
        try:
            row = self.db.query("SELECT value FROM ug_state WHERE key=?", (f"reading:claude:{name}",))
            return bool(row and json.loads(row[0]["value"]).get("ts"))
        except Exception:                                        # noqa: BLE001
            return False

    def note(self, b: Any, models: list) -> None:
        """What it lists now, and the Claude models it ever listed: a proxy whose Claude sign-in
        ran out lists none, and is still the subscription that has them."""
        if not models or not is_plan(b):
            return
        got = set(models) | {m for m in self.by.get(b.name) or () if is_claude(m)}
        if self.by.get(b.name) == got:
            self.remember(b)                 # (its usage can have been read since)
            return
        self.by[b.name] = got
        try:
            self.db.kv_set(_KNOWN, json.dumps({n: sorted(m) for n, m in self.by.items()}))
        except Exception:                                        # noqa: BLE001
            log.warning("the models of a subscription were not stored", exc_info=True)
        self.remember(b)

    def of(self, b: Any, now: list) -> set[str]:
        return {same_name(m) for ms in (now, b.models, self.by.get(b.name)) for m in ms or ()}

    @staticmethod
    def claude(b: Any, known: set) -> bool:
        """Is this subscription one for Claude? One that never listed a model counts as one, but
        for the example address of a new router."""
        return any(map(is_claude, known)) or (not known and not _example(b))


# --------------------------------------------------------------------------- what a save tells

def notes(before: Any, after: Any, pool: Any) -> list[str]:
    """What the person who just saved should know about a new or changed connection."""
    olds = {b.name: b for b in getattr(getattr(before, "backend_pool", None), "internal", None)
            .backends} if before is not None else {}
    now = [b for b in after.backend_pool.internal.backends if b.enabled]
    new = {b.name for b in now if b.name not in olds or not olds[b.name].enabled
           or (olds[b.name].url, olds[b.name].type, olds[b.name].priority)
           != (b.url, b.type, b.priority)}
    may, out = after.backend_pool.paid_may_take_over, []
    if may and before is not None and not before.backend_pool.paid_may_take_over:
        new |= {b.name for b in now if per_use(b)}
    states = getattr(pool, "backends", None) or {}

    def models(b) -> set:
        return {same_name(m) for ms in (getattr(states.get(b.name), "models", None), b.models)
                for m in ms or ()}
    for i, a in enumerate(now):
        for b in now[i + 1:]:
            if usage_root(a.url).lower() == usage_root(b.url).lower() and {a.name, b.name} & new:
                out.append(f"{a.name} and {b.name} have the same address: is one of them left over?")

    def for_claude(s) -> bool:
        return is_plan(s) and Models.claude(s, models(s))

    # (one that is only switched off is still in the list: it counts as before)
    had = getattr(getattr(pool, "plan_models", None), "had", "")
    gone = "" if may or any(map(for_claude, after.backend_pool.internal.backends)) else had
    left = gone in olds and for_claude(olds[gone])
    for b in now:
        if not per_use(b):
            continue
        some = [m for m in sorted(models(b)) if claude_at(b, m)] if gone and (
            left or b.name in new) else []
        if some:
            out.append(f"the Claude subscription {gone} is no longer in the list, and the Claude "
                       f"models at {b.name} ({', '.join(some[:3])}{' ...' if len(some) > 3 else ''}) "
                       f"stay blocked: '{SETTING}' lets them in, if you pay for them by use now")
        for s in now:
            if not is_plan(s) or not {b.name, s.name} & new:
                continue
            both = models(b) & models(s)
            other = sorted(m for m in models(b) - both if claude_at(b, m)) if Models.claude(
                s, models(s)) else []
            if other:
                some = f"{', '.join(other[:3])}{' ...' if len(other) > 3 else ''}"
                out.append(f"{b.name} is paid per use and has Claude models under names of its own "
                           f"({some}): " + ("a persona that lists such a name uses it" if may else
                           f"they stay out while you have {s.name} and '{SETTING}' is off"))
            if not both:
                continue
            some = ", ".join(sorted(both)[:3]) + (" ..." if len(both) > 3 else "")
            if not may:
                out.append(f"{b.name} is paid per use and stays out for what {s.name} serves too "
                           f"({some}), while '{SETTING}' is off")
            elif b.priority >= s.priority:
                out.append(f"{b.name} is paid per use and comes before {s.name} for {some}: give "
                           "it a lower priority")
    return out


# --------------------------------------------------------------------------- the alert

_SECRET = ("api_key", "management_key")


def _backends(raw: Any) -> dict[str, dict]:
    pool = (raw or {}).get("backend_pool") or {}
    out = {str(b["name"]): b for b in (pool.get("internal") or {}).get("backends") or []
           if isinstance(b, dict) and b.get("name")}
    if pool.get("mode") in ("olla", "litellm"):
        out[f"the {pool['mode']} proxy"] = {**(pool.get(pool["mode"]) or {})}
    return out


def _meant(raw: dict) -> dict:
    """A connection's settings as they apply: one that is not written has its default."""
    from .config import BackendConfig
    try:
        return BackendConfig.model_validate(raw).model_dump(mode="json")
    except ValueError:                                      # a proxy, or a ${NAME} in a number
        plain = BackendConfig(name="x", type="ollama", url="http://x").model_dump(mode="json")
        return {**{k: v for k, v in plain.items() if k not in ("name", "type", "url")},
                **raw}


def changes(before: Any, after: Any) -> list[tuple[str, str, list[str]]]:
    """[(connection, "added" | "changed" | "removed", the settings by name)]. A setting that is
    now written with the default it had is no change."""
    from .config import BackendConfig
    fields = set(BackendConfig.model_fields)
    was, now, out = _backends(before), _backends(after), []
    for n in list(dict.fromkeys([*was, *now])):
        a, b = was.get(n), now.get(n)
        if a is None or b is None:
            out.append((n, "added" if a is None else "removed", []))
            continue
        what = [k for k in dict.fromkeys([*a, *b]) if a.get(k) != b.get(k) and k in fields]
        if what:
            old, new = _meant(a), _meant(b)
            what = [k for k in what if old.get(k) != new.get(k)]
        if what:
            out.append((n, "changed", what))
    return out


def _who() -> str:
    from . import client_auth
    c = client_auth.current()
    who = str(c.get("user") or c.get("client_id") or "anonymous")
    if who != "anonymous":
        return f"by {who}"
    return "on a page without a sign-in, or by the router itself"


def tell(svc, before: Any, after: Any, who: Optional[str] = None) -> int:
    """One alert for a save, whatever number of connections it changed."""
    found = changes(before, after)
    by = who if who is not None else _who()
    said, serious = [], False
    for n, how, what in found:
        b = _backends(after).get(n) or _backends(before).get(n) or {}
        paid = ""
        try:
            from .config import BackendConfig
            paid = " Its calls count as paid per use." if how != "removed" and per_use(
                BackendConfig.model_validate(b)) else ""
        except ValueError:
            pass                                                 # a proxy, or a ${NAME} in a number
        text = f"{how.capitalize()} {by}."
        if what:
            text += " Settings: " + ", ".join(
                f"{k} (another key)" if k in _SECRET else k for k in what) + "."
        serious = serious or bool(paid) or how != "changed"
        said.append(text + paid)
    if found:
        names, hows = [n for n, _how, _what in found], {how for _n, how, _what in found}
        one = len(found) == 1
        svc.control.raise_alert(
            f"connection:{names[0] if one else 'several'}:{uuid.uuid4().hex}", "connection",
            "warning" if serious else "info",
            f"Connection {names[0]} {found[0][1]}" if one else
            f"{len(found)} connections {hows.pop() if len(hows) == 1 else 'changed'}: "
            f"{', '.join(names[:6])}{' ...' if len(names) > 6 else ''}",
            said[0] if one else "\n".join(f"{n}: {t}" for n, t in zip(names, said)), {})
    return len(found)


def saved(svc):
    """config_store.on_saved"""
    def cb(before: dict, after: dict) -> None:
        tell(svc, before, after)
    return cb
