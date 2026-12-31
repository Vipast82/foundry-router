"""How much of a subscription's week went through Foundry, and how much outside it (v0.181.407).

An estimate, and the page says so. The subscription tells only a percentage. The hours in which
that percentage rose the least for the tokens Foundry sent (weighted by their price) are taken as
hours in which nearly everything went through Foundry; they give the percent a token costs. What
the week holds beyond that was used elsewhere. With steady use elsewhere that part is really
larger, so it is a "at least"."""

from __future__ import annotations

import datetime as dt
import statistics
from typing import Optional

STEP_PCT = 2.0                   # a piece of the week is judged once it holds this much
MIN_PIECES = 4
WEEK_S = 7 * 86400


def weight(model: str, prompt: int, cached: int, output: int) -> float:
    from . import usage
    if usage.anthropic_price(model):
        return usage.anthropic_api_cost(model, prompt, cached, output)
    return (max(0, prompt - cached) + 0.1 * cached + 6 * output) / 1e6   # (the usual proportions)


def estimate(readings: list, hours: dict) -> Optional[dict]:
    """readings: [(ts, percent used)] of one week, oldest first; hours: {ts of an hour's start:
    weight of what Foundry sent in it}. None = too little to say."""
    if len(readings) < 2:
        return None
    ordered = sorted(hours.items())
    pieces, start = [], readings[0]
    for r in readings[1:]:
        if r[1] - start[1] >= STEP_PCT:
            # (an hour counts by the share of it that lies in the piece)
            sent = sum(w * max(0.0, min(h + 3600, r[0]) - max(h, start[0])) / 3600
                       for h, w in ordered if h < r[0] and h + 3600 > start[0])
            pieces.append((r[1] - start[1], sent))
            start = r
    used, sent = sum(p for p, _ in pieces), sum(w for _, w in pieces)
    busy = [(p, w) for p, w in pieces if w > 0 and w >= 0.25 * statistics.median(
        x for _, x in pieces)]
    if len(busy) < MIN_PIECES:
        return None
    ratio = sorted(p / w for p, w in busy)
    per = ratio[(len(ratio) - 1) // 4]
    through = min(used, per * sent)
    return {"through_pct": round(100 * through / used), "outside_pct": 100 - round(100 * through / used),
            "of_pct": round(used, 1)}


def by_account(guard) -> dict:
    """{account: estimate()} for the accounts with readings, this week."""
    from .pool.protocols import anthropic_address
    from .usage_guard import _iso, account_provider, provider
    now = guard.clock()
    conf = {n: s.config for n, s in (getattr(guard.svc.pool, "backends", None) or {}).items()}
    rows = guard.db.reader().query(
        "SELECT substr(ts,1,13) AS h, backend, model, SUM(COALESCE(prompt_tokens,0)) AS p, "
        "SUM(COALESCE(cached_tokens,0)) AS c, SUM(COALESCE(completion_tokens,0)) AS o FROM "
        "perf_samples WHERE ts >= ? GROUP BY 1, 2, 3", (_iso(now - WEEK_S),))
    out = {}
    for account, p in guard.pace().items():
        prov, backend = account_provider(account), account.rpartition(":")[0]
        mine = guard.account_named(account) if prov == "claude" and len(guard.accounts()) > 1 else ""
        since = max(now - WEEK_S, (p.get("resets_at") or 0) - WEEK_S)
        rs: list = []
        for r in guard.db.query("SELECT ts, used FROM ug_weekly WHERE account=? AND ts >= ? ORDER BY "
                                "ts", (account, since)):
            if rs and r["used"] < rs[-1][1]:
                if r["used"] < rs[-1][1] / 2:
                    rs = []                              # a new week began
                else:
                    continue
            rs.append((r["ts"], r["used"]))
        hours: dict = {}
        for r in rows:
            b = conf.get(r["backend"])
            if mine and not guard.mine(prov, mine, r["backend"]):
                continue
            if provider(r["model"]) != prov or (
                    b is None or anthropic_address(b.url) if prov == "claude" else r["backend"] != backend):
                continue
            h = dt.datetime.fromisoformat(r["h"] + ":00:00+00:00").timestamp()
            hours[h] = hours.get(h, 0.0) + weight(r["model"], r["p"], r["c"], r["o"])
        e = estimate(rs, hours)
        if e:
            out[account] = e
    return out
