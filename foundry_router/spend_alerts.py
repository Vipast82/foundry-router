"""Messages about calls paid by the token (v0.181.407): the first one of a day, then shares of the
owner's daily and weekly limit, or dollar steps where no daily limit is set.

Looked at once a minute, from request_log, the same sums the limits themselves use (the last 24
hours, the last 7 days). A step is told once, and again only after the sum had fallen below it
and a day (a week) has gone by. No call is refused here: guardrails.py does that."""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from . import usage

log = logging.getLogger(__name__)

EVERY_S = 60
SHARES = (50, 80, 100)
KEY = "money_told"
PERIODS = {"day": ("-1 day", 86400, "in the last 24 hours", "daily", "24h"),
           "week": ("-7 days", 7 * 86400, "in the last 7 days", "weekly", "week")}


def _uj(v: Any) -> list:
    try:
        got = json.loads(v or "[]")
    except ValueError:
        return []
    return [x for x in got if isinstance(x, dict)] if isinstance(got, list) else []


class SpendAlerts:
    def __init__(self, svc, clock=None):
        self.svc = svc
        self.clock = clock or svc.alerts.clock
        self._at = 0.0
        self._looked = 0                 # request_log rows up to here were looked at for "the first"

    # ------------------------------------------------------------------ what was paid

    def _paid_backends(self) -> dict:
        """The connections where a call is billed, by name."""
        from .connections import per_use
        out = {}
        for n, s in (getattr(self.svc.pool, "backends", None) or {}).items():
            try:
                if per_use(s.config):
                    out[n] = s.config
            except Exception:                                    # noqa: BLE001
                continue
        return out

    def _rows(self, since: str, paid: dict, after: int = 0) -> list:
        """The requests with a paid call since then, oldest first: [{persona, id, ts, calls, usd}].
        (Sorted here: ORDER BY id would have SQLite read the whole log instead of its times.)"""
        out = []
        marks = ",".join("?" * len(paid)) or "NULL"
        for r in self.svc.db.reader().query(
                "SELECT id, ts, persona, est_cost_usd, models_used, served_backend FROM request_log "
                f"WHERE {usage.SINCE} AND (est_cost_usd > 0 OR served_backend IN ({marks})) "
                "AND id > ?", (since, since, *paid, after)):
            calls = [c for c in _uj(r["models_used"])
                     if (c.get("est_cost_usd") or 0) > 0 or c.get("backend") in paid]
            if calls or (r["est_cost_usd"] or 0) > 0:
                out.append({**r, "calls": calls})
        return sorted(out, key=lambda r: r["id"])

    @staticmethod
    def _most(rows: list, what: str) -> str:
        """The connection (or persona) most of it went to."""
        by: dict[str, float] = {}
        for r in rows:
            if what == "persona":
                by[r["persona"] or "?"] = by.get(r["persona"] or "?", 0) + (r["est_cost_usd"] or 0)
                continue
            for c in r["calls"] or [{"backend": r["served_backend"], "est_cost_usd": r["est_cost_usd"]}]:
                b = str(c.get("backend") or "a tool")
                by[b] = by.get(b, 0) + (c.get("est_cost_usd") or 0)
        return max(by, key=by.get, default="")

    def _priced(self, name: str, model: str, conf: Any) -> bool:
        if getattr(conf, "type", "") == "anthropic-api":
            return usage.anthropic_price(model) is not None
        meta = self.svc.registry.get(model) or {}
        return any(meta.get(k) is not None and float(meta[k]) >= 0
                   for k in ("cost_per_1k_input", "cost_per_1k_output"))

    def unknown_prices(self) -> list:
        """[{backend, model, counted}] of the last 7 days whose price is not known: `counted` as
        another model's, or as nothing."""
        paid, seen = self._paid_backends(), {}
        for r in self._rows("-7 days", paid) if paid else []:
            for c in r["calls"]:
                b, m = str(c.get("backend") or ""), str(c.get("model") or "")
                if b in paid and m and (b, m) not in seen:
                    seen[(b, m)] = self._priced(b, m, paid[b])
        return [{"backend": b, "model": m, "counted": usage.UNKNOWN_AS
                 if getattr(paid[b], "type", "") == "anthropic-api" else ""}
                for (b, m), known in sorted(seen.items()) if not known]

    # ------------------------------------------------------------------ the steps

    def _caps(self) -> dict:
        g = self.svc.config_store.config.guardrails
        return {"day": g.daily_spend_cap_usd, "week": g.weekly_spend_cap_usd}

    def view(self) -> dict:
        caps = self._caps()
        return {"day": round(usage.spend_since(self.svc.db, "-1 day"), 4),
                "week": round(usage.spend_since(self.svc.db, "-7 days"), 4),
                "day_limit": caps["day"], "week_limit": caps["week"],
                "unknown_prices": self.unknown_prices()}

    def tick(self) -> Optional[list]:
        now = self.clock()
        if 0 <= now - self._at < EVERY_S:
            return None
        self._at = now
        cfg = self.svc.config_store.config.alerts
        return self.check() if cfg.enabled and cfg.money else None

    def check(self) -> list:
        cfg, now, out = self.svc.config_store.config.alerts, self.clock(), []
        al = self.svc.alerts
        told = dict(al._get(KEY) or {})
        before = json.dumps(told, sort_keys=True)
        paid = self._paid_backends()
        day = f"{al.localtime(now):%Y-%m-%d}"
        if told.get("first") != day:
            top = self.svc.db.reader().query_one("SELECT MAX(id) AS n FROM request_log") or {}
            today = [r for r in self._rows("-1 day", paid, self._looked)
                     if self._day_of(r["ts"]) == day]
            self._looked = int(top.get("n") or 0)
            if today:
                told["first"] = day
                out.append(self._first(today[0], day))
        caps, now_on = self._caps(), {"first"}
        for period, (since, length, words, limit, short) in PERIODS.items():
            cap = caps[period]
            if cap is None and period == "week":
                continue
            total = usage.spend_since(self.svc.db, since)
            # (another limit has steps of its own: told again when it is used up as well)
            steps = [(f"{period}:{cap:g}:{n}", cap * n / 100) for n in SHARES] if cap else \
                [(f"{period}:${s:g}", s) for s in cfg.money_steps] if cap is None else []
            due = []
            now_on.update(key for key, _ in steps)
            for key, at in steps:
                t = told.get(key)
                if total < at:
                    if t and not t.get("under"):
                        told[key] = {**t, "under": True}
                elif not t or t.get("under") and now - float(t["ts"]) >= length:
                    due.append((key, at))
                    told[key] = {"ts": now}
            if due:                          # several at once: the highest says it all
                rows = self._rows(since, paid)
                out.append(self._step(period, *due[-1], total, cap, steps, rows, now))
        told = {k: v for k, v in told.items() if k in now_on}
        if json.dumps(told, sort_keys=True) != before:
            al._put(KEY, told)
        for key, severity, title, text, facts in out:
            self.svc.control.raise_alert(key, "money", severity, title, text, {"facts": facts})
        return [o[0] for o in out]

    def _day_of(self, ts: str) -> str:
        import datetime as dt
        try:
            t = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            return ""
        t = t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
        return f"{self.svc.alerts.localtime(t.timestamp()):%Y-%m-%d}"

    def _first(self, r: dict, day: str) -> tuple:
        b, usd = self._most([r], "connection"), float(r["est_cost_usd"] or 0)
        c = next((c for c in r["calls"] if c.get("backend") == b), {})
        return (f"money_first:{day}", "warning", "The first call paid per use today",
                f"Connection {b}" + (f", model {c['model']}" if c.get("model") else "")
                + f", persona {r['persona'] or '?'}: "
                + (f"${usd:.4f}." if usd else "its price is not known, so it counts as nothing.")
                + " Calls like this cost money each time; a subscription's do not.",
                {"connection": b, "dollars": round(usd, 4), "period": "day"})

    def _step(self, period: str, key: str, at: float, total: float, cap: Optional[float], steps: list,
              rows: list, now: float) -> tuple:
        since, length, words, limit, short = PERIODS[period]
        b, p = self._most(rows, "connection"), self._most(rows, "persona")
        full = key == steps[-1][0]
        title = f"{key.rpartition(':')[2]}% of the {limit} limit for paid calls is used" if cap else \
            f"More than ${at:g} paid per use within a day"
        text = f"${total:.2f} {words}" + (f" of ${cap:g}" if cap else "; no daily limit is set") + "."
        if b:
            text += f" Most of it: connection {b}, persona {p}."
        if cap and full:
            text += " Paid models are refused from here on; local ones and subscriptions go on."
        facts = {"dollars": round(total, 2), "period": short, "connection": b}
        if cap:
            facts.update(limit_dollars=cap, percent=round(100 * total / cap))
        return (f"money:{key}:{int(now)}", "critical" if full else "high", title, text, facts)
