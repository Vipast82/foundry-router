"""Safeguards against runaway subscription usage (v0.181.403, docs/USAGE_GUARD.md).

Two watches, each with one alert when it starts and one when it is over:

  cache   A conversation's next call should read what the call before it sent from the prompt
          cache. When most of the recent follow-up calls on a backend read less than half of
          it, the whole history is paid for again on every call. The finished calls in
          perf_samples say so by themselves (`judge_calls`): nothing is kept in memory, so a
          restart of the router loses nothing.
  pace    The weekly window of a subscription, whatever the reason: more than a set share
          used within 24 hours, or a pace that empties it before it starts over
          (`judge_pace`, over readings kept in ug_weekly).

An alarm about Claude or ChatGPT stops that provider for everything that runs by itself, until the
owner lets it go on: usage_stop.py. A backend that is new or was changed is judged after a few calls already, and
one whose usage nobody can read gets no work that runs by itself.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from .claude_accounts import AccountRules, SCHEMA as SEATS_SCHEMA, key_of, own_of
from .usage_stop import (PROVIDERS, SCHEMA as STOP_SCHEMA, StopRules, account_provider,
                         alarm_backend, cache_alarm_id, plan_cutoffs, provider, takes_plan,
                         usage_root)

from .usage_next import SCHEMA as NEXT_SCHEMA, NextRules

log = logging.getLogger(__name__)

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS ug_state (key TEXT PRIMARY KEY, value TEXT)",
    """CREATE TABLE IF NOT EXISTS ug_weekly (account TEXT, ts REAL, used REAL, resets_at REAL,
      PRIMARY KEY (account, ts))""",
]
CHECK_EVERY_S = 60              # the calls are judged this often
READ_EVERY_S = 600              # a weekly window is read this often
READ_WATCHED_S = 120            # ... in the first time after a stop
KEEP_READINGS_S = 8 * 86400
WEEK_S = 7 * 86400
# below this a call is too small to matter (and may be under the size a provider caches at all)
MIN_PROMPT_TOKENS = 8000
# what every provider keeps at least. Longer is possible, and then a call after a longer pause
# is simply not judged: no false alarm
CACHE_LIFE_S = 300
CACHE_LIFE = {"5m": 300, "1h": 3600}
CLOCK_SLACK_S = 2               # a call's start is its end minus its length, both rounded
MAX_ROWS = 5000
RUNOUT_MARGIN_S = 6 * 3600      # "before the reset" means at least this long before it
MIN_KNOWN_S = 12 * 3600         # a pace needs readings over this long
SHARES_KEEP_S = 300             # the shares of the last 24 hours are worked out this often
SHARE_GOOD_PCT = 50             # of a day's follow-up tokens; most backends reach 90
FAILS = 3                       # so often in a row, and a step of the watch is an alert itself


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _ts(v: Any) -> Optional[float]:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError):
        return None


def claude_model(model: str) -> bool:
    from .quota_gate import _claude_model
    return _claude_model(model)


def _n(v: float) -> str:
    return f"{int(round(v)):,}"


# --------------------------------------------------------------------------- the cache

def judge_calls(rows: list[dict], life_s: float) -> list[dict]:
    """The follow-up calls among `rows` (one backend's finished calls, oldest first), each
    {ts, model, prompt, cached, fresh, again}: `again` = the history was read again. A call is
    a follow-up when the same conversation asked the same model before, that call was over,
    not longer ago than the cache keeps, and the prompt did not shrink. A first call, a
    compaction, another model and a long pause are none. (A one-time call is kept for five
    minutes, whatever the backend's setting.)"""
    from .pool.caching import ONCE
    last: dict[tuple, dict] = {}
    out = []
    for r in rows:
        conv, end = str(r.get("conversation") or ""), _ts(r.get("ts"))
        # (a server that made several calls inside one names their sum: `size` is the conversation)
        used = int(r.get("prompt_tokens") or 0)
        prompt = int(r.get("context_tokens") or 0) or used
        if not conv or end is None or prompt <= 0:
            continue
        key = (conv, str(r.get("model") or ""))
        before = last.get(key)
        start = end - float(r.get("wall_ms") or 0) / 1000.0
        last[key] = {"start": start, "end": end, "prompt": prompt}
        # (the cache's time runs from when it was last used: the start of the call before)
        if before is None or before["prompt"] < MIN_PROMPT_TOKENS or prompt < before["prompt"] \
                or start < before["end"] - CLOCK_SLACK_S or start - before["start"] > (
                    min(life_s, CACHE_LIFE_S) if conv.startswith(ONCE) else life_s):
            continue
        cached = min(used, max(0, int(r.get("cached_tokens") or 0)))
        fresh = used - cached
        again = cached < before["prompt"] / 2 if used <= prompt else fresh > before["prompt"] / 2
        out.append({"ts": end, "model": key[1], "prompt": used, "cached": cached,
                    "fresh": fresh, "again": again})
    return out


def cache_verdict(calls: list[dict], cfg, on: bool) -> dict:
    """{state: "alarm" | "ok" | "", share, calls, again, fresh, cached, models} for one
    backend's follow-up calls. "" = nothing new to say: too few calls, or neither clearly bad
    nor clearly good. An alarm ends on the newest calls since it began, so it is over a few
    calls after the cause is, however slowly they come. Without calls it stays."""
    n = len(calls)
    bad = [c for c in calls if c["again"]]
    fresh = sum(c["fresh"] for c in bad)
    out = {"state": "", "calls": n, "again": len(bad), "fresh": fresh,
           "share": round(100.0 * len(bad) / n, 1) if n else None,
           "cached": sorted({c["cached"] for c in bad}),
           "models": sorted({c["model"] for c in bad})}
    need = int(cfg.cache_min_calls)
    if on:
        newest = calls[-need:]
        if len(newest) >= need and 100.0 * sum(c["again"] for c in newest) / need \
                <= cfg.cache_share_pct / 2:
            out["state"] = "ok"
    elif n >= need and out["share"] > cfg.cache_share_pct and fresh >= cfg.cache_fresh_tokens:
        out["state"] = "alarm"
    return out


def cache_reason(v: dict, backend: Any) -> str:
    """The likely reason, from what the calls look like and how the backend is set up."""
    cached = v.get("cached") or []
    if cached and cached[-1] == 0:
        what = ("Nothing at all comes from the cache: the start of the prompt (tools and "
                "instructions) changes from call to call, or the backend does not cache.")
    elif len(cached) <= 3:
        what = (f"The part from the cache stays the same ({', '.join(_n(c) for c in cached)} "
                "tokens, the tools and instructions) while the conversation grows, so the "
                "conversation itself is sent as new each time.")
    else:
        what = "Only a small part of each conversation comes from the cache."
    kind = getattr(backend, "type", "")
    if kind == "anthropic-api":
        from .pool.protocols import anthropic_address
        if not anthropic_address(getattr(backend, "url", "")):
            what += (" The backend is set to the kind 'Anthropic API' and its address is not "
                     "Anthropic's: if Meridian answers there, the kind 'Meridian (Claude "
                     "subscription)' fits.")
    return what


# --------------------------------------------------------------------------- the pace

def judge_pace(readings: list[dict], now: float, cfg, provider: str = "",
               limits: Optional[tuple] = None) -> dict:
    """What one account's weekly readings ({ts, used, resets_at}, oldest first) say:
    {used, day, day_known_s, runs_out_at, resets_at, daily, runout}. `day` = percentage points
    of THIS week used in the last 24 hours. `daily` and `runout` = that limit is passed, the one
    for this provider, or the account's own (`limits`)."""
    limit, runout_from = limits or cfg.pace_limits(provider)
    out = {"used": None, "day": None, "day_known_s": 0, "runs_out_at": None, "resets_at": None,
           "daily": False, "runout": False}
    if not readings:
        return out
    # one low figure within the same week, and high again (or not read again yet), is an error
    readings = [r for i, r in enumerate(readings) if not (
        i and r["used"] < readings[i - 1]["used"] / 2 and (
            not r.get("resets_at")
            or abs(r["resets_at"] - (readings[i - 1].get("resets_at") or 0)) < 12 * 3600)
        and (i + 1 == len(readings) or readings[i + 1]["used"] >= readings[i - 1]["used"]))]
    cur = readings[-1]
    out.update(used=cur["used"], resets_at=cur.get("resets_at"), read_ts=cur["ts"])
    if cur.get("resets_at") and cur["resets_at"] <= now:
        return {**out, "used": 0.0}                              # a new week nobody has read yet
    from_ts, near = now - 86400, 12 * 3600
    # which week each reading is of: a new one after a reset, or another sign-in's, which can
    # also take turns with the first. Only the week of the last reading is judged.
    weeks: list[dict] = []
    week: dict = {}
    for r in readings:
        prev, at = week, r.get("resets_at")
        half = lambda w: r["used"] < w["rs"][-1]["used"] / 2      # noqa: E731,B023
        same = [w for w in weeks if at and w["at"] and abs(w["at"] - at) < near]
        if not same and (at is None or (prev and prev["at"] is None)):
            week = prev if prev and not half(prev) else {}
        else:
            # back at an earlier level: that sign-in's week goes on (the others were not its)
            back = [w for w in same if r["used"] >= w["rs"][-1]["used"]]
            week = max(back, key=lambda w: w["rs"][-1]["used"], default=same[-1] if same else {})
            week = {} if week and half(week) else week
        if not week:
            week = {"at": None, "rs": [], "after": prev["rs"][-1]["ts"] if prev else None}
            weeks.append(week)
        week["at"] = at or week["at"]
        week["rs"].append(r)
    rs, after = week["rs"], week["after"]
    began = week["at"] - WEEK_S if week["at"] else after         # (no time named: since then)
    if began is not None and (began > from_ts or (after is not None and began > after - near)):
        rs = [{"ts": min(began, rs[0]["ts"]), "used": 0.0}] + rs
    first = next((i for i in range(len(rs) - 1, -1, -1) if rs[i]["ts"] <= from_ts), 0)
    day, known_from = 0.0, max(from_ts, rs[first]["ts"])
    for a, b in zip(rs[first:], rs[first + 1:]):
        step = max(0.0, b["used"] - a["used"])
        if a["ts"] < from_ts:            # only the part of it that lies within the day
            step *= (b["ts"] - from_ts) / (b["ts"] - a["ts"])
        day += step
    out.update(day=round(day, 1), day_known_s=int(now - known_from))
    out["daily"] = day > limit
    if cur.get("resets_at"):
        # (over the whole day, also when less is known: a working day has a night)
        rate = day / 86400 if out["day_known_s"] >= MIN_KNOWN_S else 0.0
        if rate > 0:
            out["runs_out_at"] = now + max(0.0, 100.0 - cur["used"]) / rate
            out["runout"] = (cur["used"] >= runout_from
                             and out["runs_out_at"] < cur["resets_at"] - RUNOUT_MARGIN_S)
    return out


# --------------------------------------------------------------------------- the service

class UsageGuard(StopRules, NextRules, AccountRules):
    def __init__(self, svc, clock=time.time):
        self.svc = svc
        self.db = svc.db
        self.clock = clock
        self._lock = threading.RLock()
        self._checked = 0.0
        self._read = 0.0
        self._tried = False              # were the usage figures asked for since the start?
        self._check_runs = False
        self._shares: Optional[tuple] = None
        self._outside: Optional[tuple] = None
        self._judged: dict = {}          # (backend, provider) -> what its trial was judged by
        self._failed: dict = {}          # step of check() -> how often in a row it failed
        for sql in SCHEMA + STOP_SCHEMA + NEXT_SCHEMA + SEATS_SCHEMA:
            self.db.execute(sql)
        have = {r["name"] for r in self.db.query("PRAGMA table_info(ug_weekly)")}
        for c in ("five", "five_resets_at"):     # v0.181.428: the 5-hour window, for the history file
            if c not in have:
                self.db.execute(f"ALTER TABLE ug_weekly ADD COLUMN {c} REAL")
        try:                             # its calls are looked up before each call while on trial
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_perf_backend_ts ON perf_samples "
                            "(backend, ts)")
        except Exception:                                        # noqa: BLE001
            log.warning("no index for the calls by backend", exc_info=True)

    @property
    def cfg(self):
        return self.svc.config_store.config.usage_guard

    # ------------------------------------------------------------------ state

    def _get(self, key: str) -> dict:
        r = self.db.query_one("SELECT value FROM ug_state WHERE key=?", (key,))
        try:
            v = json.loads(r["value"]) if r else {}
        except (TypeError, ValueError):
            v = {}
        return v if isinstance(v, dict) else {}

    def _put(self, key: str, value: dict) -> None:
        self.db.execute("INSERT INTO ug_state (key, value) VALUES (?,?) ON CONFLICT(key) DO "
                        "UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def alarms(self) -> list[dict]:
        """The alarms that are on, oldest first."""
        out = []
        for r in self.db.query("SELECT key FROM ug_state WHERE key LIKE 'alarm:%'"):
            v = self._get(r["key"])
            if v.get("on"):
                out.append({"id": r["key"][6:], **v})
        return sorted(out, key=lambda a: a.get("since") or 0)

    def _start(self, aid: str, title: str, detail: str, p: str,
               severity: str = "critical") -> None:
        """`p` = the provider it is about; "" is one that is never stopped."""
        now, a = self.clock(), self.alarm_account(p, aid) if p else ""
        stop, who = self.stop(p, a) if p else {}, self.who(p, a) if p else None
        alarm = {"on": True, "since": now, "title": title, "detail": detail, "provider": p}
        if p and not stop and not self._allowed(p, a, aid):
            self._put(f"alarm:{aid}", alarm)                     # the stop has the alert
            return self._trip(p, a, aid.partition(":")[0], aid, title, detail)
        key = f"usage:{aid}:{int(now)}"      # each its own alert: one that was read stays read
        self._put(f"alarm:{aid}", {**alarm, "alerts": [key]})
        if p and not stop and aid.startswith("cache:"):       # (the next stop knows of it)
            self._set_allow(p, a, {**self._allow(p, a), "cache": True})
        if stop:
            self._set_stop(p, stop.get("account") or "", {**stop, "also": (stop.get("also") or [])[-9:] + [
                {"ts": now, "title": title, "id": aid}]})
        self.svc.control.raise_alert(
            key, "usage", severity, title,
            detail + (" Nothing is stopped." if not p else f" {who} is stopped already."
                      if stop else f" {who} goes on for now, as you decided; it stops again when "
                                   "that share is used."), {"facts": self.facts(p, aid)})
        self.db.log_event("warning", "usage_guard", title, detail[:1000])

    def _end(self, aid: str, title: str, why: str, stays: bool = True) -> None:
        now = self.clock()
        was = self._get(f"alarm:{aid}")
        if not was.get("on"):
            return
        self._put(f"alarm:{aid}", {**was, "on": False, "ended": now})
        for key in was.get("alerts") or []:
            self.svc.control._resolve(key, why)
        p = was.get("provider") or ""
        a = self.alarm_account(p, aid) if p else ""
        if stays and p and self.stop(p, a):
            why += f" {self.who(p, a)} stays stopped until you let it go on."
        self.svc.control.raise_alert(f"usage_over:{aid}:{int(now)}", "usage_over", "info", title, why,
                                     {"facts": self.facts(was.get("provider") or "", "")})
        self.db.log_event("info", "usage_guard", title, why[:1000])

    # ------------------------------------------------------------------ the cache watch

    def _backends(self) -> dict:
        """Backends whose tokens cost something, by name (a local model's never do)."""
        from .budget import is_paid
        return {n: s.config for n, s in (getattr(self.svc.pool, "backends", None) or {}).items()
                if is_paid(s.config)}

    def _calls(self, backend: Any, now: float, from_ts: float,
               window_s: Optional[float] = None) -> list[dict]:
        life = CACHE_LIFE.get(getattr(backend, "cache_ttl", ""), CACHE_LIFE_S) \
            if backend.type == "anthropic-api" else CACHE_LIFE_S
        start = max(from_ts, now - (window_s or self.cfg.cache_window_minutes * 60))
        # (the calls before `from_ts` are not looked at at all: right after new settings a
        # conversation's first call has nothing it could read back)
        rows = self.db.reader().query(
            "SELECT ts, model, conversation, prompt_tokens, cached_tokens, context_tokens, wall_ms "
            "FROM perf_samples WHERE ts > ? AND backend=? AND conversation IS NOT NULL "
            "ORDER BY ts DESC LIMIT ?",
            (_iso(max(from_ts, start - life)), backend.name, MAX_ROWS))[::-1]
        calls = [c for c in judge_calls(rows, life) if c["ts"] >= start]
        if backend.type not in ("anthropic-compatible", "anthropic-api"):
            # not every server says what came from its cache: one that never did is not judged
            seen = self._get(f"seen:{backend.name}")
            says = set(seen.get("says") or []) | {r["model"] for r in rows
                                                  if r.get("cached_tokens")}
            if says != set(seen.get("says") or []):
                self._put(f"seen:{backend.name}", {**seen, "says": sorted(says)[-200:]})
            calls = [c for c in calls if c["model"] in says]
        return calls

    def check_cache(self) -> dict:
        """{backend: its verdict}, or {backend|provider: ...}; raises and ends the alarms. Each
        provider's calls on a backend are judged apart."""
        now, out = self.clock(), {}
        backends = self._backends() if self.cfg.enabled else {}
        for a in self.alarms():
            if a["id"].startswith("cache:") and alarm_backend(a["id"]) not in backends:
                self._end(a["id"], f"No longer watched: {alarm_backend(a['id'])}",
                          "The backend is off or gone, or the safeguards were switched off.")
        for name, b in backends.items():
            seen = self._get(f"seen:{name}")
            since = float(seen.get("from") or 0)
            recent = self._calls(b, now, since)
            on = {a["provider"]: a for a in self.alarms() if a["id"].startswith("cache:")
                  and alarm_backend(a["id"]) == name}
            for p in sorted({provider(c["model"]) for c in recent} | set(on)) or ["claude"]:
                aid, calls = cache_alarm_id(name, p), recent
                was = self._get(f"over:{aid}").get("ts") or 0
                if p in on:
                    calls = self._calls(b, now, max(since, float(on[p]["since"] or 0)), 86400)
                v = cache_verdict([c for c in calls if provider(c["model"]) == p
                                   and c["ts"] >= was], self.cfg, p in on)
                out[aid[6:]] = v
                if v["state"] == "alarm":
                    self._alarm(name, p, b, v, f"in {self.cfg.cache_window_minutes} minutes")
                elif v["state"] == "ok":
                    self._put(f"over:{aid}", {"ts": now})
                    self._end(aid, f"{name}: conversations come from the cache again",
                              f"The last {self.cfg.cache_min_calls} follow-up calls did.")
            if seen.get("trial"):
                for p in PROVIDERS:
                    if p not in on:
                        self.judge_trial(name, p)
        return out

    def _alarm(self, name: str, p: str, b: Any, v: dict, when: str) -> None:
        self._start(cache_alarm_id(name, p), f"{name}: conversations are read again on every call",
                    f"{v['again']} of the last {v['calls']} follow-up calls ({v['share']:g}%, {when}) "
                    f"read their history again instead of taking it from the cache: "
                    f"{_n(v['fresh'])} tokens ({', '.join(v['models'])}). {cache_reason(v, b)} "
                    + self.through(name, p), p)

    # -- local servers, and what every backend's cache gives --

    def _local(self) -> dict:
        paid = self._backends()
        return {n: s.config for n, s in (getattr(self.svc.pool, "backends", None) or {}).items()
                if n not in paid}

    def check_local(self) -> dict:
        """The same watch over local servers. Reading a history again costs time there and no
        money: a warning, never a stop."""
        now, out = self.clock(), {}
        backends = self._local() if self.cfg.enabled else {}
        cfg = self.cfg.model_copy(update={"cache_fresh_tokens": self.cfg.local_fresh_tokens})
        on = {a["id"][6:]: a for a in self.alarms() if a["id"].startswith("local:")}
        for name in set(on) - set(backends):
            self._end(f"local:{name}", f"No longer watched: {name}",
                      "The backend is off or gone, or the safeguards were switched off.")
        for name, b in backends.items():
            was = self._get(f"over:local:{name}").get("ts") or 0
            calls = self._calls(b, now, float(on[name]["since"] or 0), 86400) if name in on \
                else self._calls(b, now, was)
            v = out[name] = cache_verdict(calls, cfg, name in on)
            if v["state"] == "alarm" and name not in on:
                self._start(f"local:{name}", f"{name}: a local model reads conversations again",
                            f"{v['again']} of the last {v['calls']} follow-up calls "
                            f"({v['share']:g}%, in {cfg.cache_window_minutes} minutes) read their "
                            f"history again: {_n(v['fresh'])} tokens ({', '.join(v['models'])}). "
                            "That makes every answer wait. Often more conversations take turns "
                            "than the server has slots, or something changes the start of the "
                            "prompt each time.", "", "warning")
            elif v["state"] == "ok":
                self._put(f"over:local:{name}", {"ts": now})
                self._end(f"local:{name}", f"{name}: conversations come from the cache again",
                          f"The last {cfg.cache_min_calls} follow-up calls did.")
        return out

    def cache_shares(self) -> dict:
        """{backend: {calls, pct, again, state, keeps}} for the Backends page: how much of the
        follow-up calls' tokens came from the cache in the last 24 hours. `state` = "ok" | "bad"
        | "untold" (the server names no cached tokens) | "none" (no follow-up call yet)."""
        with self._lock:
            return self._cache_shares()

    def _cache_shares(self) -> dict:
        from .pool.caching import way
        now = self.clock()
        if self._shares and now - self._shares[0] < SHARES_KEEP_S:
            return self._shares[1]
        out = {}
        for name, s in (getattr(self.svc.pool, "backends", None) or {}).items():
            calls = self._calls(s.config, now, now - 86400, 86400)
            total, cached = sum(c["prompt"] for c in calls), sum(c["cached"] for c in calls)
            told = bool(calls)
            if not calls:
                told = not self.db.reader().query_one(
                    "SELECT 1 AS n FROM perf_samples WHERE backend=? AND ts > ? AND "
                    "conversation IS NOT NULL AND prompt_tokens >= ? GROUP BY conversation, model "
                    "HAVING COUNT(*) > 1 AND SUM(COALESCE(cached_tokens,0)) = 0 LIMIT 1",
                    (name, _iso(now - 86400), MIN_PROMPT_TOKENS))
            pct = round(100.0 * cached / total, 1) if total else None
            out[name] = {"calls": len(calls), "again": sum(c["again"] for c in calls), "pct": pct,
                         "state": ("ok" if pct >= SHARE_GOOD_PCT else "bad") if pct is not None
                         else "none" if told else "untold",
                         "keeps": way(getattr(s.config, "effective_flavor", None)).says}
        self._shares = (now, out)
        return out

    def check_shares(self) -> list[str]:
        """Once a day and connection: a day's follow-up calls mostly read their history again.
        (The watches above see a sudden change; this one a server that never kept anything.)"""
        day, out = _iso(self.clock())[:10], []
        on = {alarm_backend(a["id"]) for a in self.alarms() if a["id"].startswith("cache:")} | {
            a["id"][6:] for a in self.alarms() if a["id"].startswith("local:")}
        for name, v in (self.cache_shares() if self.cfg.enabled else {}).items():
            if v["state"] != "bad" or v["calls"] < self.cfg.cache_min_calls or name in on \
                    or self._get(f"share:{name}").get("day") == day:
                continue
            out.append(name)
            self._put(f"share:{name}", {"day": day})
            self.svc.control.raise_alert(
                f"cache_share:{name}:{day}", "usage", "warning",
                f"{name}: the prompt cache is hardly used",
                f"In the last 24 hours {v['pct']:g}% of the tokens of {v['calls']} follow-up calls "
                f"came from the cache ({SHARE_GOOD_PCT}% or more is normal). Nothing is stopped. "
                f"How it is kept there: {v['keeps']}.", {})
        return out

    # ------------------------------------------------------------------ the pace watch

    async def read_weekly(self) -> int:
        """One reading of every subscription's weekly window into ug_weekly."""
        import asyncio
        now, n, asked, best, figs, late = self.clock(), 0, {}, {}, {}, []
        for name, s in (getattr(self.svc.pool, "backends", None) or {}).items():
            c, kind, error, used, keyed, waits = s.config, takes_plan(s.config), "", {}, (), ()
            if not kind or kind == "other" and not any(claude_model(m) for m in
                                                       getattr(s, "models", None) or []):
                continue
            try:
                if kind == "cliproxy":
                    k, used, error, keyed, waits = await self._read_cliproxy(name, c, now)
                    n += k
                else:
                    who, root = self.reading_of(c), usage_root(c.url)
                    k = (root, *(who.values() if who else ()))
                    if k not in asked:   # one answer for every connection of the same account
                        asked[k] = await self._read_meridian(root, c.api_key, who)
                    late.append((name, c, k, who))
                    continue
            except Exception as e:                               # noqa: BLE001
                error = type(e).__name__
                log.warning("the weekly usage of %s was not read", name, exc_info=True)
            for p in PROVIDERS if kind == "cliproxy" else ["claude"]:
                self._keep_reading(name, p, now, used.get(p), error, p in keyed, p in waits)
        blind = await self._not_apart(asked, late)
        for name, c, k, who in late:
            used, resets_at, error, five = asked[k]
            if name in blind:
                self._keep_reading(name, "claude", now, None, blind[name], forget=True)
                continue
            if used is not None and used >= figs.get(key_of(c), (0, 0))[0]:
                figs[key_of(c)] = (used, resets_at)      # (two readings of one account: the fuller one counts)
            self._keep_reading(name, "claude", now, used, error, five=five)
        # (before the figures get their account's name; beside the event loop, because the lock may be held)
        await asyncio.to_thread(self._compare_now, now, figs)
        for name, c, k, who in late:
            a = self.account_of(name)
            if name not in blind and asked[k][0] is not None and asked[k][0] >= best.get(a, (0,))[0]:
                best[a] = asked[k][:2] + asked[k][3:]
        for a, (used, resets_at, five) in best.items():
            n += self._keep(a, now, used, resets_at, five)
        self._tried = True
        until, h = now - KEEP_READINGS_S, getattr(self.db, "history", None)
        self.db.execute("DELETE FROM ug_weekly WHERE ts < ?", (h.readings_until(until) if h else until,))
        return n

    def _compare_now(self, now: float, figs: dict) -> None:
        with self._lock:
            self.compare(now, figs)

    async def _not_apart(self, asked: dict, late: list) -> dict:
        """{connection: why its figures may be another account's}: Meridian was asked for its profile and
        may have answered for the one it uses itself (v0.181.425)."""
        mu, out, roots = getattr(self.svc, "meridian_usage", None), {}, {}
        for name, c, k, who in late:
            if mu is not None and who and who["profile"] and not mu.by_companion(who) and asked[k][0] is not None:
                roots.setdefault(k[0], []).append((name, c, k, who["profile"]))
        for root, rows in roots.items():
            # (figures that differ prove nothing: the active account's own move between two answers)
            if await mu.obeys_profile(root, rows[0][1].api_key, [p for *_, p in rows]) is not True:
                for name, _, _, p in rows:
                    out[name] = (f"this Meridian does not answer for the profile '{p}' that is asked for, so its "
                                 "figures could be another account's: update Meridian, or set 'usage read for "
                                 "profile' with the companion")
        return out

    async def _read_meridian(self, url: str, key: Optional[str], who: Optional[dict] = None) -> tuple:
        """(percent of the week used, when it starts over, why there is none, the 5-hour window:
        {used, resets_at} or None)."""
        snap = await self.svc.meridian_usage.snapshot(url, key, fresh=CHECK_EVERY_S / 2,
                                                      **({"who": who} if who else {}))
        if snap.get("fetch_error"):
            return None, None, str(snap["fetch_error"])[:200], None
        five = self.five_hours(snap)
        for b in snap.get("buckets") or []:
            if b.get("type") == "seven_day" and b.get("used") is not None \
                    and not b.get("contradicted"):
                return float(b["used"]) * 100, _ts(b.get("resets_at")), "", five
        return None, None, "its server names no weekly usage", five

    @staticmethod
    def five_hours(snap: dict) -> Optional[dict]:
        """{used (percent), resets_at} of the 5-hour window in Meridian's answer, when it applies."""
        return next(({"used": round(float(b["used"]) * 100, 1), "resets_at": _ts(b.get("resets_at"))}
                     for b in snap.get("buckets") or [] if b.get("type") == "five_hour" and b.get("used") is not None
                     and not b.get("contradicted") and not b.get("rolled_over")), None)

    async def _read_cliproxy(self, name: str, c: Any, now: float) -> tuple:
        """(readings kept, {provider: percent of the week used by its fullest account}, why there
        is none, the providers without a sign-in: their calls are paid by the token, and those
        with one that no call has been through yet: its first answer brings the figures)."""
        from .cliproxy_usage import _parse_ts
        cu = self.svc.cliproxy_usage
        info = {"name": c.name, "flavor": c.effective_flavor, "url": c.url,
                "management_key": c.management_key, "management_url": c.management_url,
                "usage_limit_pct": c.usage_limit_pct}
        if not cu.configured(info):
            return 0, {}, "it has no management key", (), ()
        n, names, full, new, snap = 0, set(), {}, set(), await cu.snapshot(info)
        if not snap.get("ok", True):
            return 0, {}, str(snap.get("error") or "it does not answer")[:200], (), ()
        for a in snap.get("accounts") or []:
            # by a hash of its name, so that another order moves no account's readings
            i = hashlib.sha256(str(a.get("label") or "").encode("utf-8", "replace")).hexdigest()[:6]
            while (a["provider"], i) in names:
                i += "+"
            names.add((a["provider"], i))
            if a.get("disabled"):
                continue
            # the figures are as old as the last answer that brought them: what was used since
            # then, also without Foundry, was not all used today
            seen = _parse_ts(a.get("observed_at"))
            if seen is None and not a.get("windows"):
                new.add(account_provider(f":{a['provider']}"))
            five = next(({"used": float(w["used"]), "resets_at": now + w["resets_in_s"] if w.get("resets_in_s") else None}
                         for w in a.get("windows") or [] if w.get("kind") == "session" and not w.get("scope")
                         and w.get("used") is not None and not w.get("rolled_over")), None)
            for w in a.get("windows") or []:
                if w.get("kind") == "weekly" and not w.get("scope") and w.get("used") is not None:
                    left = w.get("resets_in_s")
                    p = account_provider(f":{a['provider']}")
                    full[p] = max(full.get(p, 0.0), float(w["used"]))
                    if not w.get("rolled_over"):     # (a week that ended since: no reading of it)
                        n += self._keep(f"{name}:{a['provider']}#{i}", min(seen or now, now),
                                        float(w["used"]), now + left if left else None, five)
                    break
        has = {account_provider(f":{a['provider']}") for a in snap.get("accounts") or []
               if not a.get("disabled")}
        return n, full, "", tuple(p for p in PROVIDERS if p not in has), tuple(
            new - set(full))

    def _keep(self, account: str, now: float, used: float, resets_at: Optional[float],
              five: Optional[dict] = None) -> int:
        """`five` = the 5-hour window {used, resets_at}: only for the history file, no rule reads it here."""
        five = five or {}
        self.db.execute("INSERT OR REPLACE INTO ug_weekly (account, ts, used, resets_at, five, five_resets_at) "
                        "VALUES (?,?,?,?,?,?)", (account, now, round(used, 2), resets_at, five.get("used"),
                                                 five.get("resets_at")))
        return 1

    def pace(self, cfg: Any = None) -> dict:
        """{account: judge_pace} of every account with a reading from the last day."""
        cfg = cfg or self.cfg
        now, by = self.clock(), {}
        for r in self.db.query("SELECT account, ts, used, resets_at FROM ug_weekly WHERE ts >= ? "
                               "ORDER BY ts", (now - 2 * 86400,)):
            by.setdefault(r["account"], []).append(r)
        return {a: judge_pace(rs, now, cfg, p := account_provider(a),
                              self.pace_limits(p, self.account_named(a) if p == "claude" else "", cfg)) for a, rs in by.items()
                if rs[-1]["ts"] >= now - 86400}

    def _pace_of(self, p: str, a: str) -> dict:
        """pace() of one account's figures (ChatGPT and "all of Claude": of all of them)."""
        return {n: v for n, v in self.pace().items() if account_provider(n) == p
                and (p != "claude" or a in ("", "*") or self.account_named(n) == a)}

    def facts(self, p: str, aid: str) -> dict:
        """What an e-mail about it may name (alert_ways.FACTS): never the alarm's own text."""
        kind, _, account = aid.partition(":")
        try:
            used = [v for v in self._pace_of(p, self.alarm_account(p, aid) if aid else "").values()
                    if v["used"] is not None]
        except Exception:                                        # noqa: BLE001
            used = []
        out = {"provider": PROVIDERS.get(p, ""), "reason": kind}
        if used:
            out["percent"] = max(v["used"] for v in used)
        if kind in ("daily", "runout", "cache", "local"):
            out["connection"] = account if kind == "local" else alarm_backend(aid)
        return out

    def figures_age(self, p: str, a: str = "") -> str:
        """How old the usage figures behind a stop are: they can stand still for an hour."""
        ts = max((v["read_ts"] for v in self._pace_of(p, a).values() if v.get("read_ts")), default=None)
        return "" if ts is None else f" The usage figures were last read {_span(self.clock() - ts)} ago." \
            if self.clock() - ts >= 90 else " The usage figures were read just now."

    def shares(self) -> dict:
        """usage_share.by_account, kept for ten minutes."""
        from . import usage_share
        now = self.clock()
        if self._outside is None or not 0 <= now - self._outside[0] < 600:
            try:
                self._outside = (now, usage_share.by_account(self))
            except Exception:                                    # noqa: BLE001
                log.warning("the share outside Foundry was not estimated", exc_info=True)
                self._outside = (now, {})
        return self._outside[1]

    def check_pace(self) -> dict:
        cfg = self.cfg                   # one for the whole look, also when it is saved meanwhile
        out = self.pace(cfg) if cfg.enabled and cfg.pace_alarm else {}
        for a in self.alarms():
            kind, _, account = a["id"].partition(":")
            if kind in ("daily", "runout") and account not in out:
                self._end(a["id"], f"No longer watched: {account}",
                          "Its weekly usage was not read for a day, or this watch was "
                          "switched off.")
        for account, p in out.items():
            backend, _, kind_of = account.rpartition(":")
            prov = account_provider(account)
            if prov == "claude" and self.account_named(account):
                backend = self.label(self.account_named(account))      # (its connection's name now)
            who = f"{PROVIDERS.get(prov) or kind_of.partition('#')[0]} ({backend})"
            left = max(0.0, (p["resets_at"] or 0) - self.clock())
            limit, runout_from = self.pace_limits(prov, self.account_named(account), cfg)
            for kind, title, over in (
                    ("daily", f"{who}: {p['day'] or 0:g}% of the week used within a day",
                     (p["day"] or 0) <= limit * 0.8),
                    ("runout", f"{who}: at this pace the week is used up too early",
                     not p["runs_out_at"] or p["runs_out_at"] >= (p["resets_at"] or 0)
                     or (p["used"] or 0) < runout_from)):
                aid = f"{kind}:{account}"
                alarm = self._get(f"alarm:{aid}")
                was = bool(alarm.get("on"))
                # the owner raised the limit, and this day is within the new one: over at once,
                # and not only well below it
                raised = kind == "daily" and was and not p[kind] and limit > (
                    alarm.get("limit") or limit)
                if p[kind] and not was:
                    empty = p["runs_out_at"]
                    self._start(aid, title, (
                        f"{p['used']:g}% of the weekly window is used, {p['day']:g}% of it in the "
                        f"last {max(1, round(p['day_known_s'] / 3600))} hours"
                        + (f" (your limit for a day is {limit:g}%)"
                           if kind == "daily" else "")
                        + (f". At this pace it is used up in {_span(empty - self.clock())}; it "
                           f"starts over in {_span(left)}" if empty and left else "") + ". "
                        + self.through(backend, prov)), prov)
                elif was and (over or raised):
                    self._end(aid, f"{who}: within your new limit for a day ({limit:g}%)"
                              if raised and not over else f"{who}: the pace is normal again",
                              f"{p['used'] or 0:g}% of the weekly window is used, "
                              f"{p['day'] or 0:g}% in the last day.")
                alarm = self._get(f"alarm:{aid}") if kind == "daily" else {}
                if alarm.get("on") and alarm.get("limit") != limit:
                    self._put(f"alarm:{aid}", {**alarm, "limit": limit})
        return out

    def through(self, backend: str, p: str) -> str:
        try:
            return self._through(backend, p)
        except Exception:                                        # noqa: BLE001
            log.warning("what went through Foundry was not read", exc_info=True)
            return ""                    # never in the way of a stop

    def _through(self, backend: str, p: str) -> str:
        """What went through Foundry in the last 24 hours on this subscription, and who used the
        most: the weekly window counts everything, also a chat that never came here."""
        from .pool.protocols import anthropic_address
        conf = {n: s.config for n, s in (getattr(self.svc.pool, "backends", None) or {}).items()}
        calls = new = cached = 0
        claude = p == "claude"
        acct = self.account_of(backend) if claude and len(self.accounts()) > 1 else ""
        by: dict[str, int] = {}
        for r in self.db.reader().query(
                "SELECT backend, model, project_id, work_task_id, persona, COUNT(*) AS n, "
                "SUM(COALESCE(prompt_tokens,0)) AS p, SUM(COALESCE(cached_tokens,0)) AS c, "
                "SUM(COALESCE(completion_tokens,0)) AS o FROM perf_samples WHERE ts >= ? "
                "GROUP BY backend, model, project_id, work_task_id, persona",
                (_iso(self.clock() - 86400),)):
            b = conf.get(r["backend"])
            if provider(r["model"]) != p or (b is None if claude
                                                      else r["backend"] != backend):
                continue
            if acct and not self.mine(p, acct, r["backend"]):
                continue                                         # another Claude account
            if claude and anthropic_address(b.url):
                continue                                         # paid per token, no subscription
            fresh = max(0, r["p"] - r["c"]) + r["o"]
            calls, new, cached = calls + r["n"], new + fresh, cached + r["c"]
            who = "/".join(x for x in (r["project_id"], r["work_task_id"]) if x) \
                or r["persona"] or "other programs"
            by[who] = by.get(who, 0) + fresh
        if not calls:
            return ("None of it went through Foundry in the last 24 hours: it was used directly, "
                    + ("for example in Claude Code." if claude else "for example in Codex."))
        top = sorted(by.items(), key=lambda kv: -kv[1])[:3]
        return (f"Through Foundry in the last 24 hours: {_n(calls)} calls with {_n(new)} new and "
                f"{_n(cached)} cached tokens; most by "
                + ", ".join(f"{w} ({100 * v / max(1, new):.0f}%)" for w, v in top)
                + ". What is used without Foundry, for example in "
                + ("Claude Code" if claude else "Codex")
                + ", counts in the week too and is not in these numbers.")

    # ------------------------------------------------------------------ the clock

    async def tick(self) -> None:
        """Called every 15 seconds; does something once a minute, and reads the weekly windows
        every ten."""
        import asyncio
        now = self.clock()
        if now - self._checked < CHECK_EVERY_S:
            return await self.collect_all()
        self._checked = now
        watched = any(now < float(a.get("until") or 0) or a.get("how") == "quick"
                      for p in PROVIDERS for a in self._by("allow", p).values())
        # one without figures is asked again at the next look: it may only have started later
        every = CHECK_EVERY_S if self.signin.in_doubt() or any(self.unguarded(n, p) for n, p in self.plans()) else \
            READ_WATCHED_S if watched else READ_EVERY_S
        if self.cfg.enabled and now - self._read >= every:
            self._read = now
            for name, look in (("signin", self.signin.read), ("weekly", self.read_weekly)):
                try:                     # (what fails here keeps none of the checks below from its work)
                    await look()
                    self._works(name)
                except Exception as e:                           # noqa: BLE001
                    log.exception("usage guard: %s failed", name)
                    self._fails(name, e)
        await asyncio.to_thread(self.check)
        await self.collect_all()

    def saved(self, before: Any = None, after: Any = None) -> None:
        """The configuration was saved: a changed backend is on trial from now on."""
        old = getattr(self.svc.config_store, "before_save", None)
        try:
            cuts, own = (plan_cutoffs(old), own_of(old)) if old is not None else ({}, {})
        except Exception:                                        # noqa: BLE001
            cuts, own = {}, {}
        self.note_cutoffs(cuts)
        self.note_own_limits(own)
        if self._lock.acquire(timeout=0.5):      # else the look of this minute does it
            try:
                self.note_settings()
            finally:
                self._lock.release()

    def check(self) -> dict:
        """Everything once. A step that fails keeps none of the others from its work, and one
        that fails again and again is an alert of its own: then this part watches nothing."""
        out: dict = {}
        with self._lock:
            for name, step in (("accounts", self.settle_rows), ("cutoffs", self.note_cutoffs), ("limits", self.note_own_limits), ("settings", self.note_settings),
                               ("pace", self.check_pace), ("cache", self.check_cache),
                               ("local", self.check_local), ("shares", self.check_shares),
                               ("unguarded", self.check_readings), ("profiles", self.check_named), ("stop", self.judge_stop)):
                try:
                    out[name] = step()
                    self._works(name)
                except Exception as e:                           # noqa: BLE001
                    log.exception("usage guard: %s failed", name)
                    self._fails(name, e)
        return out

    def _works(self, name: str) -> None:
        if self._failed.pop(name, 0) >= FAILS:
            self.svc.control._resolve(f"usage_blind:{name}", "it works again")

    def _fails(self, name: str, e: Exception) -> None:
        n = self._failed[name] = self._failed.get(name, 0) + 1
        if n == FAILS:
            try:
                self.svc.control.raise_alert(
                    f"usage_blind:{name}", "usage", "critical", "A usage safeguard does not work",
                    f"Its step '{name}' failed {n} times in a row ({type(e).__name__}). Until it "
                    "works again it stops nothing; the router's log says more.", {})
            except Exception:                                    # noqa: BLE001
                log.exception("usage guard: the alert was not raised")

    def view(self) -> dict:
        """What the settings page shows."""
        from .usage_stop import COMMAND, confirm_text, the_owner, who_may
        who = who_may(self.svc.config_store.config)
        return {"settings": self.cfg.model_dump(), "alarms": self.alarms(), "hold": self.hold(),
                "stops": [{**s, "confirm": confirm_text(s["provider"])} for s in self.stops()],
                "allow": {p: next(iter(by.values())) for p in PROVIDERS if (by := self._by("allow", p))},
                "allows": [{**v, "provider": p, "account": a, "name": self.who(p, a)} for p in PROVIDERS
                           for a, v in self._by("allow", p).items()],
                "names": PROVIDERS, "accounts": self.account_rows(), "unnamed": self.unnamed(), "log": self.log(), "past": self.past(),
                # "admin_key_needed": the page asks for the key when something is clicked
                "may": bool(the_owner()) or who["code"] == "admin_key_needed", **who,
                "command": COMMAND, "pace": self.pace(), "share": self.shares(),
                "readings": [{"backend": n, "provider": p, **self._get(f"reading:{p}:{n}"),
                              "unguarded": self.unguarded(n, p)} for n, p in self.plans()],
                "trials": {n: t for n in self._backends()
                           if (t := self._get(f"seen:{n}").get("trial"))}}


def _span(seconds: float) -> str:
    h = max(0, seconds) / 3600
    return f"{round(h)} hours" if h >= 2 and h < 48 else f"{h / 24:.1f} days" if h >= 48 \
        else f"{max(1, round(h * 60))} minutes"


# --------------------------------------------------------------------------- the wrong kind

WRONG_KIND = ("Meridian answers at this address, and the backend is set to the kind 'Anthropic "
              "API'. The kind that fits is 'Meridian (Claude subscription)' "
              "(anthropic-compatible): then its usage windows are read, and its calls are not counted as paid per token.")
_PROBED: dict[str, tuple[float, bool]] = {}
PROBE_KEEP_S = 600


async def wrong_kind(svc, backend: Any) -> str:
    """Why this backend's kind does not fit ("" = it does, or nobody answers). Only a backend of
    the kind "anthropic-api" away from Anthropic's own address is asked, at its /health."""
    from .pool.protocols import anthropic_address
    if getattr(backend, "type", "") != "anthropic-api" or anthropic_address(backend.url):
        return ""
    hit = _PROBED.get(backend.url)
    if not hit or time.monotonic() - hit[0] > PROBE_KEEP_S:
        try:
            h = await svc.meridian_usage.health(backend.url, backend.api_key)
        except Exception:                                        # noqa: BLE001
            return ""                    # it answers something else there: no Meridian
        if not h.get("reachable"):
            return ""
        # Meridian's /health names the Claude sign-in; another proxy's does not
        hit = (time.monotonic(), bool(h.get("mode") or h.get("logged_in")
                                      or h.get("subscription_type")))
        _PROBED[backend.url] = hit
    return WRONG_KIND if hit[1] else ""
