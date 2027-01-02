"""Usage & cost awareness (design doc §4.7). Two distinct signals, kept
distinct: (1) the Claude Pro/Max usage window via Meridian's quota endpoint,
and (2) dollar cost for metered backends via the registry's cost fields.

The quota client hits GET {meridian}/v1/usage/quota with the same bearer auth
every other Meridian call uses (the original /telemetry default pointed at an
HTML dashboard with no auth — hence a whole night of "telemetry unreachable").
Response shape: {"buckets": [{"type": "five_hour"|"seven_day"|...,
"utilization": <0-1 | 0-100 | null>, "resetsAt": <sec|ms|iso>}]}. Utilization
null means "no signal yet", not an error; resetsAt units are detected by
magnitude because the OAuth and SDK sources disagree.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sys
import time
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from .config import MeridianConfig
from .db import SINCE, Database, utcnow
from .errors import describe_exception

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Claude tier classification (for adaptive conservation)                      #
# --------------------------------------------------------------------------- #

# Conservative context ceiling stamped on subscription (Claude) models at
# discovery, so the context-fit gate and the pre-dispatch size guard have a real
# number to check against — critical because a request that fits a big-context
# local model (ornith/fredrezones up to 262K) may NOT fit Claude. Standard
# Claude models are 200K; a deployment using a 1M-window Sonnet beta can raise
# this per-model via a manual override (which upsert_auto never clobbers).
CLAUDE_DEFAULT_CONTEXT = 200_000


def claude_premium_level(model_id: str) -> int:
    """Claude tier ladder, per the model-choosing guidance and the plan's own
    limit structure: 4 = Fable/Mythos (heaviest; has its OWN weekly bucket,
    ~50% of total plan usage — rarely needed), 3 = Opus (complex debugging/
    architecture), 2 = Sonnet (everyday strong work), 1 = Haiku (fast/cheap),
    0 = not a recognizable Claude tier. Fable is deliberately split from Opus:
    Opus covers most hard coding work without touching Fable's tighter budget."""
    mid = model_id.lower()
    if any(k in mid for k in ("fable", "mythos")):
        return 4
    if "opus" in mid:
        return 3
    if "sonnet" in mid:
        return 2
    if "haiku" in mid:
        return 1
    return 0


# Map the tier ladder to relative_cost_tier (the registry's TIER_RANK scale) so
# subscription models rank by their real cost order instead of a flat "high".
_PREMIUM_LEVEL_COST_TIER = {4: "very_high", 3: "high", 2: "medium", 1: "low"}


def claude_cost_tier(model_id: str) -> str:
    """relative_cost_tier for a Claude/subscription model, from its well-known
    tier ladder: Haiku(low) < Sonnet(medium) < Opus(high) < Fable/Mythos
    (very_high). An unrecognized Claude tier stays 'high' (conservative — don't
    make an unknown model look cheap). Version bumps within a family (Opus
    4.6->4.8) keep the same cost tier; only quality score differs."""
    return _PREMIUM_LEVEL_COST_TIER.get(claude_premium_level(model_id), "high")


# Subscription proxies (CLIProxyAPI) report no context window in /v1/models.
# Conservative defaults so the context guard and escalation gates have a
# number; a persona context_window or manual registry override still wins.
# GPT-5-family via the Codex sign-in accepts ~272k input tokens.
CODEX_DEFAULT_CONTEXT = 272_000
GEMINI_DEFAULT_CONTEXT = 1_048_576


def subscription_cost_tier(model_id: str) -> str:
    """relative_cost_tier for a model behind a subscription proxy: Claude by
    its tier ladder; GPT/Codex and Gemini by size suffix (nano/lite < mini/
    flash < full). Unknown names stay 'high' (don't make them look cheap)."""
    mid = (model_id or "").lower()
    if claude_premium_level(mid):
        return claude_cost_tier(mid)
    if any(k in mid for k in ("nano", "lite")):
        return "low"
    if any(k in mid for k in ("mini", "flash", "spark")):
        return "medium"
    return "high"


def subscription_context(model_id: str) -> int | None:
    """Default context window for a model behind a subscription proxy."""
    mid = (model_id or "").lower()
    if claude_premium_level(mid) or "claude" in mid:
        return CLAUDE_DEFAULT_CONTEXT
    if mid.startswith("gemini"):
        return GEMINI_DEFAULT_CONTEXT
    if "gpt" in mid or "codex" in mid:
        return CODEX_DEFAULT_CONTEXT
    return None


def _is_fable_bucket(bucket_type: str) -> bool:
    t = bucket_type.lower()
    return "fable" in t or "mythos" in t


# Confirmed live: Anthropic returns the SAME "authentication expired" /
# "authentication_error" text for USAGE EXHAUSTION as for real credential
# failure (session independently verified at 100% used while this error
# fired). When Meridian's quota sources are blind (oauth null, sdk
# entryCount 0 — both confirmed non-functional for this profile), a failure
# of this shape on a subscription backend is the only real signal we get.
#
# v0.181.214: ONLY those, and an explicit usage-limit message. "overloaded",
# "429" and "rate_limit" were in this list too, and an overload is a capacity
# blip, not a spent window: on 2026-11-20, 19:02-19:36 UTC, 59 HTTP 503
# `overloaded_error` replies through Meridian (its own "Session bookkeeping is
# unavailable" after a host outage - they never reached Anthropic) each backed
# Claude off for 30 minutes while the quota endpoint showed the weekly window
# 5% used, and the strict routes fell through to a GPT model with no credits
# and then to local. A per-minute rate limit is not a spent window either.
EXHAUSTION_ERROR_MARKERS = ("authentication expired", "authentication_error",
                            "usage limit", "usage_limit", "usage-limit")

# Transient: the call failed and the next may not. These never set the
# 30-minute window backoff; the pool's breaker (v0.181.213) takes a backend
# out for its cooldown after three failed generations in a row, which is the
# short backoff these warrant, and it is reported as failing generations,
# never as an exhausted window.
OVERLOAD_ERROR_MARKERS = ("overloaded", "http 503", "http 529", "status 503",
                          "status 529", "error 529")
RATE_LIMIT_ERROR_MARKERS = ("rate_limit", "rate limit", "429")


def backend_error_text(error_text: str, backend: str = "") -> str:
    """The part of an error that is about `backend`.

    AllBackendsFailed joins every backend's error as "name: detail | name:
    detail", so the whole text can carry another backend's 429 - and reading
    it whole would mark THIS backend's window spent for what CLIProxyAPI said.
    Without a name, or when the name is not in it, the whole text is used."""
    t = error_text or ""
    if not backend or f"{backend}:" not in t:
        return t
    parts = [p.strip() for p in t.split(" | ")]
    mine = [p for p in parts if p.startswith(f"{backend}:") or f" {backend}:" in p]
    return " | ".join(mine) or t


def subscription_error_kind(error_text: str, backend: str = "") -> Optional[str]:
    """"exhausted", "overloaded", "rate_limited" or None.

    Exhaustion is checked first: an explicit usage-limit or the auth-shaped
    text Anthropic sends for a spent window is the one signal worth a long
    backoff, and a 429 that SAYS the usage limit was reached is exhaustion,
    not a rate limit."""
    t = backend_error_text(error_text, backend).lower()
    if any(m in t for m in EXHAUSTION_ERROR_MARKERS):
        return "exhausted"
    if any(m in t for m in OVERLOAD_ERROR_MARKERS):
        return "overloaded"
    if any(m in t for m in RATE_LIMIT_ERROR_MARKERS):
        return "rate_limited"
    return None


def looks_like_window_exhaustion(error_text: str, backend: str = "") -> bool:
    return subscription_error_kind(error_text, backend) == "exhausted"


# --------------------------------------------------------------------------- #
# Quota parsing                                                               #
# --------------------------------------------------------------------------- #

_BUCKET_LABELS = {"five_hour": "5-hour", "session": "5-hour session",
                  "seven_day": "weekly", "weekly": "weekly",
                  "seven_days": "weekly", "daily": "daily"}


def _bucket_label(btype: str) -> str:
    if _is_fable_bucket(btype):
        return "Fable weekly"
    return _BUCKET_LABELS.get(btype, btype)


def _normalize_reset(value: Any) -> Optional[datetime]:
    """resetsAt arrives as epoch seconds, epoch milliseconds, or an ISO
    string depending on the source. Magnitude disambiguates the numerics:
    anything under ~1e10 is seconds (1e10 s ≈ year 2286; ms crossed 1e10 back
    in 1970)."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            try:
                value = float(value)
            except ValueError:
                return None
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts > 1e10:
        ts /= 1000.0
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _normalize_utilization(value: Any) -> Optional[float]:
    """null => no signal yet (NOT an error). Accepts 0-1 fractions or 0-100
    percentages."""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f > 1.0:
        f /= 100.0
    return max(0.0, min(1.0, f))


def parse_quota(data: Any, now: Optional[datetime] = None) -> Optional[list[dict]]:
    """[{type, label, used (0-1 or None), resets_at (iso or None),
    resets_hhmm, rolled_over}] — or None if the payload has no recognizable
    buckets.

    A bucket whose reset time is already in the PAST has rolled over: the
    figure is from the previous window (Meridian reports the last utilization
    it saw, which stays stale until the next Claude call refreshes it). Such a
    bucket reads as a fresh window — used 0 — with rolled_over=True, instead of
    e.g. "weekly 100% used" right after the weekly reset."""
    if not isinstance(data, dict) or not isinstance(data.get("buckets"), list):
        return None
    now = now or datetime.now(timezone.utc)
    out = []
    for b in data["buckets"]:
        if not isinstance(b, dict):
            continue
        btype = str(b.get("type") or "window")
        reset_dt = _normalize_reset(b.get("resetsAt") or b.get("resets_at"))
        used = _normalize_utilization(b.get("utilization"))
        rolled = bool(reset_dt is not None and reset_dt <= now)
        if rolled and used is not None:
            used = 0.0
        out.append({
            "type": btype,
            "label": _bucket_label(btype),
            "fable_scoped": _is_fable_bucket(btype),
            "used": used,
            "resets_at": reset_dt.isoformat() if reset_dt else None,
            # Weekday included: "15:59 UTC" alone can't tell today's reset
            # from next week's.
            "resets_hhmm": reset_dt.strftime("%a %H:%M UTC") if reset_dt else None,
            "source": b.get("source") or "",
            "rolled_over": rolled,
        })
    return out


def oauth_usage_to_quota(data: Any) -> Optional[dict]:
    """Transform Anthropic's real `/api/oauth/usage` response (fetched directly
    via the host companion — this is the Pro-inclusive source Meridian skips for
    non-Max) into the {buckets, sources, extraUsage} shape parse_quota /
    parse_sources / parse_extra_usage already handle, so everything downstream is
    unchanged. `utilization` there is 0-100; parse_quota normalizes it.

    Confirmed live shape: {"five_hour":{"utilization":18.0,"resets_at":...},
    "seven_day":{"utilization":68.0,...}, "extra_usage":{"used_credits":1745.0}}
    (used_credits is in cents — 1745 == $17.45, same unit as extraUsage.usedCredits)."""
    if not isinstance(data, dict):
        return None
    def frac(pct):
        # Anthropic's values are ALWAYS 0-100 here. Convert explicitly: the
        # generic normalizer guesses the scale from the magnitude, so a real
        # "1%" (1.0) would be misread as a 1.0 fraction = 100% — exactly what
        # happened right after a weekly reset.
        try:
            return max(0.0, float(pct)) / 100.0
        except (TypeError, ValueError):
            return None

    buckets: list[dict] = []
    seen: set[str] = set()
    for key in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"):
        b = data.get(key)
        if isinstance(b, dict) and frac(b.get("utilization")) is not None:
            buckets.append({"type": key, "utilization": frac(b.get("utilization")),
                            "resets_at": b.get("resets_at"), "source": "legacy"})
            seen.add(key)
    # The newer `limits` list (what the Claude app's usage page is built from)
    # fills in anything the per-window keys don't carry — model-scoped weekly
    # budgets (e.g. Fable) in particular.
    for lim in data.get("limits") or []:
        if not isinstance(lim, dict) or frac(lim.get("percent")) is None:
            continue
        btype = _limit_bucket_type(lim)
        if not btype or btype in seen:
            continue
        buckets.append({"type": btype, "utilization": frac(lim.get("percent")),
                        "resets_at": lim.get("resets_at"), "source": "limits"})
        seen.add(btype)
    out: dict = {"buckets": buckets, "sources": {"oauth": {"live": True}}}
    extra = data.get("extra_usage")
    if isinstance(extra, dict) and extra.get("used_credits") is not None:
        out["extraUsage"] = {"usedCredits": extra.get("used_credits")}
    return out


def _limit_bucket_type(lim: dict) -> Optional[str]:
    """Map an Anthropic `limits[]` entry onto Foundry's bucket types:
    session -> five_hour, weekly_all -> seven_day, weekly_scoped (a model
    family, e.g. Fable) -> seven_day_<model>. Unknown kinds are skipped."""
    import re
    kind = str(lim.get("kind") or "").lower()
    if kind in ("session", "five_hour", "5h"):
        return "five_hour"
    if kind in ("weekly_all", "weekly", "seven_day"):
        return "seven_day"
    if kind == "weekly_scoped":
        model = ((lim.get("scope") or {}).get("model") or {})
        name = str(model.get("display_name") or model.get("id") or "").strip().lower()
        name = re.sub(r"^claude[\s_-]+", "", name)
        slug = re.sub(r"[^a-z0-9]+", "_", name).strip("_")
        return f"seven_day_{slug}" if slug else None
    return None


def parse_sources(data: Any) -> Optional[bool]:
    """Is Meridian's oauth USAGE source populated? Confirmed live on Meridian
    1.45.0: `sources.oauth` returns null (and `buckets[].utilization` null) while
    `/health.loggedIn` is true and inference works via the sdk source — i.e. this
    is a usage-REPORTING gap, not auth. So a False here means 'can't show the
    Anthropic 5h/weekly window', NOT 'login is broken', and re-auth does not fix
    it (auth validity is read from /health, not from this).

    Returns True (oauth present), False (explicitly null/absent — no usage data),
    or None (payload carries no `sources` at all; older builds — no signal)."""
    if not isinstance(data, dict) or not isinstance(data.get("sources"), dict):
        return None
    return data["sources"].get("oauth") is not None


def parse_extra_usage(data: Any) -> Optional[float]:
    """extraUsage.usedCredits arrives in cents (confirmed live: 4343 ==
    the Claude app's "$43.43 spent"). Returns dollars, or None if absent."""
    extra = data.get("extraUsage") if isinstance(data, dict) else None
    if not isinstance(extra, dict):
        return None
    try:
        return float(extra.get("usedCredits")) / 100.0
    except (TypeError, ValueError):
        return None


def usage_key(mu, conn) -> str:
    """What a connection's readings are kept under: its address, and the profile asked for when there
    are several Claude accounts (v0.181.425)."""
    from .usage_stop import usage_root
    url = conn.get("url") if isinstance(conn, dict) else getattr(conn, "url", "")
    who = _who_asked(mu, conn)
    return usage_root(url) if who is None else f"{usage_root(url)}#{who['profile']}"


def _who_asked(mu, conn) -> Optional[dict]:
    fn = getattr(mu, "who", None)
    return fn(conn) if callable(fn) else None


async def snapshot_of(mu, conn, **kw) -> dict:
    """The usage of the subscription behind this connection (its configuration, or backend_info)."""
    from .usage_stop import usage_root
    get = conn.get if isinstance(conn, dict) else lambda k: getattr(conn, k, None)
    who = _who_asked(mu, conn)
    return await mu.snapshot(usage_root(get("url")), get("api_key"), **kw, **({"who": who} if who else {}))


def note_subscription_failure(usage, binfo: dict, err) -> Optional[str]:
    """Every path a subscription call can fail on, through one classifier.

    Three callers (the brain's dispatch, the persona chat, the passthrough)
    each matched the error text themselves; one function so they cannot drift
    apart, and so each reads only ITS backend's part of a joined failure."""
    if usage is None or not binfo:
        return None
    kind = subscription_error_kind(str(err), str(binfo.get("name") or ""))
    if kind == "exhausted":
        usage.note_observed_exhaustion(usage_key(usage, binfo))
    elif kind in ("overloaded", "rate_limited"):
        usage.note_transient(binfo["url"], kind, str(err))
    return kind


class MeridianUsage:
    """Cached quota snapshots — one slow endpoint must not add latency to
    every escalation decision. The snapshot feeds three consumers: the
    guardrail hard-stop + adaptive tier conservation, the brain's system
    prompt, and the web UI's usage indicator."""

    def __init__(self, cfg: MeridianConfig, client: httpx.AsyncClient, db: Database):
        self.cfg = cfg
        self.client = client
        self.db = db
        self._cache: dict[str, tuple[float, dict]] = {}
        self._observed_exhausted: dict[str, float] = {}  # base_url -> monotonic deadline
        self._oauth_alert: dict[str, str] = {}           # base_url -> iso since
        # Last raw usage payload per backend (shown in the UI for verification)
        self._last_raw: dict[str, dict] = {}
        # A reading a live Claude call has CONTRADICTED: base_url -> signature
        # of the exhausted buckets. While the source keeps serving that exact
        # reading, it's ignored (the window evidently isn't exhausted).
        self._contradicted: dict[str, tuple] = {}
        self._limited_n: dict[str, int] = {}             # base_url -> 429 answers in a row
        self._limited_until: dict[str, tuple] = {}       # base_url -> (deadline, what it said)
        self._read_ts: dict[str, float] = {}             # base_url -> when it last answered
        # v0.181.425: claude_accounts.reading_of, set by the services. With several Claude accounts
        # everything above goes by "<address>#<profile>" instead of the address
        self.who: Any = None
        self._obeys: dict[str, tuple] = {}               # address -> (what was asked, the answer)

    def clear_cache(self, limited: bool = False) -> None:
        """Read again at the next look. `limited` (a person's own ask: "Refresh token" on the
        Meridian panel, or signing in again there) also ends a wait after a 429; the router's
        own refreshes leave that wait alone."""
        self._cache.clear()
        if limited:
            self._limited_until.clear()

    # -- oauth staleness alert (edge-triggered) -------------------------------

    def _note_oauth_state(self, base_url: str, oauth_ok: Optional[bool]) -> None:
        """Track the OAuth *usage* source (`sources.oauth`) flipping to null.
        This is a USAGE-DATA signal, NOT an auth failure — `/health.loggedIn` is
        the auth check now. When it's null Claude still works; we just can't show
        Anthropic's 5h/weekly window (confirmed live on Meridian 1.45.0:
        `sources.oauth` null and `utilization` null while `loggedIn` is true).
        So this is informational, logged once, and NEVER a re-auth prompt —
        re-login does not repopulate it (that was the wrong fix all along)."""
        if oauth_ok is False and base_url not in self._oauth_alert:
            self._oauth_alert[base_url] = utcnow()
            self.db.log_event(
                "info", "usage",
                "Meridian isn't reporting Anthropic usage figures (sources.oauth "
                "is null) — Claude still works; the 5h/weekly window just can't be "
                "shown. This is a Meridian/Anthropic usage-reporting gap, not an "
                "auth or login problem.", base_url)
        elif oauth_ok is True and self._oauth_alert.pop(base_url, None):
            self.db.log_event("info", "usage",
                              "Meridian usage figures available again "
                              "(sources.oauth populated)", base_url)

    # -- observed-exhaustion fallback (quota endpoint blind) -----------------

    def note_observed_exhaustion(self, base_url: str, ttl_seconds: int = 1800) -> None:
        """A live subscription call just failed with the exhaustion-shaped
        error. Treat the window as exhausted for a bounded TTL (or until a
        call succeeds) so the guardrail isn't blind when the quota endpoint
        reports nothing. Trade-off, stated plainly: a REAL credential failure
        matches the same error text — but those calls would fail anyway, so a
        30-minute backoff is the right behavior for both causes; the Events
        log entry is how you tell them apart."""
        self._observed_exhausted[base_url] = time.monotonic() + ttl_seconds
        self.db.log_event(
            "warning", "usage",
            "window exhaustion OBSERVED from a live call failure — quota endpoint "
            "reports no signal; treating window as exhausted (auto-clears on the "
            "next successful Claude call or after the backoff)", base_url)

    def note_transient(self, base_url: str, kind: str, detail: str = "") -> None:
        """A Claude call failed for capacity (overloaded / 503 / 529) or a
        per-minute rate limit (429). Logged as what it is and NOT as window
        exhaustion: nothing here makes the guardrail deny Claude (v0.181.214).
        The short backoff is the pool's breaker - three failed generations in
        a row take the backend out for its cooldown. One event per backend per
        kind every five minutes, so a run of 59 overloads is one line, not 59."""
        if not hasattr(self, "_transient_logged"):
            self._transient_logged: dict = {}
        key = (base_url, kind)
        now = time.monotonic()
        if now - self._transient_logged.get(key, -1e9) < 300:
            return
        self._transient_logged[key] = now
        what = {"overloaded": "overloaded (HTTP 503/529): a transient capacity error",
                "rate_limited": "rate-limited (HTTP 429): a per-minute limit"}.get(kind, kind)
        self.db.log_event(
            "warning", "usage",
            f"Claude {what} - not counted as an exhausted usage window; the call "
            f"fails over and the pool's breaker backs the backend off briefly if "
            f"it keeps failing", f"{base_url}: {(detail or '')[:240]}")

    @staticmethod
    def _exhausted_signature(snap: dict, min_fraction: float) -> tuple:
        return tuple(sorted(
            (b["type"], round(b["used"], 4), b.get("resets_at") or "")
            for b in snap.get("buckets") or []
            if b.get("used") is not None and not b.get("fable_scoped")
            and (1.0 - b["used"]) < min_fraction))

    def last_raw(self, base_url: str) -> Optional[dict]:
        return self._last_raw.get(base_url)

    def note_successful_call(self, base_url: str) -> None:
        # A Claude call just WORKED. If the usage source says the window is
        # exhausted, that reading is wrong (stale / lagging) — stop trusting
        # it until the source reports something different.
        cached = self._cache.get(base_url)
        if cached and cached[1].get("available") is False:
            sig = self._exhausted_signature(cached[1], self.cfg.min_window_fraction)
            if sig and self._contradicted.get(base_url) != sig:
                self._contradicted[base_url] = sig
                self._cache.pop(base_url, None)
                self.db.log_event(
                    "warning", "usage",
                    "usage source says the Claude window is exhausted, but a Claude "
                    "call just succeeded — ignoring that reading until it changes",
                    f"{base_url}: {sig}")
        if self._observed_exhausted.pop(base_url, None) is not None:
            self._cache.pop(base_url, None)
            self.db.log_event("info", "usage",
                              "Claude call succeeded — clearing observed-exhaustion "
                              "backoff", base_url)

    def _apply_observed(self, base_url: str, snap: dict) -> dict:
        deadline = self._observed_exhausted.get(base_url)
        if deadline is None:
            return snap
        if time.monotonic() >= deadline:
            self._observed_exhausted.pop(base_url, None)
            return snap
        if snap.get("worst_used") is not None:
            return snap  # real quota data wins over the inference
        minutes = int((deadline - time.monotonic()) / 60) + 1
        return {**snap, "available": False,
                "note": f"window exhaustion OBSERVED from a live call failure "
                        f"(quota endpoint reports no data); backing off ~{minutes} "
                        f"min or until a Claude call succeeds"}

    # After the usage endpoint answered "too many requests" it is left alone for this long
    # before the next read: 2 minutes, then 5, then 10 (v0.181.389). Before, the next read came
    # 30 seconds later, every time, so a limited endpoint was asked again and again and the last
    # good reading grew too old to use.
    LIMITED_WAITS_S = (120, 300, 600)

    # One reading serves everybody who asks for this long (v0.181.407); one that failed is tried
    # again sooner. `fresh`: whoever needs a newer one.
    READ_KEEP_S = 300
    FAILED_KEEP_S = 30

    async def snapshot(self, base_url: str, api_key: Optional[str] = None,
                       fresh: Optional[float] = None, who: Optional[dict] = None) -> dict:
        root, now = base_url, time.monotonic()
        if who is not None:
            base_url = f"{root}#{who['profile']}"
        held = self._limited_until.get(base_url)
        if held and now < held[0]:
            # still asked to wait: what it said then, whatever dropped the cache meanwhile
            return self._decorate(base_url, held[1])
        cached = self._cache.get(base_url)
        if cached and now - cached[0] < (self.FAILED_KEEP_S if cached[1].get("fetch_error") else
                                         self.READ_KEEP_S if fresh is None else fresh):
            return self._decorate(base_url, cached[1])
        snap = await (self._fetch(base_url, api_key) if who is None else
                      self._fetch(base_url, api_key, root, who))
        if re.search(r"\b429\b", str(snap.get("fetch_error") or "")):
            n = self._limited_n[base_url] = self._limited_n.get(base_url, 0) + 1
            wait = self.LIMITED_WAITS_S[min(n, len(self.LIMITED_WAITS_S)) - 1]
            snap = {**snap, "retry_in_s": wait,
                    "note": f"the usage endpoint asked to wait (HTTP 429); next read in "
                            f"{wait // 60} min"}
            self._limited_until[base_url] = (time.monotonic() + wait, snap)
        else:
            self._limited_n.pop(base_url, None)
            self._limited_until.pop(base_url, None)
        if not snap.get("fetch_error"):
            self._read_ts[base_url] = time.time()
        self._cache[base_url] = (time.monotonic(), snap)
        return self._decorate(base_url, snap)

    def last_read(self, key: str) -> Optional[dict]:
        """The last answer for this address (and profile), whatever its age; nobody is asked."""
        snap = (self._cache.get(key) or (0, None))[1]
        return self._decorate(key, snap) if snap and not snap.get("fetch_error") else None

    def _apply_contradiction(self, base_url: str, snap: dict) -> dict:
        sig = self._contradicted.get(base_url)
        if not sig:
            return snap
        if self._exhausted_signature(snap, self.cfg.min_window_fraction) != sig:
            if snap.get("buckets"):          # a NEW reading: trust it again
                self._contradicted.pop(base_url, None)
            return snap
        bad = {t for t, _u, _r in sig}
        buckets = [{**b, "contradicted": True} if b["type"] in bad else b
                   for b in snap["buckets"]]
        rest = [b["used"] for b in buckets if b.get("used") is not None
                and not b.get("fable_scoped") and not b.get("contradicted")]
        worst = max(rest, default=None)
        return {**snap, "buckets": buckets, "worst_used": worst,
                "available": worst is None or (1.0 - worst) >= self.cfg.min_window_fraction,
                "note": snap["note"] + "; exhausted reading IGNORED — Claude calls are "
                                       "succeeding, so the reported figure is stale"}

    def _decorate(self, base_url: str, snap: dict) -> dict:
        snap = self._apply_contradiction(base_url, snap)
        snap = self._apply_observed(base_url, snap)
        snap = {**snap, "read_ts": self._read_ts.get(base_url)}
        alert_since = self._oauth_alert.get(base_url)
        return {**snap, "oauth_alert_since": alert_since} if alert_since else snap

    async def health(self, base_url: str, api_key: Optional[str] = None) -> dict:
        """Meridian `/health` — the authoritative auth/identity signal
        (loggedIn / email / subscriptionType / mode / version). Separate from the
        quota endpoint on purpose: `/health.loggedIn` stays true even when the
        quota `sources.oauth` usage source is null, so a missing usage figure no
        longer masquerades as 'auth invalid' (the bug behind the whole re-auth
        detour)."""
        url = base_url.rstrip("/") + "/health"
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
            headers["x-api-key"] = api_key
        try:
            r = await self.client.get(url, headers=headers, timeout=10)
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            return {"reachable": False, "error": describe_exception(e)}
        auth = data.get("auth") if isinstance(data.get("auth"), dict) else {}
        return {"reachable": True, "logged_in": bool(auth.get("loggedIn")),
                "email": auth.get("email"),
                "subscription_type": auth.get("subscriptionType"),
                "mode": data.get("mode"), "version": data.get("version"),
                "error": None}

    async def telemetry(self, base_url: str, api_key: Optional[str] = None) -> dict:
        """Meridian `/telemetry/summary` — real token/request stats for traffic
        THROUGH Meridian over its own rolling window. Not Anthropic's quota
        window, but it's live consumption data the null oauth usage source can't
        currently give us — so it backs the usage readout instead."""
        url = base_url.rstrip("/") + "/telemetry/summary"
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
            headers["x-api-key"] = api_key
        try:
            r = await self.client.get(url, headers=headers, timeout=10)
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            return {"reachable": False, "error": describe_exception(e)}
        tu = data.get("tokenUsage") if isinstance(data.get("tokenUsage"), dict) else {}
        return {"reachable": True, "window_ms": data.get("windowMs"),
                "total_requests": data.get("totalRequests"),
                "input_tokens": tu.get("totalInputTokens"),
                "output_tokens": tu.get("totalOutputTokens"),
                "cache_read_tokens": tu.get("totalCacheReadTokens"),
                "cache_creation_tokens": tu.get("totalCacheCreationTokens"),
                "error": None}

    async def auth_health(self, base_url: str, api_key: Optional[str] = None,
                          who: Optional[dict] = None) -> dict:
        """On-demand auth-validity probe. Validity now comes from
        `/health.loggedIn` — NOT from the quota endpoint. A null quota oauth
        usage source is surfaced separately as 'usage figures unavailable', never
        as an auth failure (which is why re-auth never 'fixed' it: auth was fine)."""
        h = await self.health(base_url, api_key)
        if not h.get("reachable"):
            return {"valid": False, "last_checked": utcnow(), "logged_in": None,
                    "error": h.get("error"), "note": "Meridian /health unreachable"}
        self._cache.pop(base_url if who is None else f"{base_url}#{who['profile']}", None)
        snap = await self.snapshot(base_url, api_key, **({"who": who} if who else {}))   # drives the usage note
        return {"valid": bool(h["logged_in"]), "last_checked": utcnow(),
                "logged_in": h["logged_in"], "email": h.get("email"),
                "subscription_type": h.get("subscription_type"),
                "mode": h.get("mode"), "version": h.get("version"),
                "usage_reported": (snap.get("oauth_ok") is True
                                   and snap.get("worst_used") is not None),
                "oauth_ok": snap.get("oauth_ok"),
                "note": snap.get("note", ""), "error": None}

    async def window_available(self, base_url: str,
                               api_key: Optional[str] = None) -> tuple[bool, str]:
        snap = await self.snapshot(base_url, api_key)
        return snap["available"], snap["note"]

    async def _raw_quota(self, base_url: str,
                         api_key: Optional[str],
                         who: Optional[dict] = None) -> tuple[Optional[dict], Optional[str]]:
        """Get a quota-shaped payload. Prefers the REAL Anthropic
        `/api/oauth/usage` via the host companion when `usage_profile` is set —
        that endpoint serves Pro accounts (Meridian's own /v1/usage/quota skips
        non-Max). Falls back to the direct Meridian quota endpoint. Returns
        (data, error)."""
        profile = (self.cfg.usage_profile or "").strip() if who is None else who["profile"]
        if profile and (who is None or who["companion"]):
            from .meridian_auth import AUTH_TOKEN_KEY, AUTH_URL_KEY
            curl = (self.db.kv_get(AUTH_URL_KEY) or "").rstrip("/")
            if curl:
                headers = {}
                tok = self.db.kv_get(AUTH_TOKEN_KEY)
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
                try:
                    r = await self.client.post(curl + "/usage",
                                               json={"profile": profile},
                                               headers=headers, timeout=12)
                    r.raise_for_status()
                    body = r.json()
                except Exception as e:
                    return None, describe_exception(e)
                if body.get("ok") and isinstance(body.get("raw"), dict):
                    q = oauth_usage_to_quota(body["raw"])
                    if q is not None:
                        q["_anthropic_raw"] = body["raw"]   # for the UI's raw view
                        return q, None
                return None, (body.get("error")
                              or f"companion usage HTTP {body.get('status')}")
        # v0.181.360: always a path ("@host/x" here would send the key to another host)
        url = base_url.rstrip("/") + "/" + str(self.cfg.quota_path or "").lstrip("/")
        headers = {}
        if api_key:
            # Same auth every other Meridian call already sends.
            headers["Authorization"] = f"Bearer {api_key}"
            headers["x-api-key"] = api_key
        try:
            r = await self.client.get(url, headers=headers, timeout=10,
                                      **({"params": {"profile": profile}} if who and profile else {}))
            r.raise_for_status()
            return r.json(), None
        except Exception as e:
            return None, describe_exception(e)

    def by_companion(self, who: Optional[dict]) -> bool:
        from .meridian_auth import AUTH_URL_KEY
        return bool(who and who["companion"] and self.db.kv_get(AUTH_URL_KEY))

    async def obeys_profile(self, root: str, api_key: Optional[str], names: list) -> Optional[bool]:
        """Does this Meridian answer for the profile that is asked for? It is asked for one that cannot
        exist: figures in the answer mean that it reads the name past. None = it did not say. Only its
        usage address is asked, no model call is made; again when its version or the names change."""
        h = await self.health(root, api_key)
        asked = (h.get("version"), tuple(sorted(names)))
        kept = self._obeys.get(root)
        if kept and kept[0] == asked and h.get("reachable") and kept[2]:
            return kept[1]
        headers = {"Authorization": f"Bearer {api_key}", "x-api-key": api_key} if api_key else {}
        try:
            r = await self.client.get(root.rstrip("/") + "/" + str(self.cfg.quota_path or "").lstrip("/"),
                                      params={"profile": f"no-such-profile-{secrets.token_hex(4)}"},
                                      headers=headers, timeout=10)
            if r.status_code in (400, 404, 422):
                yes: Optional[bool] = True
            elif r.status_code == 200:
                yes = not any(b.get("used") is not None for b in parse_quota(r.json()) or [])
            else:
                yes = None
            # (an answer without figures may be a passing one: it is asked again with the next readings)
            sure = r.status_code != 200 or yes is False
        except Exception:                                        # noqa: BLE001
            yes = None
        if yes is None:                  # no answer to this: the last one counts while the names are the same
            return kept[1] if kept and kept[0][1] == asked[1] and h.get("version") in (None, kept[0][0]) else None
        if h.get("reachable"):
            self._obeys[root] = (asked, yes, sure)
        return yes

    async def _fetch(self, base_url: str, api_key: Optional[str], root: str = "",
                     who: Optional[dict] = None) -> dict:
        data, fetch_error = await (self._raw_quota(base_url, api_key) if who is None else
                                   self._raw_quota(root, api_key, who))
        if data is not None:
            self._last_raw[base_url] = {
                "at": utcnow(), "data": data,
                "source": ("companion (Anthropic /api/oauth/usage)"
                           if ((self.cfg.usage_profile or "").strip() if who is None else self.by_companion(who)) else
                           f"Meridian {self.cfg.quota_path}")}
        if data is None:
            log.info("Meridian quota unreachable (%s) — assuming window available",
                     fetch_error)
            return {"available": True, "buckets": [], "worst_used": None,
                    "oauth_ok": None, "fetch_error": fetch_error,
                    "note": "quota endpoint unreachable; assuming window available"}

        oauth_ok = parse_sources(data)
        self._note_oauth_state(base_url, oauth_ok)
        credits_used = parse_extra_usage(data)
        buckets = parse_quota(data)
        if buckets is None:
            self.db.log_event("warning", "usage",
                              "quota payload shape not recognized — assuming available",
                              json.dumps(data)[:500])
            return {"available": True, "buckets": [], "worst_used": None,
                    "oauth_ok": oauth_ok, "credits_used_usd": credits_used,
                    "note": "quota shape unrecognized; assuming window available"}

        signaled = [b for b in buckets if b["used"] is not None]
        # Fable-scoped buckets are kept SEPARATE from the general window:
        # an exhausted Fable bucket must only gate Fable-class calls, and
        # conversely Fable's utilization must not throttle Sonnet/Haiku.
        general = [b for b in signaled if not b["fable_scoped"]]
        fable = [b for b in signaled if b["fable_scoped"]]
        worst_used = max((b["used"] for b in general), default=None)
        fable_used = max((b["used"] for b in fable), default=None)
        available = worst_used is None or (1.0 - worst_used) >= self.cfg.min_window_fraction
        if signaled:
            note = "; ".join(
                (f"{b['label']} window reset at {b['resets_hhmm']} (fresh — last "
                 f"report predates the reset)") if b.get("rolled_over") else
                (f"{b['label']} window {b['used']:.0%} used"
                 + (f", resets {b['resets_hhmm']}" if b["resets_hhmm"] else ""))
                for b in signaled)
        else:
            note = "no usage signal yet (fresh window)"
        if oauth_ok is False:
            note += ("; note: Meridian isn't reporting Anthropic usage figures "
                     "(sources.oauth null) — Claude still works, the window just "
                     "can't be shown")
        return {"available": available, "buckets": buckets,
                "worst_used": worst_used, "fable_used": fable_used,
                "oauth_ok": oauth_ok, "credits_used_usd": credits_used,
                "note": note}


# --------------------------------------------------------------------------- #
# Metered cost + per-request logging (unchanged behavior)                     #
# --------------------------------------------------------------------------- #

ANTHROPIC_API_PRICES = {
    # USD per 1M tokens: (input, output, cache read). Anthropic first-party rates
    # (2026-12-26); cache writes are 1.25x input (5-minute TTL) or 2x (1-hour TTL).
    "claude-fable-5-2": (8.0, 40.0, 0.20), "claude-opus-5-6": (4.0, 20.0, 0.20),
    "claude-sonnet-5-6": (2.0, 10.0, 0.10),
    "claude-fable-5-1": (10.0, 50.0, 0.25), "claude-fable-5": (10.0, 50.0, 1.0),
    "claude-opus-5-5": (4.0, 20.0, 0.20), "claude-opus-5": (5.0, 25.0, 0.50),
    "claude-opus-4-8": (5.0, 25.0, 0.50), "claude-opus-4-7": (5.0, 25.0, 0.50),
    "claude-opus-4-6": (5.0, 25.0, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10), "claude-sonnet-5": (2.0, 10.0, 0.20),
    "claude-sonnet-4-6": (3.0, 15.0, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01), "claude-haiku-4-5": (1.0, 5.0, 0.10),
}
# (a prompt above so many tokens, the prices then)
ANTHROPIC_LONG_PRICES = {"claude-haiku-5-5": (100_000, (0.50, 2.50, 0.05))}


UNKNOWN_AS = "claude-opus-5-5"


def _price_name(model: str) -> str:
    """The name in the price table: in full, or with a date behind it. A newer model is not the
    older one whose name its own begins with."""
    return re.sub(r"-(?:20\d{6}|latest)$", "", (model or "").split("@")[0].strip().lower())


def anthropic_price(model: str) -> Optional[tuple]:
    return ANTHROPIC_API_PRICES.get(_price_name(model))


def anthropic_api_cost(model: str, prompt_tokens: int, cached_tokens: int,
                       completion_tokens: int, cache_ttl: str = "1h") -> float:
    """Cost of one call on an "anthropic-api" backend (2026-11-03). prompt_tokens is
    the whole context (fresh + cache read + cache write, _anthropic_usage); with the
    router's automatic caching every uncached prompt token is written to the cache,
    so it is priced at the write rate (a slight over-estimate for the fresh tail).
    A model without a price here counts as Opus 5.5; the page names it (spend_alerts.py)."""
    pin, pout, pread = anthropic_price(model) or ANTHROPIC_API_PRICES[UNKNOWN_AS]
    over, more = ANTHROPIC_LONG_PRICES.get(_price_name(model), (0, ()))
    if over and int(prompt_tokens or 0) > over:
        pin, pout, pread = more
    write = pin * (2.0 if cache_ttl == "1h" else 1.25)
    cached = max(0, min(int(cached_tokens or 0), int(prompt_tokens or 0)))
    fresh = max(0, int(prompt_tokens or 0) - cached)
    return (fresh * write + cached * pread + int(completion_tokens or 0) * pout) / 1e6


def estimate_cost_usd(meta: Optional[dict], prompt_tokens: int,
                      completion_tokens: int, cached_tokens: int = 0,
                      binfo: Optional[dict] = None, model: str = "") -> float:
    """Metered cost from registry fields; 0 for subscription (Meridian) and
    local models, whose cost fields are NULL — subscription consumption is
    tracked in tokens via log_subscription_usage instead. A call served by an
    "anthropic-api" backend (binfo) is priced from Anthropic's own rates with its
    cached tokens: the registry row is per model name and shared with Meridian."""
    if (binfo or {}).get("type") == "anthropic-api":
        from .pool.caching import one_time       # (those are cached for five minutes)
        return anthropic_api_cost(model or (meta or {}).get("model_id") or "", prompt_tokens,
                                  cached_tokens, completion_tokens,
                                  "5m" if one_time() else (binfo or {}).get("cache_ttl") or "1h")
    if not meta:
        return 0.0
    # a price below 0 says "it varies" (OpenRouter's routers): never money back
    cin = max(0.0, meta.get("cost_per_1k_input") or 0.0)
    cout = max(0.0, meta.get("cost_per_1k_output") or 0.0)
    return (prompt_tokens / 1000.0) * cin + (completion_tokens / 1000.0) * cout


def flat_rate(binfo) -> bool:
    """A non-Meridian subscription backend (CLIProxyAPI / ChatGPT Plus): calls cost nothing
    extra, so they must not add to the metered spend that the dollar caps read. (Meridian
    keeps its existing cost accounting.)"""
    b = binfo or {}
    return bool(b.get("subscription")) and b.get("type") != "anthropic-compatible"


def served_info(pool, model: str, backend: str) -> dict:
    """The backend that served this call: the one with that name among those that have the
    model, else the first of them."""
    try:
        for info in pool.backend_infos(model) or []:
            if info.get("name") == backend:
                return info
    except Exception:                                             # noqa: BLE001
        pass                                            # a pool without the list
    return pool.backend_info(model) or {}


def account_call(logger, registry, pool, model: str, backend: str, res,
                 meridian_usage=None, binfo: Optional[dict] = None) -> float:
    """What one finished model call used (v0.181.371), for every place that makes one: its cost
    and tokens on the request's row (the dollar caps add those up), and for a subscription its
    tokens in claude_usage_log (the call budgets count those rows). Returns the cost."""
    info = binfo if binfo is not None else served_info(pool, model, backend)
    pt, ct = res.prompt_tokens or 0, res.completion_tokens or 0
    if info.get("type") == "anthropic-compatible" or info.get("subscription"):
        log_subscription_usage(registry.db, model, backend, pt, ct)
    if info.get("type") == "anthropic-compatible" and meridian_usage is not None:
        meridian_usage.note_successful_call(usage_key(meridian_usage, info))
    cost = 0.0 if flat_rate(info) else estimate_cost_usd(
        registry.get(model), pt, ct, cached_tokens=getattr(res, "cached_tokens", 0) or 0,
        binfo=info, model=model)
    logger.record_model_call(model, backend, pt, ct, cost)
    return cost


# server software that runs models on our own machines: never billed by the token, on any name
_LOCAL_FLAVORS = ("llamacpp", "vllm", "unsloth", "ollama")


def _on_the_lan(url) -> bool:
    """This machine or the local network: an address of ours, or a name without a public domain."""
    from ipaddress import ip_address, ip_network
    from urllib.parse import urlparse
    host = (urlparse(str(url or "")).hostname or "").lower()
    try:
        ip = ip_address(host)
        # 100.64.0.0/10: a Tailscale address (Python does not count it as private)
        return ip.is_private or ip.is_loopback or ip.is_link_local \
            or (ip.version == 4 and ip in ip_network("100.64.0.0/10"))
    except ValueError:
        # a Tailscale name (.ts.net) is reached inside the tailnet only
        return "." not in host or host.endswith((".local", ".lan", ".home", ".internal", ".localhost",
                                                 ".home.arpa", ".ts.net"))


def is_metered_call(backend_info: Optional[dict], meta: Optional[dict]) -> bool:
    """A call that is billed by the token (v0.181.371). A price says so. So does the backend: an
    API-key service whose price for this model is not known, or varies, is not a free local model.
    Never a subscription (its limits are its own)."""
    info = backend_info or {}
    kind = info.get("type")
    if kind == "anthropic-compatible" or info.get("subscription"):
        return False
    if kind == "anthropic-api":
        return True
    cin, cout = ((meta or {}).get(k) for k in ("cost_per_1k_input", "cost_per_1k_output"))
    if (cin or 0) > 0 or (cout or 0) > 0:
        return True
    known = cin is not None and cout is not None and cin >= 0 and cout >= 0
    return (kind == "openai-compatible" and info.get("flavor") not in _LOCAL_FLAVORS
            and not known and not _on_the_lan(info.get("url")))


def account_alone(db, registry, pool, model: str, backend: str, res, what: str) -> float:
    """The same for a call that belongs to no request (a judge, a benchmark, a draft): a metered
    one gets a request_log row of its own, because the dollar caps read that table. Never raises."""
    try:
        logger = _CostOnly()
        cost = account_call(logger, registry, pool, model, backend, res)
        if cost > 0:
            db.execute("INSERT INTO request_log (ts, persona, client_model, mode, summary, models_used, "
                       "tool_calls, steps, est_cost_usd, status, served_model, served_backend, outcome) "
                       "VALUES (?,?,?,?,?,?,'[]',1,?,'ok',?,?,'ok')",
                       (utcnow(), "", model, what, "", json.dumps(logger.models_used),
                        round(cost, 6), model, backend))
        return cost
    except Exception:                                             # noqa: BLE001
        log.exception("could not record the cost of a %s call to %s", what, model)
        return 0.0


class _CostOnly:
    def __init__(self):
        self.models_used: list[dict] = []

    def record_model_call(self, model, backend, pt, ct, cost) -> None:
        self.models_used.append({"model": model, "backend": backend, "prompt_tokens": pt,
                                 "completion_tokens": ct, "est_cost_usd": round(cost, 6)})


_rates_source = lambda: []                                     # noqa: E731


def set_subscription_rates(source) -> None:
    """source() -> the `perf.subscription_rates` rules ({match, model?, usd_per_call})."""
    global _rates_source
    _rates_source = source


_secrets_source = None
_secrets_read: tuple = (0.0, None)                # when, the values
# tool calls whose arguments were left out of tool_call_log since the router started, and why
arguments_left_out: dict = {"n": 0, "why": "", "ts": ""}


def set_known_secrets(source) -> None:
    """source() -> the secrets to take out of the arguments in tool_call_log."""
    global _secrets_source, _secrets_read
    _secrets_source, _secrets_read = source, (0.0, None)


LONG = 20_000              # characters of arguments; more are cleaned by a thread of their own
_writer = None


def _known_now():
    global _secrets_read
    from foundry_training.redact import Known, SecretsUnknown, fresh, newest, rev
    now = time.monotonic()
    ts, known = _secrets_read
    if not ts or not fresh(known, now - ts):
        try:
            known = newest(_secrets_source, known)
        except SecretsUnknown as e:
            known = Known()
            known.missing, known.rev = str(e), rev()
        _secrets_read = (now, known)
    return known


def _left_out(e: Exception) -> str:
    why = f"cleaning failed ({type(e).__name__})"
    arguments_left_out.update(n=arguments_left_out["n"] + 1, why=why, ts=utcnow())
    return why


def _shorter(o, each: int, left: list):
    """The same object with long texts cut, at whole words: no more than `left` characters of text."""
    from foundry_training.redact import cut
    if isinstance(o, str):
        most = max(0, min(each, left[0]))
        left[0] -= min(len(o), most)
        return o if len(o) <= most else cut(o, most).rstrip() + "…"
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if left[0] <= 0:
                out["…"] = f"{len(o) - len(out)} more"
                break
            left[0] -= len(str(k)) + 4
            out[k] = _shorter(v, each, left)
        return out
    if isinstance(o, (list, tuple)):
        out = []
        for v in o:
            if left[0] <= 0:
                out.append("…")
                break
            left[0] -= 2
            out.append(_shorter(v, each, left))
        return out
    return o


def _size(o) -> int:
    """About how many characters of text, without writing them out."""
    if isinstance(o, str):
        return len(o)
    if isinstance(o, dict):
        return sum(len(str(k)) + _size(v) for k, v in o.items())
    return sum(map(_size, o)) if isinstance(o, (list, tuple)) else 8


def _long(arguments, most: int = 0) -> bool:
    try:
        return _size(arguments) > (most or LONG)
    except Exception:                                            # noqa: BLE001
        return True                            # nested too deep: never into the call it belongs to


def _first(arguments, cap: int) -> str:
    """What is written of long arguments at once: cut, and without the known secrets only."""
    from foundry_training.redact import Blank, cut
    try:
        try:
            out = json.dumps(_shorter(arguments, 2 * cap, [4 * cap]), ensure_ascii=False, default=str)
        except RecursionError:
            out = _deep(arguments, 4 * cap)
        out = Blank(_known_now())(out)[0]
        return out if len(out) <= cap else cut(out, cap) + f"…[truncated at {cap} chars]"
    except Exception as e:                                       # noqa: BLE001
        return json.dumps({"left_out": _left_out(e)})


def _deep(o, most: int, red=None) -> str:
    """Arguments nested too deep for json.dumps, written as JSON up to about `most` characters; with
    `red` each value is cleaned by the name it stands under."""
    from foundry_training.redact import cut

    def clean(x, name):
        x = cut(x, most) if isinstance(x, str) else x
        return x if red is None else next(iter(red.obj({name: x})[0].values()), None)
    out, n, todo = [], 0, [("", o)]                # (a name above it, a value), or a text as it is
    while todo and n < most:
        x = todo.pop()
        if isinstance(x, tuple) and isinstance(x[1], (dict, list, tuple)):
            name, v = x
            pairs = v.items() if isinstance(v, dict) else ((None, i) for i in v)
            more = []
            for k, i in pairs:
                more.append((", " if more else "") + ("" if k is None else json.dumps(str(k), ensure_ascii=False) + ": "))
                # what stands under the name of a secret belongs to it, however deep
                more.append((name if k is None or name and clean("aa bb cc", name) != "aa bb cc" else str(k), i))
            x = "{" if isinstance(v, dict) else "["
            todo += ["}" if isinstance(v, dict) else "]", *reversed(more)]
        elif isinstance(x, tuple):
            x = json.dumps(clean(x[1], x[0]), ensure_ascii=False, default=str)
        out.append(x)
        n += len(x)
    return "".join(out)


def _then_cleaned(db, n: int, k: str, args_json: tuple, miss: str) -> None:
    """The cleaned arguments in place of the first ones. The mark goes when every secret was known."""
    try:
        text, missing = args_json
        with db._lock, db._commit():
            db._conn.execute("UPDATE tool_call_log SET arguments=? WHERE id=?", (text, n))
            if not (missing or miss):
                db._conn.execute("DELETE FROM clean_again WHERE tbl='tool_call_log' AND k=?", (k,))
    except Exception:                                            # noqa: BLE001
        log.exception("a tool call's arguments were not cleaned yet: they wait with their mark")


def clean_arguments(arguments, cap: int) -> tuple:
    """(a tool call's arguments as the router's tables keep them: JSON, without secrets, at most `cap`
    characters; why not every secret was known for that, or ""). Only what breaks the cleaning
    itself is left out, counted and named."""
    from foundry_training.redact import Redactor, cut
    known = _known_now()
    try:
        red = Redactor(known, redact_emails=False)
        try:
            less = arguments
            if _long(arguments, 4 * cap):          # a whole file: only what is kept is cleaned
                less = _shorter(arguments, 2 * cap, [4 * cap])
            out = red.obj(json.loads(json.dumps(less, ensure_ascii=False, default=str)))[0]
            out = None if isinstance(out, str) and isinstance(less, (dict, list)) else json.dumps(out, ensure_ascii=False)
        except RecursionError:
            out = None
        if out is None:                            # nested too deep: value by value
            out = red.obj(_deep(arguments, 4 * cap, red))[0]
    except Exception as e:                                       # noqa: BLE001
        return json.dumps({"left_out": _left_out(e)}), ""
    if len(out) > cap:                             # no half of a secret that is not known yet
        out = (cut(out, cap) if known.missing else out[:cap]) + f"…[truncated at {cap} chars]"
    return out, known.missing


def clean_text(text, cap: int) -> tuple:
    """(a text a tool or a model gave, without secrets, at most `cap` characters; why not every secret
    was known for that, or "")."""
    from foundry_training.redact import Redactor, cut
    s, known = str(text or ""), _known_now()
    try:
        s = Redactor(known, redact_emails=False).obj(cut(s, 4 * cap))[0]
    except Exception as e:                                       # noqa: BLE001
        return f"(left out: {_left_out(e)})"[:cap], ""
    return cut(s, cap) if known.missing else s[:cap], known.missing


def mark_if(db, missing: str) -> None:
    """Call it before a row with such a text is written: while a secret is missing, these rows are
    cleaned once more later (clean_again.py)."""
    if missing:
        from .clean_again import mark_from_now
        mark_from_now(db)


def _in_turn(fn) -> None:
    """Runs `fn` on the one thread that writes what takes long to clean."""
    global _writer
    if _writer is None:
        from concurrent.futures import ThreadPoolExecutor
        _writer = ThreadPoolExecutor(1, thread_name_prefix="foundry-tool-log")
    _writer.submit(fn)


def written(timeout: float = 30.0) -> None:
    """Waits until everything handed to that thread is in the table."""
    if _writer is not None:
        _writer.submit(lambda: None).result(timeout)


def subscription_rate_usd(backend: str, model: str = "") -> float:
    """USD per call the operator assigned this subscription backend (first matching
    rule), 0 when none. A plan has no per-call price; this is an allocation of the
    plan's cost (monthly price / calls) used for sprint and per-task cost figures.
    It is NOT added to est_cost_usd, so the metered-dollar caps never see it."""
    import fnmatch
    for rule in _rates_source() or []:
        try:
            if not fnmatch.fnmatchcase((backend or "").lower(), str(rule.get("match") or "*").lower()):
                continue
            if rule.get("model") and not fnmatch.fnmatchcase((model or "").lower(),
                                                              str(rule["model"]).lower()):
                continue
            return max(0.0, float(rule.get("usd_per_call") or 0.0))
        except (TypeError, ValueError, AttributeError):
            continue
    return 0.0


def log_subscription_usage(db: Database, model: str, backend: str,
                           prompt_tokens: int, completion_tokens: int) -> None:
    """Our own historical record of window consumption per Claude tier —
    dollars are the wrong unit for subscription models; tokens against the
    5-hour/weekly window are what actually deplete."""
    try:
        from .request_context import project_owner
        project, owner = project_owner()
        db.execute(
            "INSERT INTO claude_usage_log (ts, model, backend, prompt_tokens, "
            "completion_tokens, project_id, owner) VALUES (?,?,?,?,?,?,?)",
            (utcnow(), model, backend, prompt_tokens, completion_tokens, project, owner))
    except Exception:
        log.exception("failed to write claude_usage_log row")


def observed_subscription_usage(db: Database) -> dict:
    """Observed consumption over the two window shapes, for the UI."""
    def _window(modifier: str) -> dict:
        row = db.query_one(
            "SELECT COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS ptok, "
            "COALESCE(SUM(completion_tokens),0) AS ctok FROM claude_usage_log "
            f"WHERE {SINCE}", (modifier, modifier))
        return {"calls": row["calls"], "prompt_tokens": row["ptok"],
                "completion_tokens": row["ctok"]} if row else {}
    return {"last_5h": _window("-5 hours"), "last_7d": _window("-7 days")}


CLIENT_GONE = "the client went away before the answer ended"


async def logged_stream(logger: "RequestLogger", src):
    """`src`, a request's answer stream, with exactly one row in the Usage Log also when the
    client goes away: `cancelled` (v0.181.372; before, no row or one that said ok)."""
    import contextvars
    ctx = contextvars.copy_context()          # whose request it is: a closed stream may end elsewhere
    try:
        async for chunk in src:
            yield chunk
    except (asyncio.CancelledError, GeneratorExit):
        ctx.copy().run(logger.finish, "cancelled", CLIENT_GONE)
        raise
    finally:
        await src.aclose()                    # what it still runs for this answer ends with it


class RequestLogger:
    """Accumulates one request's routing trail and writes a single
    request_log row at the end (§4.9 item 6)."""

    def __init__(self, db: Database, persona: str, client_model: str,
                 mode: str, user_message: str):
        self.db = db
        self.persona = persona
        self.client_model = client_model
        self.mode = mode
        from .client_auth import private
        self.summary = "" if private() else (user_message or "")[:200]
        self.models_used: list[dict] = []
        self.tool_calls: list[dict] = []
        self.guardrail_events: list[str] = []
        self.steps = 0
        self.est_cost = 0.0
        self._t0 = time.monotonic()
        from . import request_context
        request_context.note_route(persona=persona or None, mode=mode or None)

    @property
    def elapsed_ms(self) -> float:
        """Wall time since the request started — for perf-history rows."""
        return (time.monotonic() - self._t0) * 1000.0

    def record_model_call(self, model: str, backend: str, prompt_tokens: int,
                          completion_tokens: int, est_cost_usd: float) -> None:
        from . import request_context
        request_context.note_route(served_model=model or None, backend=backend or None)
        entry = {
            "model": model, "backend": backend,
            "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
            "est_cost_usd": round(est_cost_usd, 6)}
        if not est_cost_usd:
            sub = subscription_rate_usd(backend, model)
            if sub:
                entry["sub_cost_usd"] = round(sub, 6)     # plan allocation, not metered spend
        self.models_used.append(entry)
        self.est_cost += est_cost_usd

    # Audit caps: a code-execution call captures the full submitted code (the
    # best audit trail in the system); a read-only call's arguments (a search
    # query, a URL) are small and capped tighter to keep rows lean.
    _CODE_ARG_CAP = 20000
    _ARG_CAP = 2000

    def record_tool_call(self, tool: str, server: str, duration_ms: int,
                         ok: bool, error: str = "", caller: str = "brain",
                         arguments: Optional[dict] = None,
                         executes_code: bool = False) -> None:
        """One MCP/tool invocation this request made (visibility spec item 5):
        without this there is no way to see whether a request actually used
        searxng/crawl4ai/etc., how long the call took, or what it died of —
        MCP-server failures were indistinguishable from backend failures.

        Besides the per-request JSON trail, each event also lands in the
        durable tool_call_log table (quality-tracking spec Phase 1) so
        per-caller/per-tool reliability is queryable over time — `caller` is
        'brain' or the worker model that owned the tool loop.

        For a code-execution server (executes_code) the full `arguments` — the
        submitted code — are captured: this tool gets the strongest audit
        trail in the system, per the code-sandbox spec. Secrets in them are
        taken out first (clean_arguments)."""
        miss = ""
        if error:
            error, miss = clean_text(error, 300)     # a tool's error often quotes its input
        self.tool_calls.append({
            "tool": tool, "server": server, "duration_ms": duration_ms,
            "ok": ok, **({"error": error} if error else {}),
            **({"executes_code": True} if executes_code else {})})
        from .request_context import project_owner
        ts, who = utcnow(), project_owner()
        cap = self._CODE_ARG_CAP if executes_code else self._ARG_CAP

        sql = ("INSERT INTO tool_call_log (ts, persona, caller, server, tool, "
               "ok, duration_ms, error, arguments, executed_code, project_id, owner) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")

        def row(args_json):
            return (ts, self.persona, caller, server, tool, int(ok),
                    duration_ms, error or "", args_json, int(executes_code), *who)
        try:
            if arguments is None or not _long(arguments):
                args_json, missing = clean_arguments(arguments, cap) if arguments is not None else (None, "")
                mark_if(self.db, missing or miss)
                self.db.execute(sql, row(args_json))
                return
            # a long one takes a while to clean. It is in the table at once, without the known secrets
            # and with a mark, and is cleaned by a thread of its own: a stop or a crash loses nothing
            from .clean_again import insert_marked
            import copy
            try:
                arguments = copy.deepcopy(arguments)     # the caller may go on with it
            except Exception:                            # noqa: BLE001
                pass
            n, k = insert_marked(self.db, sql, row(_first(arguments, cap)), "tool_call_log")
            _in_turn(lambda: _then_cleaned(self.db, n, k, args_json=clean_arguments(arguments, cap), miss=miss))
        except Exception:
            log.exception("failed to write tool_call_log row")

    def record_guardrail(self, event: str) -> None:
        self.guardrail_events.append(event)

    def finish(self, status: str, error: str = "") -> None:
        from . import request_context
        # One row per request: a late finish (e.g. "cancelled" after the call
        # already recorded its outcome) must not log the request twice.
        if getattr(self, "_finished", False):
            return
        self._finished = True
        if status == "ok" and sys.exc_info()[0] in (asyncio.CancelledError, GeneratorExit):
            # v0.181.372: a stream's `finally` runs when the client goes away, too; its status
            # still says ok then, and a client's timeout was counted as a success
            status, error = "cancelled", error or CLIENT_GONE
        try:
            from . import client_auth
            cl = client_auth.current()
            rid = request_context.request_id() or ""
            route = request_context.route()
            attempts, retries = _attempts(self.db, rid)
            flags = {k: route[k] for k in ("client_tools", "compaction", "tool_calls_out",
                                           "queue_ms")
                     if route.get(k) not in (None, 0, False, [])}
            served = route.get("served_model") or (
                self.models_used[-1].get("model") if self.models_used else None)
            backend = route.get("backend") or (
                self.models_used[-1].get("backend") if self.models_used else None)
            outcome = outcome_of(status, error)
            if error:
                error, missing = clean_text(error, 1000)
                mark_if(self.db, missing)
            self.db.execute(
                """INSERT INTO request_log
                   (ts, persona, client_model, mode, summary, models_used,
                    tool_calls, steps, duration_ms, guardrail_events,
                    est_cost_usd, status, error, request_id,
                    client_id, session_id, task_id, parent_task_id,
                    served_model, served_backend, routing, attempts, retries, outcome, flags,
                    project_id, work_task_id, run_id, role, client_addr, user_agent)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (utcnow(), self.persona, self.client_model, self.mode, self.summary,
                 json.dumps(self.models_used), json.dumps(self.tool_calls),
                 self.steps, int((time.monotonic() - self._t0) * 1000),
                 json.dumps(self.guardrail_events), round(self.est_cost, 6),
                 status, error[:1000], rid,
                 cl.get("client_id"), cl.get("session_id"), cl.get("task_id"),
                 cl.get("parent_task_id"), served, backend, route.get("routing"),
                 attempts, retries, outcome, json.dumps(flags) if flags else None,
                 cl.get("project_id"), cl.get("work_task_id"), cl.get("run_id"), cl.get("role"),
                 cl.get("client_addr") or None, cl.get("user_agent") or None))
        except Exception:
            log.exception("failed to write request_log row")


_TIMEOUT_MARKERS = ("timed out", "timeout", "no output for", "stalled", "readtimeout")
_DENIED_MARKERS = ("budget", "denied", "paused", "refused", "route_unavailable",
                   "strict routing", "usage limit", "model list is fixed")


def outcome_of(status: str, error: str = "") -> str:
    """ok | error | cancelled | timeout | denied (a budget/strict refusal) —
    finer than `status` for dashboards and the client comparison."""
    if status in ("ok", "cancelled"):
        return status
    e = (error or "").lower()
    if any(m in e for m in _TIMEOUT_MARKERS):
        return "timeout"
    if any(m in e for m in _DENIED_MARKERS):
        return "denied"
    return status or "error"


def _attempts(db: Database, request_id: str) -> tuple:
    """(model calls attempted, failed attempts that were followed by another)
    for one request, from the budget ledger. (None, None) = not recorded."""
    if not request_id:
        return None, None
    try:
        rows = db.query("SELECT status FROM usage_events WHERE request_id=? AND status IN "
                        "('reserved','settled','error','released') ORDER BY id", (request_id,))
    except Exception:                                              # noqa: BLE001
        return None, None
    if not rows:
        return None, None
    failed = [i for i, r in enumerate(rows) if r["status"] in ("error", "released")]
    return len(rows), sum(1 for i in failed if i < len(rows) - 1)


def spend_since(db: Database, since_sql_modifier: str) -> float:
    row = db.query_one(
        "SELECT COALESCE(SUM(est_cost_usd),0) AS total FROM request_log "
        f"WHERE {SINCE}", (since_sql_modifier, since_sql_modifier))
    return float(row["total"]) if row else 0.0
