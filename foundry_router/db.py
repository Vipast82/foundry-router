"""SQLite access layer.

One SQLite file on the /data volume holds everything: model registry,
benchmarks, personas, tool overrides, usage log, event log. Plain sqlite3 with
a process-wide lock rather than an async driver — write volume here is tiny
(admin edits, per-request log rows, daily registry refreshes) and one fewer
dependency matches the design doc's §2 minimalism. WAL mode keeps readers from
blocking on writers.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

log = logging.getLogger(__name__)

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


# Starter personas (design doc §4.8 + persona-expansion spec) — a starting
# point, not a fixed list; rows are freely editable/addable via the web UI.
# Seeded with INSERT OR IGNORE so user edits are never clobbered on restart.
STARTER_PERSONAS = [
    {
        "virtual_name": "Foundry-Coding",
        "description": "Coding pipeline: Prepare (cheapest Claude structures the request) -> "
                       "Execute (best measured local coder) -> Check (paid review, one retry).",
        "benchmark_category": "coding",
        "local_bias_strength": "strong",
        "escalation_triggers": json.dumps([]),
        "preferred_mcp_tools": json.dumps([]),
        "guardrail_overrides": json.dumps({"max_paid_calls_per_request": 2}),
        "execution_mode": "pipeline",
    },
    {
        "virtual_name": "Foundry-Chat",
        "description": "General chat (AnythingLLM / Open WebUI default). Cost-aware routing; "
                       "generative-media requests route to media MCP tools when connected.",
        "benchmark_category": "general_chat",
        "local_bias_strength": "cost_aware_default",
        "escalation_triggers": json.dumps([
            "complex multi-step reasoning",
            "long-document analysis beyond local context limits",
        ]),
        "preferred_mcp_tools": json.dumps([]),
        "guardrail_overrides": json.dumps({}),
    },
    {
        "virtual_name": "Foundry-Research",
        "description": "User-facing research: 'go research X and summarize it'. Uses the "
                       "SearXNG/Crawl4AI MCP tools; local-first with outcome-judged escalation.",
        "benchmark_category": "agentic",
        "local_bias_strength": "strong",
        "escalation_triggers": json.dumps([]),
        "preferred_mcp_tools": json.dumps(["searxng", "crawl4ai"]),
        "guardrail_overrides": json.dumps({}),
        "outcome_judge": "local_large",
    },
    {
        "virtual_name": "Foundry-RAG",
        "description": "Retrieval-augmented answering: leans on the connecting workspace's "
                       "own retrieval; local-first with outcome-judged escalation.",
        "benchmark_category": "general_chat",
        "local_bias_strength": "strong",
        "escalation_triggers": json.dumps([]),
        "preferred_mcp_tools": json.dumps([]),
        "guardrail_overrides": json.dumps({}),
        "outcome_judge": "local_large",
    },
    {
        "virtual_name": "Foundry-Vision",
        "description": "Image/document UNDERSTANDING (describe this screenshot, read this "
                       "scan) — distinct from image generation. Candidates filtered to "
                       "vision-tagged models.",
        "benchmark_category": "general_chat",
        "local_bias_strength": "strong",
        "escalation_triggers": json.dumps([]),
        "preferred_mcp_tools": json.dumps([]),
        "guardrail_overrides": json.dumps({}),
        "required_tags": json.dumps(["vision"]),
    },
    {
        "virtual_name": "Foundry-Creative",
        "description": "Open creative writing / roleplay / NSFW front door. Strong local "
                       "bias; PERMISSIVE-tagged local models preferred by default.",
        "benchmark_category": "general_chat",
        "local_bias_strength": "strong",
        "escalation_triggers": json.dumps([]),
        "preferred_mcp_tools": json.dumps([]),
        "guardrail_overrides": json.dumps({"max_paid_calls_per_request": 1}),
        "prefer_permissive": 1,
    },
    {
        "virtual_name": "Foundry-Agent",
        "description": "Full multi-step agentic loop with tool access for genuinely "
                       "multi-part tasks across several tools.",
        "benchmark_category": "agentic",
        "local_bias_strength": "moderate",
        "escalation_triggers": json.dumps(["task requires coordinating several tools"]),
        "preferred_mcp_tools": json.dumps(["searxng", "crawl4ai"]),
        "guardrail_overrides": json.dumps({"max_steps_per_request": 20}),
    },
    # --- Cline (VS Code) plan/act pair -------------------------------------
    # Cline lets you assign a DIFFERENT model to Plan vs Act mode; select one of
    # these per mode. Both carry "claude" in the name so Cline's model-name gate
    # is satisfied. They are THIN ROUTERS (execution_mode=agent, no MCP tools, no
    # pipeline): Cline runs its own agent loop, so Foundry just picks the model
    # and relays — it must not wrap each Cline turn in its own pipeline. Cline's
    # own tools/MCP stay in Cline. See docs/CLINE.md.
    {
        "virtual_name": "claude-cline-plan",
        "description": "Cline PLAN mode — architecture, planning, and reasoning. Routes to "
                       "Claude (Sonnet first, Opus for genuinely hard design). SET model_allowlist "
                       "to your Claude model ids to guarantee Claude; see docs/CLINE.md.",
        "benchmark_category": "coding",
        "local_bias_strength": "prefer_paid",
        "escalation_triggers": json.dumps([
            "genuinely hard architecture or system-level design — prefer the strongest "
            "available model (e.g. Opus) over the cheaper one",
        ]),
        "preferred_mcp_tools": json.dumps([]),
        "guardrail_overrides": json.dumps({}),
        "execution_mode": "direct",
        "pipeline_check_enabled": 0,
        "max_output_tokens": 32768,
    },
    {
        "virtual_name": "claude-cline-act",
        "description": "Cline ACT mode — writing code, edits, file ops, running commands. "
                       "Local-first to save subscription tokens; escalates to Claude for "
                       "debugging (auto-falls back to local as quota runs low). Optionally set "
                       "model_allowlist to pin/limit which models it may use.",
        "benchmark_category": "coding",
        "local_bias_strength": "strong",
        "escalation_triggers": json.dumps([
            "debugging or root-causing a failure the local model cannot resolve",
            "the same file edit / SEARCH-REPLACE diff fails repeatedly",
        ]),
        "preferred_mcp_tools": json.dumps([]),
        "guardrail_overrides": json.dumps({"max_paid_calls_per_request": 2}),
        "execution_mode": "direct",
        "pipeline_check_enabled": 0,
        "max_output_tokens": 32768,
    },
    # --- Fine-tuning data generation ---------------------------------------
    # The endpoint the training-data generator scripts call. Every default is
    # chosen so a generated sample is exactly what the model wrote: `direct`
    # mode (no brain, no semantic cache, no review pass, no 🔎/⚡ markers in
    # content), no injected MCP tools, the generator's own prompt / format /
    # think level always win, and paid models are hard-blocked
    # (max_paid_calls_per_request 0) so a bulk run can't drain a subscription.
    # The remaining columns are filled by _seed_finetune_defaults.
    {
        "virtual_name": "Foundry-FineTune",
        "description": "Endpoint for fine-tuning training-data generators. Verbatim "
                       "local-only passthrough: no brain, cache, review or markers; "
                       "the generator's prompt, response_format and think level win. "
                       "Lock model_allowlist to ONE model per dataset run.",
        "benchmark_category": "coding",
        "local_bias_strength": "strong",
        "escalation_triggers": json.dumps([]),
        "preferred_mcp_tools": json.dumps([]),
        "guardrail_overrides": json.dumps({"max_paid_calls_per_request": 0}),
        "execution_mode": "direct",
        "pipeline_check_enabled": 0,
    },
]

# Defaults for Foundry-FineTune beyond the INSERT's columns (see
# _seed_finetune_defaults). Sampling favours diverse-but-correct samples:
# temperature 0.7 + min_p 0.05 widens phrasing without the incoherent tail a
# high temperature alone lets in; no repeat penalty (it corrupts code). The
# generator can override any of these per request (client options win).
FINETUNE_PERSONA_DEFAULTS = {
    "sampling_options": json.dumps({"temperature": 0.7, "top_p": 0.95, "min_p": 0.05}),
    "reasoning_effort": "medium",      # used only when the generator sends no think level
    "force_reasoning_effort": 0,       # generator's think level wins (traces on or off per dataset)
    "max_output_tokens": 16384,        # long code samples + reasoning without runaway output
    "context_window": 32768,           # generator prompts are short; keeps the KV cache small
    "quiet_narration": 1,              # no Foundry status lines in reasoning traces
    "mcp_tools_in_direct": 0,          # never offer tools the sample didn't ask for
    "escalate_when_local_busy": 0,     # never fall over to a paid model
    "prefer_permissive": 0,            # avoid uncensored builds as data sources
    "prefer_loaded": 0,                # don't switch models mid-run because another is warm
    "review_enabled": 0,
    "expose_tool_trail": 0,
    "client_compat": json.dumps({
        "training-data generators": "POST /v1/chat/completions with stream=false and "
            "read choices[0].message.content. Reasoning arrives separately in "
            "reasoning_content; if you keep traces, drop Foundry's status lines "
            "(lines starting with ⚙️ ⏳ ⚠️ 🔧). Send response_format for JSON samples.",
    }),
}


# The coordinator's canonical normal reviewer (roles.reviewer in the
# AnimalUprising profile; see kilo_roles.py). Inserted whole, once, by
# _seed_kilo_review: the base STARTER_PERSONAS insert can't carry routing,
# pins, limits or capabilities, and filling a half-made row later couldn't
# tell it apart from a persona someone created by hand. No validation result
# is written: creating a persona isn't validating it (Personas -> validate).
KILO_REVIEW_SEED_TAG = "foundry-default:kilo-review@1"
KILO_REVIEW_PERSONA = {
    "virtual_name": "Foundry-Kilo-Review",
    "description": "Normal reviewer for the development coordinator (roles.reviewer) and "
                   "Kilo's review helper: exact-commit review and findings, never edits. "
                   "Strict route: claude-sonnet-5-5, then gpt-6.1-sol; refuses otherwise.",
    "benchmark_category": "coding",
    "local_bias_strength": "prefer_paid",
    "escalation_triggers": json.dumps([]),
    "preferred_mcp_tools": json.dumps([]),
    "guardrail_overrides": json.dumps({}),
    "execution_mode": "direct",
    "pipeline_check_enabled": 0,
    "routing": "strict",
    "backend": None,                                   # automatic: whichever backend serves the pin
    "pinned_models": json.dumps(["claude-sonnet-5-5", "gpt-6.1-sol"]),   # ordered fallback chain
    "model_allowlist": json.dumps(["claude-sonnet-5-5", "gpt-6.1-sol"]),  # nothing else, ever
    "fallback_policy": "refuse",                       # no silent local fallback
    "reasoning_effort": "medium",
    "context_window": 200000,
    "max_output_tokens": 4096,
    "capabilities": json.dumps(["text", "tools"]),    # no image_input until a real image test
    "kind": "chat",
    "client_compat": json.dumps({
        "foundry_coordinator": "Direct exact-commit review: one non-streaming chat completion "
            "with response_format json_schema, x-session-id bound to the task's run. The "
            "coordinator key must list Foundry-Kilo-Review itself; legacy aliases such as "
            "Foundry-Kilo-Sonnet don't authorize it.",
        "Kilo": "review helper agent, model foundry/Foundry-Kilo-Review. Read-only: returns "
            "findings, never edits.",
    }),
    "enabled": 1,
}

# v0.181.382: the model behind the Owner agent in Kilo and OpenCode (owner_door.py,
# docs/OWNER.md). Inserted whole, once, switched off: the owner turns it on when the Owner
# agent is set up. Claude Sonnet, then GPT. Its pinned route is its model list
# (persona_list.py, v0.181.387): when neither can answer, the request fails and says so.
OWNER_SEED_TAG = "foundry-default:owner@1"
OWNER_PERSONA = {
    "virtual_name": "Foundry-Owner",
    "description": "The Owner agent's model (Kilo's chat panel, OpenCode): runs the factory "
                   "through the Owner tools. Claude Sonnet, then GPT (its pinned route is its model list). "
                   "Switched off until the Owner agent is set up.",
    "benchmark_category": "coding",
    "local_bias_strength": "prefer_paid",
    "escalation_triggers": json.dumps([]),
    "preferred_mcp_tools": json.dumps([]),
    "guardrail_overrides": json.dumps({}),
    "execution_mode": "direct",
    "pipeline_check_enabled": 0,
    "routing": None,
    "backend": None,
    "pinned_models": json.dumps(["claude-sonnet-5-5", "gpt-6.1-sol"]),
    "model_allowlist": json.dumps([]),
    "fallback_policy": None,
    "reasoning_effort": "medium",
    "context_window": 200000,
    "max_output_tokens": 16384,
    "capabilities": json.dumps(["text", "tools"]),
    "kind": "chat",
    "client_compat": json.dumps({
        "Kilo": "the Owner agent, model foundry-owner/Foundry-Owner; the client brings the Owner "
            "tools itself (the tool server at /mcp/owner).",
        "OpenCode": "the Owner agent, model foundry-owner/Foundry-Owner.",
    }),
    "enabled": 0,
}

# Turn-assist defaults seeded onto claude-cline-act (see _seed_cline_assist).
CLINE_ACT_ASSIST = {
    # sticky: the persona's own level (constant, cache friendly) until the model is
    # stuck, then "high" (Qwen xhigh) until the user's next message. adaptive
    # flipped the level every few turns and each flip cost a full prompt re-read.
    "think_policy": "sticky",
    "dedupe_reads": True,
    "roblox_cleanup": True,
    "image_keep": 3,
    "prejudge": "observe",
    "supervisor": "observe",
    "auditor": "observe",
    "advisor": False,
    "frontier_models": [],
}

# The v0.98 seed (adaptive thinking). _seed_cline_sticky upgrades a row that
# still holds EXACTLY this — an edited persona is left alone.
_CLINE_ACT_ASSIST_V9 = {
    "think_policy": "adaptive",
    "think_levels": {"routine": "off", "after_edit": "low", "after_failure": "high"},
    "dedupe_reads": True, "roblox_cleanup": True, "image_keep": 3, "prejudge": "observe",
    "supervisor": "observe", "auditor": "observe", "advisor": False, "frontier_models": [],
}

# Baseline client-compatibility notes (quality spec Phase 5) — documentation
# metadata, not behavior. One persona serves multiple clients; these record
# HOW each client experiences it, so nobody forks a persona just to write
# this down. Freely editable per persona in the web UI afterward.
_ANYTHINGLLM_AGENT_NOTE = (
    "no live HTML render (no canvas yet) — rich output shows as code blocks. "
    "Built-in Document Generation (PDF/DOCX/XLSX/PPTX) and Filesystem agent "
    "skills work in @agent mode, but depend on the routed model's tool-calling "
    "reliability (see the Models tab counters). @agent mode also brings its own "
    "web tools, bypassing Foundry's MCP servers (requests log as 'direct').")

STARTER_CLIENT_COMPAT = {
    "Foundry-Chat": {
        "openwebui": "HTML/SVG/JS code blocks render as live Artifacts natively "
                     "— no special prompting needed.",
        "anythingllm": _ANYTHINGLLM_AGENT_NOTE,
        "messaging-bridges": "for Hermes/OpenClaw-style bridges prefer a persona "
                             "with output_style=plain_text — chat platforms "
                             "can't render HTML.",
    },
    "Foundry-Coding": {
        "openwebui": "generated HTML/SVG/JS previews live as Artifacts.",
        "anythingllm": "code shows as standard code blocks; no live preview.",
        "kilo-cline": "agent loops send their own tool definitions — requests "
                      "direct-dispatch to one model per persona policy.",
    },
    "Foundry-Research": {
        "openwebui": "works as a normal chat model; sources cited as links.",
        "anythingllm": _ANYTHINGLLM_AGENT_NOTE,
    },
    "Foundry-RAG": {
        "anythingllm": "designed for workspace RAG: AnythingLLM injects "
                       "retrieved context into the system prompt; Foundry "
                       "relays it to workers.",
        "openwebui": "pairs with Open WebUI's knowledge collections the same way.",
    },
    "Foundry-Vision": {
        "openwebui": "attach images in chat; routed to vision-tagged models.",
        "anythingllm": "image attachments supported in chat mode.",
    },
    "Foundry-Creative": {
        "openwebui": "plain prose output — renders everywhere.",
        "messaging-bridges": "suitable as-is for plain-text bridges; set "
                             "output_style=plain_text to enforce it.",
    },
    "Foundry-Agent": {
        "anythingllm": _ANYTHINGLLM_AGENT_NOTE,
        "messaging-bridges": "for Hermes/OpenClaw bridges set "
                             "output_style=plain_text — tool results and "
                             "answers arrive as clean text.",
    },
}


# "in the last ..." on a text time column, twice the same modifier ("-24 hours"). The first test
# is on the column itself, so its index is used (datetime(ts) alone read the whole table at each
# call); a day of margin covers both ways a time is written ("2026-12-21T..." and
# "2026-12-21 ..."), and the second test is exact (v0.181.372)
SINCE = "(ts >= date('now', ?, '-1 day') AND datetime(ts) >= datetime('now', ?))"


def since(hours: float, col: str = "ts") -> tuple[str, list]:
    """(SINCE on column `col`, its parameters) for the last `hours`."""
    return SINCE.replace("ts ", f"{col} ").replace("(ts)", f"({col})"), [f"-{hours} hours"] * 2


class _Reader:
    """Database.reader(): `query` / `query_one` / `kv_get` read on the read-only
    connection; everything else is the database itself."""

    def __init__(self, db: "Database"):
        self._db = db

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        return self._db.ro_query(sql, params)

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> Optional[dict]:
        rows = self._db.ro_query(sql, params)
        return rows[0] if rows else None

    def kv_get(self, key: str) -> Optional[str]:
        row = self.query_one("SELECT value FROM kv WHERE key=?", (key,))
        return row["value"] if row else None

    def __getattr__(self, name: str):
        return getattr(self._db, name)


SLOW_CALL_SECONDS = 1.0      # a lock hold or wait this long is recorded (Database.slow_calls)
DELETE_STEP = 4000           # most rowids per slice in Database.delete_in_steps
DELETE_FIRST_STEP = 200      # the first slice; doubled while slices take under DELETE_FAST_SECONDS,
DELETE_MIN_STEP = 25         # quartered (down to this) when one takes over DELETE_SLOW_SECONDS
DELETE_FAST_SECONDS = 0.03
DELETE_SLOW_SECONDS = 0.2


class OwnedLock:
    """A lock that raises when the thread that holds it takes it again (v0.181.368). A plain Lock
    waits for itself there, for ever, and everything that uses the database waits behind it; an
    RLock would let a read run inside a half-done write. The error names the nested call."""

    def __init__(self, name: str = "database"):
        self._lock = threading.Lock()
        self._owner: Optional[int] = None
        self._name = name

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        me = threading.get_ident()
        if self._owner == me:
            raise RuntimeError(f"the {self._name} lock is already held by this thread: a "
                               "database call was made inside a transaction")
        got = self._lock.acquire(blocking, timeout)
        if got:
            self._owner = me
        return got

    def release(self) -> None:
        self._owner = None
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()

    def __enter__(self) -> "OwnedLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._lock = OwnedLock()
        # v0.181.125: calls that held this lock, or waited for it, for over a second
        self.slow_calls: deque = deque(maxlen=40)
        self._ro: Optional[sqlite3.Connection] = None
        self._ro_lock = OwnedLock("read-only database")
        self.history = None              # history.py (v0.181.428): the history file, when there is one
        self.delete_limit = None         # ... and what it says may be deleted: delete_in_steps
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # v0.181.282: a new database gives pruned pages back in steps (storage.py); an
        # existing one stays as it is until its one-time full shrink
        self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()
        self._migrate()
        self._fix_negative_costs()
        self._forget_burst_speeds()
        self._seed_personas()

    # -- setup ----------------------------------------------------------------

    def _init_schema(self) -> None:
        schema = SCHEMA_PATH.read_text(encoding="utf-8")
        with self._lock:
            self._conn.executescript(schema)
            self._conn.commit()

    def _fix_negative_costs(self) -> None:
        """Once (v0.181.371): a price of "it varies" was stored as a negative one, and a call to
        such a model took money off the spend that the dollar caps read."""
        if self.kv_get("negative_costs_fixed"):
            return
        self.execute("UPDATE request_log SET est_cost_usd=0 WHERE est_cost_usd<0")
        # (a table older than the prices has none to fix)
        if any(r["name"] == "cost_per_1k_input" for r in self.query("PRAGMA table_info(models)")):
            self.execute("UPDATE models SET cost_per_1k_input=NULL, cost_per_1k_output=NULL, "
                         "relative_cost_tier=NULL WHERE cost_per_1k_input<0 OR cost_per_1k_output<0")
        self.kv_set("negative_costs_fixed", "1")

    def _forget_burst_speeds(self) -> None:
        """Once (v0.181.402): an answer that arrived in one go was taken for a very fast one, and
        a model's average speed held it for good. The averages of models whose speed the router
        works out itself start over; every call that is recorded stays as it is."""
        if self.kv_get("burst_speeds_forgotten"):
            return
        try:
            # (the newest calls only: the table has millions of rows on a busy router)
            self.execute(
                "UPDATE models SET eval_tps_avg=NULL, eval_samples=0, last_eval_tps=NULL, "
                "decode_ms_avg=NULL, last_decode_ms=NULL WHERE id IN (SELECT model FROM "
                "perf_samples WHERE id > (SELECT MAX(id) FROM perf_samples) - 20000 "
                "AND timing_src='estimated')")
        except sqlite3.OperationalError:                          # tried again at the next start
            log.warning("could not start the average speeds over", exc_info=True)
            return
        self.kv_set("burst_speeds_forgotten", "1")

    def _migrate(self) -> None:
        """Additive column migrations. schema.sql's CREATE TABLE IF NOT EXISTS
        covers fresh installs but never alters an existing table, so columns
        added after first deployment are applied here, guarded by PRAGMA
        table_info. Additive-only by design — nothing here drops or rewrites."""
        added = [
            ("models", "tags", "TEXT"),
            ("models", "content_policy", "TEXT"),
            # Backend-declared capabilities (Ollama /api/show): vision/tools/
            # thinking/insert. Auto-probed; advertised to clients on /api/show.
            ("models", "capabilities", "TEXT"),
            # 1 = embedding-only model (no /api/chat): excluded from chat routing
            # candidacy. Set from a name heuristic + Ollama capabilities, and
            # learned from a "does not support chat" dispatch error.
            ("models", "embedding", "INTEGER DEFAULT 0"),
            ("models", "research_status", "TEXT"),
            ("models", "research_note", "TEXT"),
            ("models", "enabled", "INTEGER DEFAULT 1"),
            ("models", "tool_calls_ok", "INTEGER DEFAULT 0"),
            ("models", "tool_calls_failed", "INTEGER DEFAULT 0"),
            ("personas", "pinned_models", "TEXT"),
            ("personas", "execution_mode", "TEXT"),
            ("personas", "pipeline_check_enabled", "INTEGER DEFAULT 1"),
            ("personas", "outcome_judge", "TEXT"),
            ("personas", "required_tags", "TEXT"),
            ("personas", "prefer_permissive", "INTEGER DEFAULT 0"),
            ("personas", "prefer_loaded", "INTEGER DEFAULT 0"),
            ("request_log", "tool_calls", "TEXT"),
            ("request_log", "request_id", "TEXT"),
            ("models", "eval_tps_avg", "REAL"),
            ("models", "eval_samples", "INTEGER DEFAULT 0"),
            ("models", "cold_load_ms_avg", "REAL"),
            ("models", "cold_load_samples", "INTEGER DEFAULT 0"),
            # Prefill (prompt-eval) speed + last-call snapshot — richer perf
            # metrics, populated identically from Ollama ns timings and llama.cpp
            # `timings`. prompt_tps = prefill throughput; last_* is the most
            # recent single call (for a live view), avg is the rolling mean.
            ("models", "prompt_tps_avg", "REAL"),
            ("models", "prompt_samples", "INTEGER DEFAULT 0"),
            # Decode + prefill WALL TIME (ms) alongside the rates — "how fast"
            # (tok/s) and "how long" (ms) shown as separate live columns. decode_ms
            # rides eval_samples, prefill_ms rides prompt_samples (measured together).
            ("models", "decode_ms_avg", "REAL"),
            ("models", "prefill_ms_avg", "REAL"),
            ("models", "last_decode_ms", "REAL"),
            ("models", "last_prefill_ms", "REAL"),
            ("models", "last_eval_tps", "REAL"),
            ("models", "last_prompt_tps", "REAL"),
            ("models", "last_cold_load_ms", "REAL"),
            ("models", "last_prompt_tokens", "INTEGER"),
            ("models", "last_eval_tokens", "INTEGER"),
            ("models", "last_inference_at", "TEXT"),
            # Time-to-first-token (streaming): wall time from request to the
            # first content token — the latency the user feels, dominated by
            # prefill on big contexts. Plus a truncation counter: replies cut off
            # at the max-token cap (finish_reason=length) — the direct cause of a
            # client having to say "continue".
            ("models", "ttft_ms_avg", "REAL"),
            ("models", "ttft_samples", "INTEGER DEFAULT 0"),
            ("models", "last_ttft_ms", "REAL"),
            ("models", "truncations", "INTEGER DEFAULT 0"),
            ("models", "last_finish_reason", "TEXT"),
            # Speculative-decoding acceptance (llama.cpp draft model) + KV
            # prefix-cache reuse. Raw token totals accumulate so the rate is
            # token-weighted; last_* is the most recent single call. All 0/NULL
            # for backends that don't report them (Ollama, plain OpenAI, vLLM).
            ("models", "spec_draft_total", "INTEGER DEFAULT 0"),
            ("models", "spec_accept_total", "INTEGER DEFAULT 0"),
            ("models", "spec_samples", "INTEGER DEFAULT 0"),
            ("models", "last_spec_accept_pct", "REAL"),
            ("models", "cache_hit_total", "INTEGER DEFAULT 0"),
            ("models", "cache_prompt_total", "INTEGER DEFAULT 0"),
            ("models", "cache_samples", "INTEGER DEFAULT 0"),
            ("models", "last_cache_hit_pct", "REAL"),
            # Perf-history extensions: a run label (compare hardware/config
            # changes side by side), where the timing came from (server vs
            # router-estimated), the truly-prefilled token count, hidden reasoning
            # tokens, and cold-load time per call.
            # Automatic price updates for the cost calculator.
            ("service_pricing", "locked", "INTEGER DEFAULT 0"),
            ("service_pricing", "source", "TEXT"),
            ("service_pricing", "source_id", "TEXT"),
            ("service_pricing", "last_checked", "TEXT"),
            # Direct mode (client tools, e.g. Cline/OpenCode): also offer the
            # persona's attached MCP tools, run by Foundry. Only matters when
            # tools are attached; 0 = keep direct mode client-tools-only.
            ("personas", "mcp_tools_in_direct", "INTEGER DEFAULT 1"),
            # v0.142.0: which of those tools still ride along when the client
            # brings its OWN tools. NULL = default (all), "off", "all",
            # "dedupe", or a JSON list of server/tool names (tool_policy).
            # A client key's own setting wins over this one.
            ("personas", "mcp_with_client_tools", "TEXT"),
            # Persona served by an external agent (Hermes) instead of a model.
            ("personas", "agent_backend", "TEXT"),
            # Per-persona output cap (blank = agent_brain.worker_max_tokens).
            ("personas", "max_output_tokens", "INTEGER"),
            ("perf_samples", "run_label", "TEXT"),
            ("perf_samples", "timing_src", "TEXT"),
            ("perf_samples", "prefill_tokens", "INTEGER"),
            ("perf_samples", "reasoning_tokens", "INTEGER"),
            ("perf_samples", "load_ms", "REAL"),
            ("perf_samples", "headers_ms", "REAL"),
            ("perf_samples", "start_ms", "REAL"),
            ("perf_samples", "tcp_retrans", "INTEGER"),
            ("perf_samples", "tcp_rwnd_ms", "REAL"),
            ("perf_samples", "client_gap_ms", "REAL"),
            ("perf_samples", "client_tool", "TEXT"),
            ("perf_samples", "router_ms", "REAL"),
            ("perf_samples", "arrived_at", "TEXT"),
            ("perf_samples", "sent_at", "TEXT"),
            ("perf_samples", "first_token_at", "TEXT"),
            ("perf_samples", "prev_reply_at", "TEXT"),
            ("perf_samples", "clock_diff_ms", "REAL"),
            # v0.181.403: tokens written to the prompt cache, and the conversation (a hash)
            ("perf_samples", "cache_write_tokens", "INTEGER"),
            ("perf_samples", "conversation", "TEXT"),
            # v0.181.406: the size of the conversation where the server counted more than one
            # call as one, and whether the answer came as a stream
            ("perf_samples", "context_tokens", "INTEGER"),
            ("perf_samples", "streamed", "INTEGER"),
            # time the call waited in Foundry for a backend stream / queue
            # slot before it was sent (router time, not server wait)
            ("perf_samples", "queue_ms", "REAL"),
            ("models", "adequacy_ok", "INTEGER DEFAULT 0"),
            ("models", "adequacy_failed", "INTEGER DEFAULT 0"),
            ("models", "calls_ok", "INTEGER DEFAULT 0"),
            ("models", "calls_failed", "INTEGER DEFAULT 0"),
            # v0.181.144: the largest conversation (tokens) the router gives this model in
            # main-model mode, whatever its real window is (NULL / 0 = the window)
            ("models", "route_max_tokens", "INTEGER"),
            ("personas", "selection_weights", "TEXT"),
            ("model_named_benchmarks", "source", "TEXT DEFAULT 'research'"),
            ("personas", "brain_handles_tools", "INTEGER DEFAULT 0"),
            ("personas", "context_window", "INTEGER"),
            # Tiered review pass (quality spec Phase 2): OFF by default;
            # enabling requires an explicit review_model selection. The
            # prefilter is the free brain-based "is review even warranted"
            # screen that runs before the (possibly paid) review model.
            ("personas", "review_enabled", "INTEGER DEFAULT 0"),
            ("personas", "review_model", "TEXT"),
            ("personas", "review_prefilter", "INTEGER DEFAULT 1"),
            # Client-aware output profiles (quality spec Phase 5): NOT a
            # formatter — client_compat is documentation metadata (JSON object
            # client -> note) surfaced in the GUI so it's visible which
            # clients a persona is tuned for, instead of forking a persona
            # per client. output_style is the one behavioral knob:
            # "plain_text" steers workers to markdown/plain output for
            # messaging-bridge clients (Hermes/OpenClaw) that can't render
            # HTML at all.
            ("personas", "client_compat", "TEXT"),
            ("personas", "output_style", "TEXT"),
            # Hard candidate restriction (JSON list of model ids). Empty/NULL =
            # no restriction (brain picks from all). One id locks the persona to
            # it; a few ids limit the brain's choice to that set. A persona with
            # a list never answers from outside it (persona_list.py, v0.181.387).
            ("personas", "model_allowlist", "TEXT"),
            # Per-persona reasoning effort (thinking level). Empty/NULL = fall
            # through to the global agent_brain.reasoning_effort. One of
            # off/low/medium/high/xhigh; gated per model in thinking.py.
            ("personas", "reasoning_effort", "TEXT"),
            # Load-aware escalation: when the chosen LOCAL worker is busy (a call
            # in flight), try a PAID model instead — still gated by the usage/
            # cost guardrail, so it only escalates while quota allows. Direct
            # (Cline / AnythingLLM-agent) dispatch path.
            ("personas", "escalate_when_local_busy", "INTEGER DEFAULT 0"),
            # Surface the tool-call trail (tool -> result excerpt, incl. a job id)
            # in the answer forwarded to the client, so a Foundry-owned tool loop
            # shares what ran and the id survives to the next turn.
            ("personas", "expose_tool_trail", "INTEGER DEFAULT 0"),
            # Per-persona Ollama tuning: sampling_options (JSON obj of options like
            # temperature/top_p — override the global sampling_defaults) and
            # output_format ("json", or a JSON-schema string → Ollama `format` /
            # OpenAI response_format, for structured/reliable output).
            ("personas", "sampling_options", "TEXT"),
            ("personas", "output_format", "TEXT"),
            # When set, this persona's reasoning_effort OVERRIDES a think value the
            # client sent (e.g. Cline's think:false), so thinking is controlled in
            # Foundry rather than by the client. Off = client passthrough wins.
            ("personas", "force_reasoning_effort", "INTEGER DEFAULT 0"),
            # Turn assist (turn_assist.py / frontier_assist.py): JSON object of
            # per-persona settings — think policy, read dedupe, Roblox cleanup,
            # screenshot pruning, pre-judge, supervisor, auditor, advisor.
            # NULL/{} = all off.
            ("personas", "assist", "TEXT"),
            # What a direct persona does when every paid model is denied:
            # NULL/'local' = fall back to a local model (old behaviour);
            # 'refuse' = answer with a clear error instead (Cline PLAN).
            ("personas", "fallback_policy", "TEXT"),
            # 'strict' = fail closed: only the persona's model_allowlist, in
            # pinned order, each budget-checked; no fall-through to the pool,
            # no local degrade, no brain. NULL/'flexible' = previous behaviour.
            ("personas", "routing", "TEXT"),
            # Strict personas: the exact backend (no other backend serving the
            # same model id, e.g. a second Claude account, is ever used).
            ("personas", "backend", "TEXT"),
            # JSON list of required capabilities: text | tools | image_input | image_output.
            ("personas", "capabilities", "TEXT"),
            # 'chat' (default) | 'media' (an image policy used by media.py, never chat).
            ("personas", "kind", "TEXT"),
            # Provenance for profile-managed personas: '<profile>@<version>' and a
            # hash of the values it set (unchanged hash = safe to update).
            ("personas", "profile", "TEXT"),
            ("personas", "profile_hash", "TEXT"),
            # Last validation run (JSON: status, at, checks[]).
            ("personas", "validation", "TEXT"),
            # Who asked (client key name) and the client's own correlation ids
            # (x-foundry-session / -task / -parent-task headers).
            ("request_log", "client_id", "TEXT"),
            ("request_log", "session_id", "TEXT"),
            ("request_log", "task_id", "TEXT"),
            ("request_log", "parent_task_id", "TEXT"),
            # Observability (step 5): what actually served the request, how many
            # model calls it took (attempts), how many of those were failed
            # attempts followed by another (retries), and a finer outcome
            # (ok | error | cancelled | timeout | denied); flags = JSON
            # {client_tools, compaction, tool_calls_out}.
            ("request_log", "served_model", "TEXT"),
            ("request_log", "served_backend", "TEXT"),
            ("request_log", "routing", "TEXT"),
            ("request_log", "attempts", "INTEGER"),
            ("request_log", "retries", "INTEGER"),
            ("request_log", "outcome", "TEXT"),
            ("request_log", "flags", "TEXT"),
            ("perf_samples", "request_id", "TEXT"),
            ("perf_samples", "client_id", "TEXT"),
            # Leave Foundry's own status lines (routing header, notes, heartbeat
            # text) out of the reasoning stream — clean traces for data
            # generation. Keep-alive frames are still sent, just empty.
            ("personas", "quiet_narration", "INTEGER DEFAULT 0"),
            # What the model did right after an intervention (its next reply:
            # text head + tool calls) — the "response" half of a fine-tuning pair.
            ("assist_turns", "prompt_tokens", "INTEGER"),
            ("assist_turns", "cached_tokens", "INTEGER"),
            ("assist_turns", "prefill_ms", "REAL"),
            ("assist_turns", "cache_miss", "INTEGER"),
            ("assist_turns", "cache_cause", "TEXT"),
            ("interventions", "next_action", "TEXT"),
            ("interventions", "next_ts", "TEXT"),
            # Code-sandbox audit trail: the submitted code (call arguments) and
            # a flag marking calls that ran on an executes_code server.
            ("tool_call_log", "arguments", "TEXT"),
            ("tool_call_log", "executed_code", "INTEGER DEFAULT 0"),
            # Work bindings (orchestration.py): the project / coordinator task /
            # run / role of the session that made the call.
            ("usage_events", "project_id", "TEXT"),
            ("usage_events", "work_task_id", "TEXT"),
            ("usage_events", "run_id", "TEXT"),
            ("usage_events", "role", "TEXT"),
            # Helper policy (quota_gate.py): the purpose a coordinator bound a
            # session with, recorded on every ledger row for the audit.
            ("usage_events", "purpose", "TEXT"),
            # 1 = the call ended in a final answer (no tool call to come back
            # from): the session frees its backend stream at once (budget.py).
            ("usage_events", "final", "INTEGER"),
            # v0.181.426 (user_limits.py): a user's call: whose, on which account, the longest
            # answer it may have, what it can cost and what it did
            ("usage_events", "user", "TEXT"),
            ("usage_events", "conn", "TEXT"),
            ("usage_events", "max_out", "INTEGER"),
            ("usage_events", "est_usd", "REAL"),
            ("usage_events", "usd", "REAL"),
            ("work_sessions", "purpose", "TEXT"),
            ("work_sessions", "assignment", "TEXT"),
            ("work_sessions", "worker_client", "TEXT"),
            ("request_log", "project_id", "TEXT"),
            ("request_log", "work_task_id", "TEXT"),
            ("request_log", "run_id", "TEXT"),
            ("request_log", "role", "TEXT"),
            # Sprint scorecard (scorecard.py): speed and tokens per project / task / run / role.
            ("perf_samples", "project_id", "TEXT"),
            ("perf_samples", "work_task_id", "TEXT"),
            ("perf_samples", "run_id", "TEXT"),
            ("perf_samples", "role", "TEXT"),
            # v0.141.0: where the request came from (IP: x-forwarded-for /
            # x-real-ip / socket) and the client's user agent, so an unkeyed
            # caller shows as "untracked · <IP>" instead of one "anonymous"
            ("request_log", "client_addr", "TEXT"),
            ("request_log", "user_agent", "TEXT"),
            # "— via <model> @ <backend>" under answers (also per client key)
            ("personas", "route_footer", "INTEGER DEFAULT 0"),
            # v0.181.109: "finder" = the model gets foundry_find_tools / foundry_call_tool
            # instead of every granted MCP tool (tool_finder.py); NULL / "full" = all of them
            ("personas", "mcp_tool_mode", "TEXT"),
            # v0.181.112: tool rounds per request for this persona (NULL = the global
            # agent_brain.worker_tool_max_steps); also the brain's step limit for it
            ("personas", "max_tool_steps", "INTEGER"),
            # v0.181.117: chat attachments -> media-gen references (NULL = on)
            ("personas", "media_attachments", "INTEGER"),
            # v0.181.118: queue class A-D (NULL = the client's / the default)
            ("personas", "queue_class", "TEXT"),
            # v0.181.118 (lanes.py): use a free local model / lane when the first is busy;
            # keep a conversation on the model that answered its first turn
            ("personas", "divert_when_busy", "INTEGER DEFAULT 0"),
            ("personas", "pin_conversation", "INTEGER DEFAULT 0"),
            # v0.181.143 (helpers.py): models a main-model persona may ask for help
            ("personas", "helpers", "TEXT"),
            # v0.181.164 (code_checks.py): 0 leaves this persona's replies unchecked
            ("personas", "code_checks", "INTEGER DEFAULT 1"),
            ("personas", "recall", "INTEGER DEFAULT 0"),
            ("recall_entries", "gist", "TEXT DEFAULT ''"),
            # v0.181.371: whose work an entry is (recall.py; NULL = not known yet: the next
            # build fills it in) and who a cached answer is for (NULL = served to nobody)
            ("recall_entries", "project", "TEXT"),
            ("recall_entries", "owner", "TEXT"),
            ("semantic_cache", "scope", "TEXT"),
            ("bench_runs", "recall", "INTEGER DEFAULT 0"),
            ("lesson_findings", "gist", "TEXT DEFAULT ''"),
            ("eval_results", "error", "TEXT DEFAULT ''"),
            ("bench_results", "recalled", "TEXT DEFAULT ''"),
            ("bench_runs", "lessons", "INTEGER DEFAULT 0"),
            ("lessons", "scope", "TEXT DEFAULT ''"),
            ("eval_runs", "campaign_id", "INTEGER"),
            ("eval_results", "prompt_tokens", "INTEGER DEFAULT 0"),
            ("eval_results", "completion_tokens", "INTEGER DEFAULT 0"),
            # an answer fingerprint, so asking the same prompt twice can be
            # compared without storing every answer in full
            ("eval_results", "answer_hash", "TEXT DEFAULT ''"),
            ("eval_results", "answer_head", "TEXT DEFAULT ''"),
            # v0.181.205: the answer in full (to evals.keep_answer_chars), so
            # two personas' answers to one prompt can be compared pairwise.
            # answer_head is 200 characters, which would rank openings.
            ("eval_results", "answer_full", "TEXT DEFAULT ''"),
            # v0.181.372: the model that wrote the answer ('' = not known)
            ("eval_results", "served_model", "TEXT DEFAULT ''"),
            ("personas", "lessons", "INTEGER DEFAULT 0"),
            # Media_Gen job tools become check_media_job (media_job_tool.py)
            ("personas", "media_job_tool", "INTEGER DEFAULT 0"),
            # v0.181.206: what an agent task produced, so two runs' answers
            # to one task can be compared. A deliverable has no answer key and
            # is never scored; answer_chars alone cannot be compared.
            ("bench_results", "deliverable", "TEXT DEFAULT ''"),
            # v0.181.208: which profile run this belongs to (NULL = a run of
            # one suite on its own, which is still how most runs are made)
            ("bench_runs", "profile_id", "INTEGER"),
            # v0.181.211: what the model answered and what was wanted, so a
            # failure can be opened and read instead of inferred from a score
            ("bench_results", "answer", "TEXT DEFAULT ''"),
            ("bench_results", "expected", "TEXT DEFAULT ''"),
            # v0.181.211: which version of a suite a run used. A suite rebuilt
            # with harder cases, or a scorer that changed, is a different test,
            # and two runs of it must not be compared as if they were one
            ("bench_runs", "suite_hash", "TEXT DEFAULT ''"),
            # v0.181.222: the run that replaced this one on its profile's card
            # (a suite rerun into the profile, or a profile folded into it);
            # NULL = on the card. Kept, never deleted, so the card can say what
            # it replaced and deleting the profile still takes it along
            ("bench_runs", "replaced_by", "INTEGER"),
            # v0.181.287: the fingerprint of the case a result answered (its
            # content, suite, scorer version, judge), so bringing a card up to
            # date can carry over the cases a rebuild did not change
            ("bench_results", "case_hash", "TEXT DEFAULT ''"),
            # media hand-back: a long-running tool job's text result
            ("media_jobs", "result_text", "TEXT"),
            # v0.181.339 (gap audit item 30): whose project and user a row belongs to, so the
            # users' own views can be read without the admin's rows ("" = the router's own)
            ("event_log", "project_id", "TEXT DEFAULT ''"),
            ("event_log", "owner", "TEXT DEFAULT ''"),
            ("claude_usage_log", "project_id", "TEXT DEFAULT ''"),
            ("claude_usage_log", "owner", "TEXT DEFAULT ''"),
            ("mcp_call_log", "project_id", "TEXT DEFAULT ''"),
            ("mcp_call_log", "owner", "TEXT DEFAULT ''"),
            ("media_jobs", "owner", "TEXT DEFAULT ''"),
            # v0.181.371: which program without a key made the job (request_context.job_caller)
            ("media_jobs", "caller", "TEXT DEFAULT ''"),
            # v0.181.371: the code-execution audit too, for the admin's owner filter
            ("tool_call_log", "project_id", "TEXT DEFAULT ''"),
            # no default: a row from before this column has no known owner (owners.row_sql)
            ("tool_call_log", "owner", "TEXT"),
        ]
        with self._lock:
            for table, column, ddl in added:
                cols = {r["name"] for r in
                        self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if column not in cols:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                    log.info("migrated: %s.%s added", table, column)
            # request_id joins (training quality, scorecard) and per-sprint lookups
            for name, table, cols in (
                    ("idx_request_log_rid", "request_log", "request_id"),
                    ("idx_perf_samples_rid", "perf_samples", "request_id"),
                    ("idx_usage_events_rid", "usage_events", "request_id"),
                    # Ledger.sessions(): the calls on one backend in the last minutes
                    ("idx_usage_events_live", "usage_events",
                     "backend, COALESCE(settled_ts, ts)"),
                    ("idx_usage_events_user", "usage_events", "user, conn, ts"),
                    ("idx_request_log_task", "request_log", "project_id, work_task_id"),
                    ("idx_perf_samples_task", "perf_samples", "project_id, work_task_id")):
                self._conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table}({cols})")
            self._conn.commit()

    def _seed_personas(self) -> None:
        now = utcnow()
        # v0.181.140: a starter the operator retired or deleted is not seeded again
        # (persona_setup.py keeps the names in the kv entry personas.retired)
        try:
            row = self._conn.execute("SELECT value FROM kv WHERE key='personas.retired'").fetchone()
            skip = {str(k).lower() for k in (json.loads(row[0]) if row and row[0] else {})}
        except Exception:                                         # noqa: BLE001
            skip = set()
        with self._lock:
            for p in STARTER_PERSONAS:
                if p["virtual_name"].lower() in skip:
                    continue
                self._conn.execute(
                    """INSERT OR IGNORE INTO personas
                       (virtual_name, description, benchmark_category,
                        local_bias_strength, escalation_triggers,
                        preferred_mcp_tools, guardrail_overrides,
                        execution_mode, pipeline_check_enabled, outcome_judge,
                        required_tags, prefer_permissive, enabled,
                        created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)""",
                    (p["virtual_name"], p["description"], p["benchmark_category"],
                     p["local_bias_strength"], p["escalation_triggers"],
                     p["preferred_mcp_tools"], p["guardrail_overrides"],
                     p.get("execution_mode"), p.get("pipeline_check_enabled", 1),
                     p.get("outcome_judge"), p.get("required_tags"),
                     p.get("prefer_permissive", 0), now, now),
                )
            self._conn.commit()
        self._seed_upgrades()
        self._seed_client_compat()
        self._seed_cline_direct()
        self._seed_cline_max_output()
        # The effort seeds used to run only from inside _seed_cline_direct,
        # after ITS flag check — installs that already had the v4 flag never
        # got v5/v6. Each seed checks its own flag, so calling it here is safe.
        self._seed_cline_effort()
        self._seed_finetune_defaults()
        self._seed_cline_assist()
        self._seed_cline_sticky()
        self._seed_kilo_review()
        self._seed_owner()

    def _seed_owner(self) -> None:
        """v12 (v0.181.382): add the Foundry-Owner persona, complete and switched off, once.
        INSERT OR IGNORE: a persona of that name that exists is left exactly as it is. Runs
        once, so one the operator later deletes is not made again."""
        if self.kv_get("persona_seed_v12_owner"):
            return
        now = utcnow()
        row = dict(OWNER_PERSONA, profile=OWNER_SEED_TAG, created_at=now, updated_at=now)
        cols = list(row)
        with self._lock:
            cur = self._conn.execute(
                f"INSERT OR IGNORE INTO personas ({','.join(cols)}) "
                f"VALUES ({','.join('?' * len(cols))})", [row[c] for c in cols])
            added = cur.rowcount == 1
            self._conn.commit()
        self.kv_set("persona_seed_v12_owner", now)
        self.log_event("info", "main",
                       "persona seed v12: " + ("added Foundry-Owner, switched off (claude-sonnet-5-5, "
                                               "then gpt-6.1-sol)"
                                               if added else "Foundry-Owner already exists; "
                                               "left unchanged"))

    def _seed_kilo_review(self) -> None:
        """v11: add the canonical Foundry-Kilo-Review persona, complete, once.
        INSERT OR IGNORE: an existing persona of that name (edited, disabled,
        other pins or backend) is left exactly as it is, and nothing else is
        renamed, deleted or re-authorized. Runs once, so a persona the operator
        later deletes isn't re-created."""
        if self.kv_get("persona_seed_v11_kilo_review"):
            return
        now = utcnow()
        row = dict(KILO_REVIEW_PERSONA, profile=KILO_REVIEW_SEED_TAG, created_at=now,
                   updated_at=now)
        cols = list(row)
        with self._lock:
            cur = self._conn.execute(
                f"INSERT OR IGNORE INTO personas ({','.join(cols)}) "
                f"VALUES ({','.join('?' * len(cols))})", [row[c] for c in cols])
            added = cur.rowcount == 1
            self._conn.commit()
        self.kv_set("persona_seed_v11_kilo_review", now)
        self.log_event("info", "main",
                       "persona seed v11: " + ("added Foundry-Kilo-Review (strict: claude-sonnet-5-5 "
                                               "then gpt-6.1-sol, refuse; not validated yet)"
                                               if added else "Foundry-Kilo-Review already exists; "
                                               "left unchanged"))

    def _seed_cline_assist(self) -> None:
        """Turn assist for the Cline pair (v9), once, only where unset:
        ACT gets the free rule-based features — adaptive thinking (on llama.cpp
        Qwen the levels are effectively on/off, so routine turns run with
        thinking off), read dedupe, Roblox cleanup, 3 screenshots kept — and
        the supervisor, pre-judge and auditor in OBSERVE mode (logged, nothing
        changed, no paid calls). PLAN refuses instead of silently running on a
        local model when every Claude pin is denied."""
        if self.kv_get("persona_seed_v9_cline_assist"):
            return
        now = utcnow()
        self.execute(
            "UPDATE personas SET assist=?, updated_at=? WHERE virtual_name='claude-cline-act' "
            "AND (assist IS NULL OR assist='' OR assist='{}')",
            (json.dumps(CLINE_ACT_ASSIST), now))
        self.execute(
            "UPDATE personas SET fallback_policy='refuse', updated_at=? "
            "WHERE virtual_name='claude-cline-plan' "
            "AND (fallback_policy IS NULL OR fallback_policy='')", (now,))
        self.kv_set("persona_seed_v9_cline_assist", now)
        self.log_event("info", "main", "persona seed v9 applied (Cline ACT turn assist in "
                                       "observe mode, PLAN fallback_policy=refuse)")

    def _seed_cline_sticky(self) -> None:
        """v10: Act's untouched v0.98 assist seed switches adaptive -> sticky
        thinking (adaptive changed the level every few turns; each change forced
        a full re-read of the context). Runs once, only on an exact match."""
        if self.kv_get("persona_seed_v10_cline_sticky"):
            return
        row = self.query_one("SELECT assist FROM personas WHERE virtual_name='claude-cline-act'")
        try:
            cur = json.loads((row or {}).get("assist") or "null")
        except (TypeError, ValueError):
            cur = None
        if cur == _CLINE_ACT_ASSIST_V9:
            self.execute("UPDATE personas SET assist=?, updated_at=? "
                         "WHERE virtual_name='claude-cline-act'",
                         (json.dumps(CLINE_ACT_ASSIST), utcnow()))
            self.log_event("info", "main", "persona seed v10 applied (Act: sticky thinking)")
        self.kv_set("persona_seed_v10_cline_sticky", utcnow())

    def _seed_finetune_defaults(self) -> None:
        """Fill Foundry-FineTune's remaining defaults once (v8), only while the
        row is untouched since its seed INSERT (created_at == updated_at) — a
        same-named persona the operator made or edited keeps their values.
        Integer columns carry schema defaults (mcp_tools_in_direct=1), so
        "still empty" can't be the test. Runs on its own (not chained)."""
        if self.kv_get("persona_seed_v8_finetune"):
            return
        now = utcnow()
        cols = ", ".join(f"{c}=?" for c in FINETUNE_PERSONA_DEFAULTS)
        self.execute(
            f"UPDATE personas SET {cols}, updated_at=? "
            "WHERE virtual_name='Foundry-FineTune' AND created_at=updated_at",
            (*FINETUNE_PERSONA_DEFAULTS.values(), now))
        self.kv_set("persona_seed_v8_finetune", now)
        self.log_event("info", "main", "persona seed v8 applied (Foundry-FineTune defaults)")

    def _seed_upgrades(self) -> None:
        """One-time data upgrades for EXISTING deployments (INSERT OR IGNORE
        can't change rows that already exist). kv-flagged so it never re-runs
        and never fights later manual edits. New installs get the same values
        straight from STARTER_PERSONAS."""
        if self.kv_get("persona_seed_v2"):
            return
        now = utcnow()
        # Persona-expansion spec §3: RAG/Research go strong + outcome-judged
        # escalation instead of static trigger phrases; §1: Foundry-Coding
        # becomes the Prepare->Execute->Check pipeline.
        self.execute(
            "UPDATE personas SET local_bias_strength='strong', "
            "outcome_judge='local_large', escalation_triggers='[]', updated_at=? "
            "WHERE virtual_name IN ('Foundry-RAG', 'Foundry-Research')", (now,))
        self.execute(
            "UPDATE personas SET execution_mode='pipeline', updated_at=? "
            "WHERE virtual_name='Foundry-Coding'", (now,))
        self.kv_set("persona_seed_v2", utcnow())
        self.log_event("info", "main",
                       "persona seed v2 applied (pipeline mode, outcome-judged escalation)")

    def _seed_client_compat(self) -> None:
        """Baseline client-compat notes (Phase 5), once, and only into rows
        that don't already carry notes — the field is the operator's to edit."""
        if self.kv_get("persona_seed_v3_compat"):
            return
        now = utcnow()
        for name, compat in STARTER_CLIENT_COMPAT.items():
            self.execute(
                "UPDATE personas SET client_compat=?, updated_at=? "
                "WHERE virtual_name=? AND (client_compat IS NULL OR client_compat='')",
                (json.dumps(compat), now, name))
        self.kv_set("persona_seed_v3_compat", now)
        self.log_event("info", "main",
                       "persona seed v3 applied (baseline client-compat notes)")

    def _seed_cline_direct(self) -> None:
        """Cline personas must run in `direct` (thin-proxy) mode — the earlier
        seed shipped them as `agent`, whose brain loop leaks internal ask_<model>
        delegation calls into Cline (which it can't parse). One-time flip of rows
        STILL at 'agent' (a manual choice is preserved)."""
        if self.kv_get("persona_seed_v4_cline_direct"):
            return
        self.execute(
            "UPDATE personas SET execution_mode='direct', updated_at=? "
            "WHERE virtual_name IN ('claude-cline-plan', 'claude-cline-act') "
            "AND (execution_mode='agent' OR execution_mode IS NULL OR execution_mode='')",
            (utcnow(),))
        self.kv_set("persona_seed_v4_cline_direct", utcnow())
        self._seed_cline_effort()

    def _seed_cline_max_output(self) -> None:
        """Cline personas get a 32768-token output cap (v7): reasoning plus a
        large file edit overflowed 8192, cutting the tool call short ('output
        token limit reached before a tool call'). Only rows with no value set;
        runs on its own (not chained behind older seeds)."""
        if self.kv_get("persona_seed_v7_cline_max_output"):
            return
        self.execute(
            "UPDATE personas SET max_output_tokens=32768, updated_at=? "
            "WHERE virtual_name IN ('claude-cline-plan', 'claude-cline-act') "
            "AND (max_output_tokens IS NULL OR max_output_tokens=0)", (utcnow(),))
        self.kv_set("persona_seed_v7_cline_max_output", utcnow())

    def _seed_cline_effort(self) -> None:
        """Default reasoning effort for the Cline pair (thinking-level spec):
        PLAN gets deep Claude thinking ('high'), ACT stays light on its local
        coder ('low'). One-time, and only where the operator hasn't already set
        a value — the field is theirs to tune in the UI afterward."""
        if self.kv_get("persona_seed_v5_cline_effort"):
            return
        now = utcnow()
        for name, effort in (("claude-cline-plan", "high"), ("claude-cline-act", "low")):
            self.execute(
                "UPDATE personas SET reasoning_effort=?, updated_at=? "
                "WHERE virtual_name=? AND (reasoning_effort IS NULL OR reasoning_effort='')",
                (effort, now, name))
        self.kv_set("persona_seed_v5_cline_effort", now)
        self._seed_cline_effort_v2()

    def _seed_cline_effort_v2(self) -> None:
        """Speed/quality upgrade for the Cline pair (v6):
          PLAN keeps deep thinking but now FORCES it, so a client-sent think:false
          can't silently disable the planner's reasoning (you route PLAN to Claude
          precisely FOR that reasoning).
          ACT switches to thinking OFF and forces it — a local coder writing
          SEARCH/REPLACE edits doesn't need a reasoning trace, and on a 27B that
          trace is the bulk of the latency. OFF is dramatically faster, and the
          persona still escalates to Claude for genuine debugging.
        Only rows STILL at the prior auto-seed (plan='high', act='low') with force
        untouched are upgraded — any manual choice is preserved."""
        if self.kv_get("persona_seed_v6_cline_effort_force"):
            return
        now = utcnow()
        self.execute(
            "UPDATE personas SET reasoning_effort='high', force_reasoning_effort=1, "
            "updated_at=? WHERE virtual_name='claude-cline-plan' "
            "AND reasoning_effort='high' "
            "AND (force_reasoning_effort IS NULL OR force_reasoning_effort=0)", (now,))
        self.execute(
            "UPDATE personas SET reasoning_effort='off', force_reasoning_effort=1, "
            "updated_at=? WHERE virtual_name='claude-cline-act' "
            "AND reasoning_effort='low' "
            "AND (force_reasoning_effort IS NULL OR force_reasoning_effort=0)", (now,))
        self.kv_set("persona_seed_v6_cline_effort_force", now)
        self.log_event("info", "main",
                       "persona seed v6 applied (PLAN high+force, ACT off+force)")

    # -- generic helpers --------------------------------------------------------

    # Everything in the router shares ONE connection behind ONE lock, and most callers
    # are on the event loop. A statement that holds the lock for seconds (from any
    # thread) therefore freezes every stream at the loop's next database call. Three
    # tools keep holds short: `note_slow` records the ones that were not, `ro_query`
    # reads on a second connection, `delete_in_steps` deletes a slice at a time.

    def note_slow(self, what: str, t0: float, t1: float) -> None:
        """Called after the lock is released: t0 = asked for it, t1 = got it."""
        now = time.monotonic()
        waited, held = t1 - t0, now - t1
        if held < SLOW_CALL_SECONDS and waited < SLOW_CALL_SECONDS:
            return
        row = {"at": time.time() - held, "held": round(held, 1), "waited": round(waited, 1),
               "what": " ".join(str(what).split())[:200],
               "thread": threading.current_thread().name}
        self.slow_calls.append(row)
        log.warning("database lock: held %.1f s, waited %.1f s (%s): %s",
                    held, waited, row["thread"], row["what"])

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        t0 = time.monotonic()
        with self._lock:
            t1 = time.monotonic()
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        self.note_slow(sql, t0, t1)
        return [dict(r) for r in rows]

    def ro_query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        """A read on a second, read-only connection, for slow reads made off the event
        loop (table sizes, exports): it does not hold the lock the request path uses,
        and WAL lets it read while the main connection writes. It sees committed data.
        An in-memory database has only the one connection. The rows come in slices: fewer
        objects in memory, so a garbage collection stops every thread for a shorter time. A caller
        that needs each row once takes `ro_iter`."""
        if self.path == ":memory:" or self.path.startswith("file:"):
            return self.query(sql, params)
        out: list[dict] = []
        with self._ro_lock:
            if self._ro is None:
                self._ro = sqlite3.connect(Path(self.path).resolve().as_uri() + "?mode=ro",
                                           uri=True, check_same_thread=False, timeout=30)
                self._ro.row_factory = sqlite3.Row
            # closed also when a row cannot be read: an open one would keep an old view of the data
            with contextlib.closing(self._ro.execute(sql, tuple(params))) as cur:
                while rows := cur.fetchmany(500):
                    out.extend([dict(r) for r in rows])
        return out

    def ro_iter(self, sql: str, params: Iterable[Any] = (), size: int = 500):
        """The rows of a long read, `size` at a time, on a connection of its own (exports): it
        holds no lock, and all of them are never in memory at once."""
        if self.path == ":memory:" or self.path.startswith("file:"):
            yield from self.query(sql, params)
            return
        con = sqlite3.connect(Path(self.path).resolve().as_uri() + "?mode=ro", uri=True,
                              check_same_thread=False, timeout=30)
        try:
            con.row_factory = sqlite3.Row
            cur = con.execute(sql, tuple(params))
            while rows := cur.fetchmany(size):
                yield from (dict(r) for r in rows)
        finally:
            con.close()

    def reader(self) -> "_Reader":
        """This database with its reads on the second connection: hand it to a
        read-only function that runs on a worker thread
        (`await asyncio.to_thread(perf_history.query_history, db.reader(), ...)`)."""
        return _Reader(self)

    def delete_in_steps(self, table: str, where: str, params: Iterable[Any] = (), *,
                        ordered: bool = False, step: int = DELETE_STEP) -> int:
        """DELETE FROM table WHERE <where>, one slice of `step` rowids at a time, letting
        go of the lock between slices. One DELETE over a large table scans all of it
        with the lock held (128 s on the live router); a slice holds it for milliseconds.

        `ordered=True` is for append-only tables whose rows get newer as rowid grows
        (logs): the walk stops at the first slice that has rows but nothing to delete,
        so an hourly prune reads the old end of the table, not all of it."""
        params = tuple(params)
        # v0.181.428: nothing goes before the history file has it (history.py), whoever asks
        top = self.delete_limit(table) if self.delete_limit is not None else None
        # one aggregate per SELECT: SQLite answers MIN or MAX from the end of the b-tree,
        # but reads the whole table when asked for both at once (1.1 s on cc_parts)
        lo = (self.query_one(f"SELECT MIN(rowid) AS a FROM {table}") or {}).get("a")
        if lo is None:
            return 0
        hi = (self.query_one(f"SELECT MAX(rowid) AS b FROM {table}") or {}).get("b")
        a, last, n = int(lo), int(hi if hi is not None else lo), 0
        if top is not None:
            last = min(last, int(top))
        off_loop = threading.current_thread() is not threading.main_thread()
        # v0.181.128: `step` is the largest slice. The walk starts small and sizes each
        # slice by how long the last one took: 4,000 rows of cc_build_runs (each with its
        # thumbnails, stored before the time column) held the lock for 5.4 s
        size = min(step, DELETE_FIRST_STEP)
        while a <= last:
            b = a + size if top is None else min(a + size, last + 1)
            t0 = time.monotonic()
            d = self.execute_count(
                f"DELETE FROM {table} WHERE rowid >= ? AND rowid < ? AND ({where})",
                (a, b) + params)
            took = time.monotonic() - t0
            if took > DELETE_SLOW_SECONDS:
                size = max(DELETE_MIN_STEP, size // 4)
            elif took < DELETE_FAST_SECONDS:
                size = min(step, size * 2)
            n += d
            if ordered and not d and self.query_one(
                    f"SELECT 1 AS x FROM {table} WHERE rowid >= ? AND rowid < ? LIMIT 1", (a, b)):
                break
            a = b
            if off_loop:
                time.sleep(0.004)          # the event loop gets the lock before the next slice
        return n

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> Optional[dict]:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    @contextlib.contextmanager
    def _commit(self):
        """Commit what the block wrote. A block that fails leaves nothing for the next write to
        commit; inside a caller's own transaction that is the caller's to decide."""
        own = not self._conn.in_transaction
        try:
            yield
        except BaseException:
            if own:
                self._conn.rollback()
            raise
        self._conn.commit()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        t0 = time.monotonic()
        with self._lock:
            t1 = time.monotonic()
            with self._commit():
                cur = self._conn.execute(sql, tuple(params))
            out = cur.lastrowid or cur.rowcount
        self.note_slow(sql, t0, t1)
        return out

    def execute_count(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Run an UPDATE/DELETE and return the number of rows it touched
        (execute() returns lastrowid when there is one, which a DELETE
        inherits from the last INSERT)."""
        t0 = time.monotonic()
        with self._lock:
            t1 = time.monotonic()
            with self._commit():
                cur = self._conn.execute(sql, tuple(params))
            out = cur.rowcount
        self.note_slow(sql, t0, t1)
        return out

    def executemany(self, sql: str, seq: Iterable[Iterable[Any]]) -> None:
        with self._lock, self._commit():        # all rows, or none when one fails
            self._conn.executemany(sql, [tuple(p) for p in seq])

    # -- kv ----------------------------------------------------------------------

    def kv_get(self, key: str) -> Optional[str]:
        row = self.query_one("SELECT value FROM kv WHERE key=?", (key,))
        return row["value"] if row else None

    def kv_set(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def kv_del(self, key: str) -> None:
        self.execute("DELETE FROM kv WHERE key=?", (key,))

    # -- event log (troubleshooting, §4.9 item 7) ---------------------------------

    def log_event(self, level: str, source: str, message: str, detail: str = "") -> None:
        try:
            from .request_context import project_owner
            project, owner = project_owner()
            self.execute(
                "INSERT INTO event_log(ts, level, source, message, detail, project_id, owner) "
                "VALUES(?,?,?,?,?,?,?)",
                (utcnow(), level, source, message[:500], (detail or "")[:4000], project, owner),
            )
        except Exception:  # logging must never take down a request
            log.exception("failed to write event_log row")
        if level == "error":
            log.error("[%s] %s %s", source, message, detail[:500] if detail else "")
        elif level == "warning":
            log.warning("[%s] %s", source, message)

    def close(self) -> None:
        with self._ro_lock:
            if self._ro is not None:
                self._ro.close()
                self._ro = None
        with self._lock:
            self._conn.close()
