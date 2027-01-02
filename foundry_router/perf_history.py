"""Per-model-call performance time-series — the data behind the Performance tab.

The `models` table holds rolling AVERAGES (great for "how fast is this model?"),
but an average can't answer "WHEN did it start degrading?" over a two-day sprint,
or "does speculative acceptance fall as the KV context fills toward its cap?".
Those need the raw samples over time, which is what this module records and
queries. One row per completed model call, with every metric the backend
reported plus the derived rates, pruned to a retention window so a long run
doesn't grow the DB without bound.

Kept deliberately backend-agnostic: any field a backend doesn't report is stored
NULL rather than a misleading zero, so charts can skip gaps instead of drawing
false dips.

Run labels: every sample is stamped with the operator's current run label (set
in the Performance tab, e.g. "2x4060ti-16gb" then "2x2080ti-22gb"), so a
hardware or config change can be compared side by side per model instead of
the new numbers blurring into the old averages. Clearing (clear_samples) is the
other half: wipe a model / backend / run and start clean.
"""

from __future__ import annotations

import random
import statistics
import threading
from typing import Any, Optional

from .db import Database, since, utcnow
from .livecount import BURST, MAX_ESTIMATED
from .objkey import key_of

# Retention: how far back samples are kept (config `perf.retention_days`,
# default 14). A multi-day sprint is the use case, so two weeks comfortably
# covers "compare this run to the last one" while capping unbounded growth.
# Pruned opportunistically (see record_sample) and by the retention loop.
RETENTION_DAYS = 14

# name of a backend -> "local" | "subscription" | None (unknown). Set by the
# service so a run label is stamped on local backends only.
_backend_kind = lambda name: None                              # noqa: E731


_retention_fn = lambda: RETENTION_DAYS                         # noqa: E731


def retention_days() -> int:
    try:
        return max(1, int(_retention_fn()))
    except Exception:                                          # noqa: BLE001
        return RETENTION_DAYS


def configure(retention=None, backend_kind=None) -> None:
    """retention: days or a callable returning them (config perf.retention_days,
    read on every prune so a saved change is live)."""
    global _retention_fn, _backend_kind
    if retention is not None:
        _retention_fn = retention if callable(retention) else (lambda d=int(retention): d)
    if backend_kind is not None:
        _backend_kind = backend_kind


def prune(db: Database, days: Optional[int] = None) -> int:
    """Delete samples older than the retention window."""
    return db.delete_in_steps("perf_samples", "datetime(ts) < datetime('now', ?)",
                              (f"-{int(days or retention_days())} days",), ordered=True)


RUN_LABEL_KEY = "perf_run_label"


def get_run_label(db: Database) -> str:
    try:
        return db.kv_get(RUN_LABEL_KEY) or ""
    except Exception:
        return ""


def set_run_label(db: Database, label: str) -> str:
    label = (label or "").strip()[:64]
    if label:
        db.kv_set(RUN_LABEL_KEY, label)
    else:
        db.kv_del(RUN_LABEL_KEY)
    return label


# No GPU this router drives prefills faster than this; a rate above it is an
# unreported prompt-cache hit, not throughput (v0.181.211).
MAX_PLAUSIBLE_PREFILL_TPS = 50_000.0
# The same for a writing speed the router worked out itself from a stream (v0.181.402): about
# 3,700 t/s was on the Live page for Claude, whose answer had arrived in one go. Such a call is
# marked when it ends (livecount.py); figures from before are not shown above this.
MAX_ESTIMATED_DECODE_TPS = MAX_ESTIMATED

# The absolute ceiling catches only the big cache hits. Probing the brain lane
# directly (v0.181.212) showed its server reports timings.prompt_n as the WHOLE
# prompt even when it reused its cache, and sends no cache_n: the same 3,428
# token prompt twice gave 943 t/s cold and 44,869 t/s cached - under the
# ceiling. So a rate is also judged against what that model on that backend
# has actually measured: far above its own recent median, with the backend
# reporting nothing cached, it is a cache hit and not a speed.
UNREPORTED_CACHE_RATIO = 5.0
PREFILL_MIN_TOKENS = 512          # below this a prefill is overhead, not a rate
_COLD_MIN = 8                     # history needed before a rate is judged
_COLD_WINDOW = 60
_COLD_STREAK = 8                  # this many rejections in a row = a real shift
_cold: dict = {}                  # (backend, model) -> {"rates": [...], "streak": n}
_cold_lock = threading.Lock()


def _cold_history(db: Database, backend: str, model: str) -> dict:
    """The recent plausible prefill rates for one model on one backend, read
    from the database the first time and kept in memory after.

    Keyed by model as well as backend: a backend that swaps a 35B model for a
    4B one has not become five times faster, it is a different thing to
    measure, and it starts with no history rather than being judged by the
    old one's."""
    # the database is part of the key: one process can hold more than one
    # (the tests do), and one database's history must not judge another's
    where = getattr(db, "path", None) or getattr(getattr(db, "_db", None), "path", None) \
        or key_of(db)
    key = (where, backend or "", model or "")
    with _cold_lock:
        if key in _cold:
            return _cold[key]
    rates: list = []
    try:
        rows = db.query(
            "SELECT prefill_tps FROM perf_samples WHERE backend=? AND model=? "
            "AND prefill_tps IS NOT NULL AND prefill_tps <= ? AND timing_src='server' "
            "AND COALESCE(NULLIF(prefill_tokens, 0), prompt_tokens, 0) >= ? "
            "ORDER BY id DESC LIMIT ?",
            (key[1], key[2], MAX_PLAUSIBLE_PREFILL_TPS, PREFILL_MIN_TOKENS, _COLD_WINDOW))
        rates = [float(r["prefill_tps"]) for r in rows][::-1]
    except Exception:                                          # noqa: BLE001
        rates = []
    with _cold_lock:
        return _cold.setdefault(key, {"rates": rates, "streak": 0})


def unreported_cache_hit(db: Database, backend: str, model: str,
                         rate: Optional[float], prefill_n: int,
                         cached_tokens: int) -> bool:
    """Whether this prefill rate is a cache hit the backend did not report.

    Never when the backend reported a cached count (its prefill count already
    excludes the cache, so the rate is honest), never for a short prompt, and
    never before there is enough history to judge by. Eight rejections in a
    row are a real change - a faster card, a new build - not eight cache hits,
    so the history is restarted from them rather than refusing every rate the
    faster hardware produces for ever."""
    if rate is None or cached_tokens or (prefill_n or 0) < PREFILL_MIN_TOKENS:
        return False
    h = _cold_history(db, backend, model)
    with _cold_lock:
        rates = h["rates"]
        if len(rates) >= _COLD_MIN and rate > UNREPORTED_CACHE_RATIO * statistics.median(rates):
            h["streak"] += 1
            h.setdefault("rejected", []).append(rate)
            if h["streak"] < _COLD_STREAK:
                return True
            # a sustained shift: start again from what is being measured now
            h["rates"] = list(h.get("rejected") or [])[-_COLD_WINDOW:]
            h["streak"], h["rejected"] = 0, []
            return False
        h["streak"], h["rejected"] = 0, []
        rates.append(rate)
        del rates[:-_COLD_WINDOW]
        return False


def reset_cold_history() -> None:
    """For tests, and for a caller that knows the hardware changed."""
    with _cold_lock:
        _cold.clear()


def _rate(n: Optional[int], duration_ns: Optional[int]) -> Optional[float]:
    """tokens/sec from a count and a nanosecond duration, or None when either is
    missing (so a backend that reports no timing leaves a gap, not a zero)."""
    if n and duration_ns and duration_ns > 0:
        return round(n / (duration_ns / 1e9), 2)
    return None


def _pct(num: Optional[int], denom: Optional[int]) -> Optional[float]:
    if num and denom and denom > 0:
        return round(100.0 * min(num, denom) / denom, 1)
    return None


def record_sample(db: Database, *, model: str, backend: str = "", persona: str = "",
                  mode: str = "", prompt_tokens: int = 0, completion_tokens: int = 0,
                  cached_tokens: int = 0, draft_n: int = 0, draft_n_accepted: int = 0,
                  eval_duration_ns: int = 0, prompt_eval_duration_ns: int = 0,
                  ttft_ms: Optional[float] = None, wall_ms: Optional[int] = None,
                  finish_reason: str = "", prefill_tokens: int = 0,
                  reasoning_tokens: int = 0, load_duration_ns: int = 0,
                  timing_source: str = "", run_label: Optional[str] = None,
                  headers_ms: float = 0, start_ms: float = 0,
                  tcp_retrans: Optional[int] = None,
                  tcp_rwnd_ms: Optional[float] = None,
                  client_gap_ms: Optional[float] = None, client_tool: str = "",
                  router_ms: Optional[float] = None,
                  arrived_at: Optional[str] = None, sent_at: Optional[str] = None,
                  first_token_at: Optional[str] = None,
                  prev_reply_at: Optional[str] = None,
                  clock_diff_ms: Optional[float] = None,
                  queue_ms: Optional[float] = None,
                  cache_write_tokens: int = 0, conversation: str = "",
                  context_tokens: int = 0, streamed: Optional[bool] = None) -> None:
    """Write one completed model call's metrics as a time-series point. Derived
    rates/percentages are computed here so every reader gets them consistently.
    Best-effort: a logging failure must never break the request that produced it.

    prefill_tokens: the tokens actually processed during prefill (llama.cpp's
    timings.prompt_n — excludes cache hits). Prefill tok/s divides THAT by the
    prefill time; 0 falls back to prompt_tokens (Ollama reports them as one)."""
    decode_tps = _rate(completion_tokens, eval_duration_ns)
    if timing_source == BURST:
        # handed over at once, or a part of it hidden: the time is kept, no speed (v0.181.402)
        decode_tps = None
    prefill_tps = _rate(prefill_tokens or prompt_tokens, prompt_eval_duration_ns)
    if prefill_tps is not None and prefill_tps > MAX_PLAUSIBLE_PREFILL_TPS:
        # Not a speed: a prompt served from the KV cache by a backend that did
        # not say so. The brain lane reported 31,895 tokens "prefilled" in
        # 104 ms (307,570 t/s) with cached_tokens 0, and a handful of those
        # made its benchmark's average prefill 16,522 t/s against a real
        # median near 1,400 (v0.181.211). The duration is kept; the rate is not.
        prefill_tps = None
    elif prefill_tps is not None and unreported_cache_hit(
            db, backend, model, prefill_tps, prefill_tokens or prompt_tokens,
            cached_tokens):
        # the smaller hits the ceiling misses (v0.181.212)
        prefill_tps = None
    decode_ms = round(eval_duration_ns / 1e6, 1) if eval_duration_ns else None
    prefill_ms = round(prompt_eval_duration_ns / 1e6, 1) if prompt_eval_duration_ns else None
    eff_tps = (round(completion_tokens / (wall_ms / 1000), 2)
               if completion_tokens and wall_ms else None)
    cache_hit_pct = _pct(cached_tokens, prompt_tokens)
    spec_accept_pct = (round(100.0 * draft_n_accepted / draft_n, 1) if draft_n else None)
    if run_label is None:
        # the run label names the HARDWARE / config run, so it belongs on local
        # backends only: a Claude or GPT call is not part of that comparison
        try:
            kind = _backend_kind(backend)
        except Exception:                                      # noqa: BLE001
            kind = None
        run_label = "" if kind == "subscription" else get_run_label(db)
    try:
        db.execute(
            "INSERT INTO perf_samples (ts, model, backend, persona, mode, "
            "prompt_tokens, completion_tokens, cached_tokens, draft_n, "
            "draft_n_accepted, decode_tps, prefill_tps, decode_ms, prefill_ms, "
            "ttft_ms, eff_tps, wall_ms, cache_hit_pct, spec_accept_pct, finish_reason, "
            "run_label, timing_src, prefill_tokens, reasoning_tokens, load_ms, "
            "headers_ms, start_ms, tcp_retrans, tcp_rwnd_ms, client_gap_ms, client_tool, "
            "router_ms, arrived_at, sent_at, first_token_at, prev_reply_at, clock_diff_ms, "
            "queue_ms, request_id, client_id, project_id, work_task_id, run_id, role, "
            "cache_write_tokens, conversation, context_tokens, streamed) "
            "VALUES (" + ",".join("?" * 48) + ")",
            (utcnow(), model, backend, persona, mode,
             int(prompt_tokens or 0), int(completion_tokens or 0), int(cached_tokens or 0),
             int(draft_n or 0), int(draft_n_accepted or 0),
             decode_tps, prefill_tps, decode_ms, prefill_ms,
             (round(ttft_ms, 1) if ttft_ms else None), eff_tps,
             (int(wall_ms) if wall_ms else None), cache_hit_pct, spec_accept_pct,
             finish_reason or "", run_label or "",
             timing_source or ("server" if eval_duration_ns else ""),
             (int(prefill_tokens) if prefill_tokens else None),
             (int(reasoning_tokens) if reasoning_tokens else None),
             (round(load_duration_ns / 1e6, 1) if load_duration_ns else None),
             (round(headers_ms, 1) if headers_ms else None),
             (round(start_ms, 1) if start_ms else None),
             (int(tcp_retrans) if tcp_retrans is not None else None),
             (round(tcp_rwnd_ms, 1) if tcp_rwnd_ms is not None else None),
             (round(client_gap_ms, 1) if client_gap_ms is not None else None),
             (client_tool or None),
             (round(router_ms, 1) if router_ms is not None else None),
             arrived_at, sent_at, first_token_at, prev_reply_at,
             (round(clock_diff_ms, 1) if clock_diff_ms is not None else None),
             (round(queue_ms, 1) if queue_ms is not None else None),
             *_correlation(), int(cache_write_tokens or 0) or None, conversation or None,
             int(context_tokens or 0) or None, None if streamed is None else int(bool(streamed))))
    except Exception:
        return
    # Opportunistic prune (≈2% of inserts) — keeps the table bounded without a
    # DELETE on the hot path of every single request.
    if random.random() < 0.02:
        try:
            # datetime(ts) for the same format-mismatch reason as query_history.
            prune(db)
        except Exception:
            pass


# Columns exposed to the dashboard, in a stable order (also the CSV/export order).
SERIES_COLUMNS = ("ts", "model", "backend", "persona", "mode", "run_label",
                  "prompt_tokens", "prefill_tokens", "completion_tokens",
                  "reasoning_tokens", "cached_tokens", "cache_write_tokens",
                  "context_tokens", "streamed",
                  "draft_n", "draft_n_accepted",
                  "decode_tps", "prefill_tps", "decode_ms", "prefill_ms", "ttft_ms",
                  "eff_tps", "wall_ms", "load_ms", "cache_hit_pct", "spec_accept_pct",
                  "finish_reason", "timing_src", "headers_ms", "start_ms",
                  "tcp_retrans", "tcp_rwnd_ms", "client_gap_ms", "client_tool",
                  "router_ms", "queue_ms", "prev_reply_at", "arrived_at", "sent_at",
                  "first_token_at", "clock_diff_ms")


def _filters(hours: Optional[float], model: Optional[str], backend: Optional[str],
             run_label: Optional[str]) -> tuple[str, list]:
    """WHERE clause + params shared by every reader (and clear_samples).

    datetime(ts) on BOTH sides of the window test: samples are stored as ISO8601
    with a 'T' separator (utcnow()), but datetime('now',...) yields a
    space-separated string — a raw `ts >= datetime(...)` string compare is WRONG
    ('T' > ' ', so same-day rows always pass and the window silently widens).
    datetime() normalizes both to the same UTC form so the comparison is real.
    run_label "" is a real value (unlabelled samples); None means "any"."""
    where: list[str] = []
    params: list[Any] = []
    if hours:
        window, args_ = since(hours)
        where.append(window)
        params += args_
    if model:
        where.append("model = ?")
        params.append(model)
    if backend:
        where.append("backend = ?")
        params.append(backend)
    if run_label is not None:
        where.append("COALESCE(run_label,'') = ?")
        params.append(run_label)
    return (" AND ".join(where) or "1=1"), params


def _percentile(vals: list[float], q: float) -> Optional[float]:
    if not vals:
        return None
    vals = sorted(vals)
    idx = min(len(vals) - 1, max(0, int(round(q * (len(vals) - 1)))))
    return round(vals[idx], 1)


# Server wait: time to first token minus the server-measured prompt time —
# how long the backend held the request BEFORE (or around) prompt processing:
# queueing behind another request, host-RAM prompt-cache saves/loads (llama.cpp
# --cache-ram), slot restores, model swaps. Only meaningful with server timings.
_WAIT_SQL = ("CASE WHEN timing_src='server' AND ttft_ms IS NOT NULL AND prefill_ms IS NOT NULL "
             "THEN MAX(0, ttft_ms - prefill_ms) END")

_AVG_KEYS = ("decode_tps", "prefill_tps", "eff_tps", "ttft_ms", "spec_accept_pct",
             "cache_hit_pct", "prompt_tokens", "completion_tokens", "wall_ms",
             "load_ms", "decode_ms", "prefill_ms")

# Speeds a backend MEASURED (timing_src 'server': llama.cpp / Ollama timings)
# versus ones the router derived from a stream's timing ('estimated': Claude,
# GPT) or could not time (''). The estimates are real information but not the
# same quantity, so they are reported apart and never averaged into the headline
# numbers. eff_tps (tokens / wall time) is measured for every backend.
SPEED_KEYS = ("decode_tps", "prefill_tps", "ttft_ms", "decode_ms", "prefill_ms")
_EST_KEYS = ("decode_tps", "prefill_tps", "ttft_ms", "eff_tps")


def _avg_expr(k: str) -> str:
    """AVG of a metric; speed metrics over measured samples only."""
    if k == "prefill_tps":
        # rows recorded before the guard above still hold the impossible rates
        return (f"ROUND(AVG(CASE WHEN timing_src='server' AND {k} <= "
                f"{MAX_PLAUSIBLE_PREFILL_TPS:.0f} THEN {k} END), 2) AS {k}")
    if k in SPEED_KEYS:
        return f"ROUND(AVG(CASE WHEN timing_src='server' THEN {k} END), 2) AS {k}"
    return f"ROUND(AVG({k}), 2) AS {k}"


def query_history(db: Database, hours: float = 72, model: Optional[str] = None,
                  limit: int = 4000, backend: Optional[str] = None,
                  run_label: Optional[str] = None) -> dict:
    """Raw samples within the window (newest first, capped) plus window-wide
    summary averages and a per-model breakdown, for the Performance tab.
    `model`/`backend`/`run_label` narrow the view; None spans everything.

    Summary + breakdown are computed over EVERY sample in the window (SQL
    aggregates), not just the capped series, so headline numbers stay honest on
    a long, busy run."""
    clause, params = _filters(hours, model, backend, run_label)
    cols = ", ".join(SERIES_COLUMNS)
    rows = db.query(
        f"SELECT {cols}, {_WAIT_SQL} AS wait_ms FROM perf_samples WHERE {clause} "
        f"ORDER BY id DESC LIMIT ?", (*params, int(limit)))
    rows.reverse()   # chronological for charting

    est_sql = ", ".join(f"ROUND(AVG({k}), 2) AS {k}" for k in _EST_KEYS)
    avg_sql = ", ".join(_avg_expr(k) for k in _AVG_KEYS) \
        + f", ROUND(AVG({_WAIT_SQL}), 1) AS wait_ms" \
        + f", ROUND(SUM({_WAIT_SQL}) / 1000.0, 1) AS wait_s_total" \
        + ", ROUND(SUM(wall_ms) / 1000.0, 1) AS wall_s_total"
    agg = db.query_one(
        f"SELECT COUNT(*) AS samples, {avg_sql}, "
        f"SUM(CASE WHEN finish_reason='length' THEN 1 ELSE 0 END) AS truncations, "
        f"COALESCE(SUM(completion_tokens),0) AS out_tokens, "
        f"COALESCE(SUM(prompt_tokens),0) AS in_tokens, "
        f"SUM(CASE WHEN timing_src IN ('estimated','burst') THEN 1 ELSE 0 END) AS estimated "
        f"FROM perf_samples WHERE {clause}", tuple(params)) or {}
    summary = {k: agg.get(k) for k in ("samples", *_AVG_KEYS, "truncations",
                                       "out_tokens", "in_tokens", "estimated",
                                       "wait_ms", "wait_s_total", "wall_s_total")}
    tb = db.query(
        f"SELECT CASE WHEN timing_src='server' THEN 'measured' WHEN timing_src IN "
        f"('estimated','burst') THEN 'estimated' ELSE 'unknown' END AS bucket, COUNT(*) AS n, {est_sql} "
        f"FROM perf_samples WHERE {clause} GROUP BY bucket", tuple(params))
    summary["by_timing"] = {r["bucket"]: {k: r[k] for k in ("n", *_EST_KEYS)} for r in tb}
    summary["measured"] = (summary["by_timing"].get("measured") or {}).get("n", 0)
    summary["samples"] = summary.get("samples") or 0
    summary["truncations"] = summary.get("truncations") or 0
    summary["estimated"] = summary.get("estimated") or 0

    # Per model × backend × run label — the "separate by model" and "before vs
    # after the hardware swap" view. Percentiles (median decode, p95 TTFT) are
    # computed from a lean 5-column fetch; averages come straight from SQL.
    groups = db.query(
        f"SELECT model, backend, COALESCE(run_label,'') AS run_label, "
        f"COUNT(*) AS n, {avg_sql}, "
        f"SUM(CASE WHEN finish_reason='length' THEN 1 ELSE 0 END) AS truncations, "
        f"COALESCE(SUM(completion_tokens),0) AS out_tokens, "
        f"MAX(prompt_tokens) AS max_prompt_tokens, "
        f"SUM(CASE WHEN timing_src IN ('estimated','burst') THEN 1 ELSE 0 END) AS estimated, "
        f"MIN(ts) AS first_ts, MAX(ts) AS last_ts "
        f"FROM perf_samples WHERE {clause} "
        f"GROUP BY model, backend, COALESCE(run_label,'') "
        f"ORDER BY model, last_ts DESC", tuple(params))
    pct_rows = db.query(
        f"SELECT model, backend, COALESCE(run_label,'') AS run_label, timing_src, "
        f"decode_tps, ttft_ms, {_WAIT_SQL} AS wait_ms FROM perf_samples WHERE {clause}",
        tuple(params))
    dist: dict = {}
    for r in pct_rows:
        d = dist.setdefault((r["model"], r["backend"], r["run_label"]), ([], [], []))
        if r["timing_src"] != "server":
            continue                     # percentiles of measured speeds only
        if r["decode_tps"] is not None:
            d[0].append(r["decode_tps"])
        if r["ttft_ms"] is not None:
            d[1].append(r["ttft_ms"])
        if r["wait_ms"] is not None:
            d[2].append(r["wait_ms"])
    # The same speeds for the samples that were NOT measured, kept apart.
    est_rows = db.query(
        f"SELECT model, backend, COALESCE(run_label,'') AS run_label, "
        f"CASE WHEN timing_src IN ('estimated','burst') THEN 'estimated' ELSE 'unknown' END AS bucket, "
        f"COUNT(*) AS n, {est_sql} FROM perf_samples WHERE {clause} AND "
        f"COALESCE(timing_src,'') != 'server' "
        f"GROUP BY model, backend, COALESCE(run_label,''), bucket", tuple(params))
    est_by: dict = {}
    for r in est_rows:
        est_by.setdefault((r["model"], r["backend"], r["run_label"]), {})[r["bucket"]] = {
            k: r[k] for k in ("n", *_EST_KEYS)}
    diagnoses: list[dict] = []
    for g in groups:
        e = est_by.get((g["model"], g["backend"], g["run_label"]), {})
        g["estimated_speed"] = e.get("estimated")
        g["unmeasured_speed"] = e.get("unknown")
        g["measured"] = max(0, (g.get("n") or 0) - sum(x["n"] for x in e.values()))
        dec, tt, wt = dist.get((g["model"], g["backend"], g["run_label"]), ([], [], []))
        g["p50_decode_tps"] = _percentile(dec, 0.5)
        g["p95_ttft_ms"] = _percentile(tt, 0.95)
        g["p50_wait_ms"] = _percentile(wt, 0.5)
        d = diagnose_group(g)
        if d:
            diagnoses.append(d)

    # Filter option lists span the window (not the other filters), so picking a
    # model doesn't make the other models vanish from the dropdown.
    wclause, wparams = _filters(hours, None, None, None)
    model_rows = db.query(
        f"SELECT model, COUNT(*) AS n FROM perf_samples WHERE {wclause} "
        f"GROUP BY model ORDER BY n DESC", tuple(wparams))
    backend_rows = db.query(
        f"SELECT backend, COUNT(*) AS n FROM perf_samples WHERE {wclause} "
        f"GROUP BY backend ORDER BY n DESC", tuple(wparams))
    label_rows = db.query(
        f"SELECT COALESCE(run_label,'') AS run_label, COUNT(*) AS n, "
        f"MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM perf_samples "
        f"WHERE {wclause} GROUP BY COALESCE(run_label,'') ORDER BY last_ts DESC",
        tuple(wparams))
    return {"hours": hours, "model": model or "", "backend": backend or "",
            "run_label": run_label, "series": rows,
            "models": [{"model": m["model"], "n": m["n"]} for m in model_rows],
            "backends": [{"backend": b["backend"], "n": b["n"]} for b in backend_rows],
            "run_labels": label_rows,
            "current_run_label": get_run_label(db),
            "by_model": groups,
            "diagnoses": diagnoses,
            "summary": summary}


def diagnose_group(g: dict) -> Optional[dict]:
    """Flag a model whose requests sit idle at the server before prompt
    processing — invisible in decode/prefill tok/s, but often the biggest cost
    (found live: a constant ~53s per Cline turn = 61% of all wall time)."""
    wait, n = g.get("p50_wait_ms"), g.get("n") or 0
    if wait is None or n < 5 or wait < 10000:
        return None
    share = None
    if g.get("wall_s_total"):
        share = round(100.0 * (g.get("wait_s_total") or 0) / g["wall_s_total"])
    return {
        "model": g["model"], "backend": g["backend"], "run_label": g["run_label"],
        "p50_wait_ms": wait, "share_pct": share,
        "message": (
            f"Requests wait a median {wait / 1000:.1f}s at the server before the prompt is "
            f"processed (TTFT minus prefill time)"
            + (f" — {share}% of all wall time" if share is not None else "") + ". "
            "Not prefill and not decode: the backend is doing something else first. "
            "On llama.cpp the usual causes are: the host-RAM prompt cache (--cache-ram) "
            "saving/restoring the slot's KV state over PCIe on every request (try "
            "--cache-ram 0 with a single conversation per slot — the in-GPU slot "
            "cache already gives the cache hits), a busy slot (another client or an "
            "abandoned request on -np 1), or a model swap (llama-swap)."),
    }


def clear_samples(db: Database, model: Optional[str] = None,
                  backend: Optional[str] = None,
                  run_label: Optional[str] = None) -> int:
    """Delete perf samples — everything, or narrowed to a model / backend / run
    label (all given filters must match). Returns the number of rows removed. What the history
    file does not have yet is copied first (v0.181.428), and stays when that does not work."""
    if db.history is not None:
        db.history.catch_up()
    clause, params = _filters(None, model, backend, run_label)
    return db.delete_in_steps("perf_samples", clause, params)


def _correlation() -> tuple:
    """(request_id, client_id, project_id, work_task_id, run_id, role) of the
    request this call belongs to, so a sample joins its request_log row
    (traces, per-client comparisons) and a sprint's scorecard."""
    try:
        from . import client_auth, request_context
        c = client_auth.current()
        return (request_context.request_id() or None, c.get("client_id"),
                c.get("project_id") or None, c.get("work_task_id") or None,
                c.get("run_id") or None, c.get("role") or None)
    except Exception:                                              # noqa: BLE001
        return (None, None, None, None, None, None)
