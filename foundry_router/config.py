"""Configuration loading and persistence.

Config lives in one YAML file on a mounted volume (default /config/config.yaml,
overridable via FOUNDRY_CONFIG). The web UI edits config through save_config(),
which re-serializes the whole document — comments in a hand-edited file are
lost on the first UI-driven save. That tradeoff (full round-trip vs. carrying a
comment-preserving YAML dependency) was accepted to keep dependencies minimal
(design doc §2); config.example.yaml remains the commented reference.

``${VAR}`` strings are expanded from the environment at *load* time, but the
raw (unexpanded) document is kept for saving, so secrets never get baked into
the file by a UI round-trip.
"""

from __future__ import annotations

import copy
import logging
import os
import re
import shutil
import threading
from pathlib import Path
from typing import Any, Literal, Optional, Union, get_args

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

log = logging.getLogger(__name__)

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
# provider-keys.env beside config.yaml (provider_keys.py): the fallback for ${NAME}
# when the environment has no value. ConfigStore refreshes it before each expansion.
_FILE_ENV: dict[str, str] = {}


def _env_value(name: str) -> str:
    return os.environ.get(name) or _FILE_ENV.get(name, "")


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_RE.sub(lambda m: _env_value(m.group(1)), value)
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    return value


# --------------------------------------------------------------------------- #
# Pydantic models mirroring config.example.yaml                               #
# --------------------------------------------------------------------------- #

class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 11435
    # Browser-based clients (e.g. PhishGuard) enforce CORS; without these headers
    # a cross-origin fetch fails with a bare "NetworkError". Default "*" suits the
    # internal, no-auth posture — restrict to specific origins if the endpoint is
    # ever exposed. Empty list disables CORS entirely.
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])
    # List reachable embedding models (real backend names, capability
    # "embedding") in /api/tags and /v1/models next to the personas, so
    # embedder pickers (AnythingLLM, Open WebUI) can find them.
    list_embedding_models: bool = True


class AgentBrainConfig(BaseModel):
    # How persona requests are routed:
    #   auto        — use the brain while it's configured and healthy; the
    #                 moment it's down / unconfigured, skip it instantly and
    #                 serve requests in passthrough (no waiting on timeouts).
    #   brain       — always route through the brain; a failed call degrades
    #                 per request to the static fallback (the original design).
    #   passthrough — never call the brain: each persona picks a worker by its
    #                 static policy (pins / allowlist / ranking / guardrails)
    #                 and the request — client tools, thinking, sampling — is
    #                 forwarded directly. Foundry then acts as a smart proxy +
    #                 MCP / backend manager with failover.
    routing_mode: Literal["auto", "brain", "passthrough"] = "auto"
    provider: Literal["ollama", "meridian", "openrouter"] = "ollama"
    endpoint: str = "http://localhost:11434"
    model: str = ""
    api_key: Optional[str] = None
    # Meridian routing profile for the brain when provider=meridian (sent as
    # x-meridian-profile). None = Meridian's own active/sticky routing.
    meridian_profile: Optional[str] = None
    keep_alive: int | str = -1
    max_tokens: int = 4096
    options: dict = Field(default_factory=dict)

    # Context-budget knobs — per-deployment tuning, editable live in the web
    # UI (Backends tab). Found the hard way: a 6GB local brain at num_ctx 6144
    # has only ~1500 tokens of headroom after the system prompt + tool
    # schemas; feeding a 22k-char tool result back into it silently truncates
    # the conversation (dropping the user's message) instead of erroring.
    # Defaults are sized for a small local brain; raise them if the brain is
    # Claude-class. The FULL untruncated tool result always reaches the user
    # via return_to_user(use_last_result=true) — these only cap what the
    # brain itself sees when deciding what to do next.
    tool_result_limit_chars: int = 2000   # per tool result fed back to the brain
    mcp_result_limit_chars: int = 2000    # same, for MCP tool results
    # Output budget for worker-model calls. Reasoning counts toward it, so a
    # thinking model writing a large file edit needs room (8192 cut Cline's
    # tool calls short). Per-persona override: max_output_tokens.
    worker_max_tokens: int = 32768
    # How much of an MCP tool result a WORKER model sees (its own tool loop and
    # direct-mode persona tools). Separate from mcp_result_limit_chars, which
    # protects the small brain's context: a worker with a large context should
    # get the whole page / search result, not a 2k-char preview.
    worker_tool_result_chars: int = 24000
    # keep_alive passed to Ollama workers so a heavy model (e.g. a 27B at 131K
    # context ≈ 22GB) stays RESIDENT between requests instead of cold-loading
    # ~22GB every call — the main cause of multi-minute first-token latency (and
    # proxy 504s) for coding clients like Cline. None = backend default (~5min);
    # "30m"/"24h"/"-1" keep it warm. Applies to direct-dispatch worker calls.
    worker_keep_alive: Optional[str] = "30m"
    # Direct-dispatch (Cline/coding clients) streams the worker's output live when
    # ON: each token is real proof the backend is generating (keeps the connection
    # alive, resets the read timeout per chunk — no total-time wall) and the
    # client shows it typing in real time. OFF (default) = one blocking call, the
    # full answer at the end. Streams for Ollama, openai-dialect (llama.cpp /
    # vLLM / Unsloth / OpenRouter) and Claude-via-Meridian backends.
    direct_stream: bool = True
    # Direct-stream keep-alive: while streaming to a coding client (Cline), if the
    # backend sends no chunk for this many seconds (a silent prompt-eval or a
    # model that buffers its reasoning), Foundry injects a small "still working…
    # Ns" thinking chunk. Keeps the client showing progress instead of a frozen
    # "Thinking…", and the bytes reset idle timers along the path (client read
    # timeout, proxy) so long generations don't get killed. 0 = off. direct_stream
    # only.
    direct_stream_heartbeat_seconds: int = 10
    # Visible status cadence for ALL keep-alives: every heartbeat sends
    # invisible keep-alive bytes, but a "⏳ … still working · 2m 05s" line is
    # shown only at ~30s, ~60s, then every N seconds (each visible line is a new
    # line in the client's thinking panel). 0 = never show, bytes only.
    heartbeat_visible_seconds: int = 60
    # Direct streaming, before a model call's first token: the first visible
    # "still working" line comes at this many seconds instead of 30 (then 20s,
    # 40s, 60s … as above). Covers a wait with no progress report: queued
    # behind a busy single-slot server, or a backend that can't report
    # prompt progress. 0 = the old 30s.
    heartbeat_first_visible_seconds: int = 10
    # Direct streaming: show llama.cpp / Strata prompt-reading progress
    # ("⏳ reading prompt… 45% (8.2k / 18k new tokens) · 7s") before the first
    # token — the first report, then each 25% step, at most 4 lines a call;
    # prompts with under 4k tokens to read show none. Status lines only: the
    # prompt, think level and cache are untouched, and the lines are scrubbed
    # from history a client echoes back.
    prefill_progress_lines: bool = True
    # Context guard (direct / raw-model paths): before dispatch, estimate the
    # prompt (messages + tool definitions) and, if it would overflow the model's
    # window minus the output reserve, trim the copy sent to the model — oldest
    # tool results cut first, then the oldest turns after the task. The client
    # keeps its full history; the turn says what was cut. "off" = send as-is.
    context_guard: Literal["trim", "off"] = "trim"
    # Sticky guard: remember per conversation how many steps are already
    # collapsed and only ever collapse more (never un-trim, never move the cut
    # back). The stateless guard flipped between trimmed and untrimmed prompts
    # turn to turn near the limit and every flip cost a full re-prefill.
    context_guard_sticky: bool = True
    # Output tokens kept free for the answer when the guard decides whether to
    # trim. 0 = auto: the request's max tokens capped at 8192 (and 1/4 of the
    # window), so the guard only trims a conversation that truly won't fit and
    # the client's own compaction (Cline: 90% of the window) runs first.
    context_guard_reserve_tokens: int = 0
    # Stall watchdog (direct_stream): if a backend sends NO output (no token,
    # thinking or tool call) for this long, the call is abandoned (the upstream
    # request is closed so it stops using the GPU / Claude session) and — if
    # nothing reached the client yet — the next model the persona allows takes
    # over. Keep-alive pings from the backend don't count as output. Set it
    # above your slowest legitimate prefill (a 27B model reading a 150k-token
    # Cline context can take several minutes). 0 = off.
    direct_stream_stall_seconds: int = 900
    # AGENT mode: stream the worker's REASONING (its native thinking tokens) live
    # as narration while it generates, WITHOUT streaming the answer — the brain
    # still gets the full content and reviews it (refusal/permissive fallback,
    # outcome-judge, escalation) before forwarding. So you watch the model reason
    # in real time, but the final answer is still gated. Ollama workers only.
    stream_worker_reasoning: bool = False
    # Reasoning effort for local (Ollama) workers that support thinking: sent as
    # the /api/chat `think` field. A level string ("low"/"medium"/"high"/"xhigh"
    # — model-dependent, e.g. Qwen3.8 accepts low/medium/xhigh) requests that
    # effort; "off" disables thinking (fastest); blank = the model's default.
    # Applied ONLY to models whose /api/show reports a `thinking` capability, so
    # it never breaks non-reasoning locals. One backend-wide knob for the fleet.
    reasoning_effort: Optional[str] = None
    # Global default sampling/generation options merged into every worker call
    # (Ollama `options`: temperature, top_p, top_k, min_p, repeat_penalty, seed,
    # stop, …). A persona's sampling_options override these, and a client's
    # explicit options override both. Empty = send nothing (each model's own
    # defaults). "Best default, then tweak per persona."
    sampling_defaults: dict = Field(default_factory=dict)
    # Worker-side tool calling (opt-out default): when the selected worker owns
    # the MCP tool loop itself, this bounds its tool-call turns before the
    # request is handed to the brain to finish — mirrors the brain's own step
    # cap, prevents a worker looping indefinitely on tool calls.
    # v0.181.112: 25 (was 6) so an intricate task can use many tools in one request; a
    # persona's max_tool_steps overrides it. The poll guard, the paid-call cap, the context
    # guard and the wrap-up round at the cap still stop a runaway loop.
    worker_tool_max_steps: int = 25
    # Main-model mode (main_route.py, v0.181.140). A conversation that overflowed to
    # another model goes back to the persona's main model only when that model has
    # been idle this long and the conversation is at most this many tokens (the
    # main model has not seen it, so it reads all of it before the first word).
    main_return_idle_seconds: float = Field(default=5.0, ge=0, le=3600)
    main_return_max_tokens: int = Field(default=8000, ge=0, le=2_000_000)
    # models tried for one request before it fails
    main_max_tries: int = Field(default=3, ge=1, le=10)
    # v0.181.141: a main-model persona's answer goes to the client word by word as
    # the model writes it (its reasoning too), on every backend type. Off = the
    # answer arrives whole once the model has finished (progress lines meanwhile).
    # A persona with a review pass always gets the whole answer: the review may
    # change it.
    stream_answers: bool = True
    # v0.181.142: while a streaming main-model call shows nothing (the model is
    # reading the prompt, or writing a tool call), a status line goes out this often
    # with what it is doing. 0 = only the ordinary keep-alive lines.
    main_progress_seconds: float = Field(default=3.0, ge=0, le=120)
    # v0.181.158: helpers the main model asks for in one turn run at the same
    # time. Off = one after another.
    helpers_parallel: bool = True
    # Models (a part of the model id, any case) whose thinking is turned off on a turn
    # that offers tools: Qwen3.5 on llama.cpp can write its tool call inside the
    # thinking block, where it never runs (llama.cpp issue 20837). Turns without tools
    # keep the model's thinking. Note a thinking change between turns re-reads the
    # prompt on llama.cpp, so list only models that need it.
    no_think_with_tools: list[str] = Field(default_factory=lambda: ["qwen3.5"])
    # v0.181.278: a request that asks for the whole reply at once (stream false: AnythingLLM
    # @agent, scripts) and is still working after this many seconds gets status 200 and a
    # space every this many seconds until the JSON is ready, so a client or proxy timeout
    # does not drop a long tool turn. A reply ready sooner goes out as before. 0 = off.
    buffered_keepalive_seconds: float = Field(default=20.0, ge=0, le=600)
    # Input-side twin of tool_result_limit_chars: caps what the brain sees of
    # a large pasted user message (file/code) before its FIRST routing
    # decision — otherwise a 23k-char paste blows the brain's context before
    # it ever gets to route. The worker still receives the complete original
    # via the ask_* tools' include_full_user_message flag.
    user_input_preview_chars: int = 2000
    # Streaming keep-alive: while a worker/brain/MCP call is in flight, emit a
    # "still waiting" narration line every this-many seconds so reverse
    # proxies and clients never mistake a working request for a dead one
    # (found live: a failover-then-cold-load chain took 422s and produced a
    # real answer, but the client's connection had already been closed —
    # raising the proxy timeout can't keep up with worst-case chains; flowing
    # bytes can). 0 disables.
    heartbeat_seconds: float = 10.0


class BackendConfig(BaseModel):
    name: str
    # `type` is required (§4.3): three different wire protocols, and e.g.
    # Meridian would silently fail if spoken to in Ollama protocol.
    # "anthropic-api" (2026-11-03): Anthropic's own Messages API with an API key
    # (https://api.anthropic.com) - metered per token, never a subscription window;
    # the router places the prompt-cache markers itself (cache_ttl).
    type: Literal["ollama", "anthropic-compatible", "openai-compatible", "anthropic-api"]
    url: str
    api_key: Optional[str] = None
    priority: int = 100
    # False = parked: kept in the config (and listed in the UI) but never
    # probed, routed to, or alerted on — for switching servers off while
    # testing without deleting their settings.
    enabled: bool = True
    # `flavor` names the SERVER SOFTWARE behind the wire protocol so the Host
    # Admin UI can offer the right management surface. `type` is only the wire
    # dialect (ollama / openai / anthropic); several very different servers speak
    # the openai dialect (llama.cpp, Unsloth, vLLM, plain OpenAI) but expose
    # different admin endpoints. Ollama has full model CRUD (pull/copy/rename/
    # delete/create); the openai-dialect servers expose only READ-ONLY
    # diagnostics (list models / props / health / slots). None = infer from
    # `type` (ollama -> "ollama", else -> "openai").
    # "openrouter" (v0.181.288): serves only the models picked for it (`models`), out
    # of the ~475 OpenRouter lists; a backend at openrouter.ai with no flavor is one too.
    flavor: Optional[Literal["ollama", "llamacpp", "unsloth",
                             "vllm", "openai", "cliproxyapi", "openrouter"]] = None
    # Per-backend concurrency: at most this many calls run on the backend at
    # once (e.g. llama.cpp's -np slots); more wait in a queue that takes turns
    # between clients, so one client's burst can't starve another. None = no
    # limit (the backend queues internally, invisibly).
    max_concurrent: Optional[int] = None
    queue_timeout_seconds: float = 300.0
    # Helper streams this backend serves next to your main one, counted as
    # distinct client sessions active on it (a session stays active until
    # session_hold_seconds after its last call): 0 = the main stream only,
    # 1 = main + one sub-agent, ... None = no limit. A session over the limit
    # waits up to queue_timeout_seconds for a slot, then is refused (budget.py).
    helpers_allowed: Optional[int] = Field(default=None, ge=0)
    # How long a session keeps its stream after a call that ended in a tool
    # call (it is coming back: a tool result, or its sub-agent's answer). A call
    # that ended in a final answer frees the stream at once, so a new task
    # never waits for a finished one.
    session_hold_seconds: float = Field(default=60.0, ge=0, le=3600)
    # v0.181.118 (lanes.py): a LANE is a small local backend for short jobs. Its
    # models are left out of automatic routing; a persona reaches it by naming its
    # model, or through divert-when-busy. A request must fit the limits below.
    lane: bool = False
    lane_max_prompt_tokens: int = Field(default=3000, ge=0, le=2_000_000)
    # output cap for a call served by the lane (0 = the persona's own cap)
    lane_max_output_tokens: int = Field(default=400, ge=0, le=200_000)
    lane_allow_tools: bool = False
    lane_thinking: bool = False
    # Optional discovery fallback ONLY — used if the backend exposes no
    # model-list endpoint (§4.3: "do not hardcode model lists for backends
    # that can be discovered").
    models: list[str] = Field(default_factory=list)
    # Meridian routing profile (anthropic-compatible backends only). Meridian
    # picks the Claude account/profile per request from the `x-meridian-profile`
    # header; set this to pin every call from THIS backend to a named profile
    # (e.g. run two Foundry backends, one per Claude account). None = let
    # Meridian use its active/sticky routing.
    meridian_profile: Optional[str] = None
    # v0.181.425: the profile whose usage is read for this connection. Empty = the router-wide
    # meridian.usage_profile while there is one Claude account, else its meridian_profile
    # (claude_accounts.reading_of).
    usage_profile: Optional[str] = None
    # Models this connection never gets, although its server lists them (a Claude plan without
    # them, one account of several). Names, or patterns such as claude-fable*.
    skip_models: list[str] = Field(default_factory=list)
    # The longest prompt this connection takes, in tokens (a smaller plan refuses long ones).
    # A longer conversation goes to another connection or the next model. None = the model's own.
    max_prompt_tokens: Optional[int] = Field(default=None, ge=1000)
    # This Claude account's own limits for its pace. None = the ones of the usage safeguards.
    daily_share_pct: Optional[float] = Field(default=None, ge=1, le=100)
    runout_from_pct: Optional[float] = Field(default=None, ge=0, le=100)
    # Meridian adapter to use (sent as x-meridian-agent), e.g. "opencode" or
    # "passthrough". None = Meridian's own default for an unrecognised client
    # (its MERIDIAN_DEFAULT_AGENT, else the OpenCode adapter — which forwards
    # thinking blocks and returns tool_use to the caller, what Foundry needs).
    meridian_agent: Optional[str] = None
    # Subscription backend that is NOT Meridian (e.g. CLIProxyAPI in front of a
    # ChatGPT Plus login): treated as paid for the guardrails — never as metered
    # dollars, never as free local. Meridian (anthropic-compatible) is always a
    # subscription. A $20 plan reports no usage to Foundry, so the call budgets
    # below are the guard: calls this backend served in the last 5 hours / 24
    # hours, counted from Foundry's own subscription usage log. None = no cap.
    subscription: bool = False
    call_budget_5h: Optional[int] = None
    call_budget_daily: Optional[int] = None
    # The owner says: no Claude or ChatGPT subscription is behind this server, although it
    # serves models of those names (a local model, or an API paid by the token). Without it
    # such a server has no usage guard and gets no automated calls (usage_stop.disguised).
    no_plan: bool = False
    # v0.181.426: the user this connection belongs to (Access -> Users). Closed to everybody
    # else, the router's own work included (user_access.py). Empty = the admins'.
    belongs_to: str = Field(default="", pattern=r"^(?:[a-z][a-z0-9_.-]{1,31}|!)?$")
    # CLIProxyAPI usage readings (flavor "cliproxyapi"): its management key
    # lets Foundry read the usage windows each signed-in account reported
    # (ChatGPT 5-hour / weekly %, Claude Code 5h / 7d utilization) from
    # GET /v0/management/auth-files, and stop using the backend's models once
    # a window reaches the limit. Needs CLIProxyAPI's management.secret-key
    # (and management.allow-remote: true when Foundry runs on another host).
    # management_url defaults to the backend url without /v1.
    management_key: Optional[str] = None
    management_url: Optional[str] = None
    # Per-backend override of subscription_usage.limit_pct.
    usage_limit_pct: Optional[float] = None
    # Prompt-cache lifetime the router asks for on an "anthropic-api" backend:
    # "1h" (writes cost 2x input, reads 0.1x; survives long tool waits such as a
    # Studio gate) or "5m" (writes 1.25x). Ignored by other backend types.
    cache_ttl: Literal["5m", "1h"] = "1h"

    def skips(self, model: str) -> bool:
        """Is this one of the models the connection must not get?"""
        from fnmatch import fnmatchcase
        m = str(model or "").lower()
        return any(fnmatchcase(m, p.strip().lower()) for p in self.skip_models if p.strip())

    def served(self, models) -> list[str]:
        return [m for m in models or [] if not self.skips(m)] if self.skip_models else list(models or [])

    @property
    def is_subscription(self) -> bool:
        # flavor "cliproxyapi" (CLIProxyAPI: ChatGPT/Codex, Claude Code, Gemini
        # sign-ins behind the openai dialect) is a subscription by definition.
        return (self.subscription or self.type == "anthropic-compatible"
                or self.flavor == "cliproxyapi")

    @property
    def effective_flavor(self) -> str:
        """The admin flavor to drive the Host Admin panel: the explicit `flavor`
        if set, else inferred from the wire `type` (ollama -> ollama, anything
        else -> a generic openai diagnostics surface)."""
        from .openrouter import is_openrouter
        if is_openrouter(self):
            return "openrouter"
        if self.flavor:
            return self.flavor
        if self.type == "anthropic-compatible":
            return "meridian"         # the only anthropic-compatible server Foundry targets
        if self.type == "anthropic-api":
            return "anthropic"
        return "ollama" if self.type == "ollama" else "openai"


class InternalPoolConfig(BaseModel):
    backends: list[BackendConfig] = Field(default_factory=list)


class OllaConfig(BaseModel):
    url: str = "http://localhost:40114"


class LiteLLMConfig(BaseModel):
    url: str = "http://localhost:4000"
    api_key: Optional[str] = None


class BackendPoolConfig(BaseModel):
    mode: Literal["internal", "olla", "litellm"] = "internal"
    health_check_interval_seconds: int = 15
    failure_threshold: int = 3
    cooldown_seconds: int = 60
    # httpx READ timeout for a worker call (connect stays short at 5s for fast
    # failover). A big single-shot local generation — a coding client asking a
    # 27B to write a whole file — legitimately runs past 300s, tripping a
    # ReadTimeout, so the default is generous. Set lower only if your models are
    # small/fast. (The ultimate fix for unbounded generations is streaming, where
    # the timeout resets per chunk.)
    request_timeout_seconds: int = 1200
    # A connection paid by the token serves a model that a subscription serves too, or a Claude
    # model of any name while there is a Claude subscription: only the owner switches it on
    # (connections.py). Off: such a call fails with a clear message.
    paid_may_take_over: bool = False
    internal: InternalPoolConfig = Field(default_factory=InternalPoolConfig)
    olla: OllaConfig = Field(default_factory=OllaConfig)
    litellm: LiteLLMConfig = Field(default_factory=LiteLLMConfig)


class GuardrailsConfig(BaseModel):
    authority: Literal["internal", "defer_to_pool"] = "internal"
    max_steps_per_request: int = 30
    max_paid_calls_per_request: int = 3
    daily_spend_cap_usd: Optional[float] = None
    weekly_spend_cap_usd: Optional[float] = None


class SubscriptionUsageConfig(BaseModel):
    # Subscription proxies that report usage windows (CLIProxyAPI): a model is
    # not used once any window covering it is at or above this percentage, so
    # persona cascades move on to the next model before the plan runs out.
    limit_pct: float = 85.0
    # Background refresh for the dashboard; requests also read it on demand.
    poll_seconds: int = 60
    # How long one read of the management API is reused.
    cache_seconds: float = 20.0
    # Headroom before the cutoff. Readings are passive (they move only when a
    # response completes), so a model whose worst window is within
    # reserve_pct + 2 points of its cutoff bypasses cache_seconds and re-reads
    # the management API before every decision. The call is denied at the cutoff.
    reserve_pct: float = 3.0
    # Calls admitted but not yet reflected in a reading count against the cutoff
    # (points each) so concurrent requests can't all pass on one stale reading.
    # A reservation ends when a newer reading arrives or after
    # inflight_ttl_seconds. 0 disables the count.
    inflight_pct: float = 0.5
    inflight_ttl_seconds: float = 120.0
    # false (default): an account whose usage can't be read (management API
    # down, no reading yet) lets the call through, as before. true: unreadable
    # usage is NOT available capacity and the model is denied.
    fail_closed: bool = False


class HelperPolicyConfig(BaseModel):
    """Optional coding helpers (quota_gate.py, docs/HELPER_POLICY.md).

    Applies ONLY to calls from sessions a coordinator bound with an optional
    purpose (code_proposal, test_design, debug_advice, exploration). Required
    work (implementer, planning, review, closeout, blocker diagnosis) and
    unbound/manual traffic keep the existing guardrails unchanged."""
    # Off until an operator turns it on: with it off, optional-purpose calls
    # are refused (fail closed), never admitted unchecked.
    optional_enabled: bool = False
    # Admit optional work on an account only while EVERY applicable window
    # (session, weekly, model-scoped) is below this percentage USED.
    cutoff_pct: float = 70.0
    # After a defer, resume only once every window is below cutoff - hysteresis
    # and at least cooldown_seconds have passed since the defer.
    hysteresis_pct: float = 5.0
    cooldown_seconds: int = 600
    # A reading whose upstream OBSERVATION is older than this is UNKNOWN
    # (not zero), however recently Foundry fetched it.
    max_observation_age_seconds: int = 1800
    # Order in which coordinator helpers try backends (backend names).
    backend_preference: list[str] = Field(default_factory=list)
    # Backends used only for helper units marked value: high.
    selective_backends: list[str] = Field(default_factory=list)
    # Required helper calls allowed per run before further calls of that
    # purpose count as optional (a model can't stretch "planning" forever).
    required_helper_sessions_per_run: int = 2
    # How a decision is cached per account (seconds).
    decision_cache_seconds: float = 15.0
    # Meridian's own quota endpoint doesn't say WHEN it observed usage. Only
    # for backends listed here is its oauth-sourced reading taken as observed
    # at fetch time (labelled as an assumption). The auth companion's live
    # /api/oauth/usage source (meridian.usage_profile) needs no such setting.
    trust_fetch_time_for: list[str] = Field(default_factory=list)
    # When a coordinator asks whether a helper may run and the ONLY problem is
    # that the usage reading went stale while the backend sat idle, send one
    # tiny probe (the "Can it serve?" probe: 16 tokens, thinking off) to that
    # backend to refresh its usage reading, then decide again. Never when a
    # window is at/over the cutoff, the source is broken, or the backend is
    # busy; at most once per refresh_probe_min_interval_seconds per backend.
    refresh_probe: bool = True
    refresh_probe_min_interval_seconds: int = 600
    # A quota usage source that fails only now and then (the usage endpoint's own
    # HTTP 429 while inference works) must not flap the operator alert: raise
    # it only after the source has failed continuously this long, and resolve
    # it only after readings have been good continuously this long.
    source_alert_after_seconds: int = 600
    source_resolve_after_seconds: int = 300


class MeridianConfig(BaseModel):
    # Real per-profile usage-window data (buckets of five_hour/weekly
    # utilization). The old default "/telemetry" pointed at the HTML dashboard
    # and could never work — deployed configs that still carry telemetry_path
    # are simply ignored (pydantic drops unknown keys) and get this default.
    quota_path: str = "/v1/usage/quota"
    # Profile name to pull REAL usage for via the auth companion's /usage endpoint
    # (Anthropic's /api/oauth/usage, which serves Pro accounts — Meridian's own
    # /v1/usage/quota skips non-Max). When set AND the auth companion is
    # configured, this becomes the usage source that drives conservation; blank =
    # use Meridian's quota endpoint directly. See docs/MERIDIAN_AUTH.md.
    usage_profile: Optional[str] = None
    min_window_fraction: float = 0.05
    # Active oauth-staleness watch: poll the quota endpoint on this interval
    # so `sources.oauth` going null is caught within minutes (Events alert +
    # UI banner) instead of whenever someone happens to compare numbers with
    # the Claude app. The endpoint is read-only and free to poll. 0 disables.
    quota_poll_seconds: int = 300
    # Adaptive tier conservation (usage-aware routing): as the window fills,
    # progressively deny more expensive Claude tiers so remaining budget goes
    # to work that needs it. Both live-editable in the Guardrails tab.
    conserve_premium_at: float = 0.7   # general window >=70% used: deny Opus-class and above
    conserve_strong_at: float = 0.85   # general window >=85% used: deny Sonnet too (Haiku/local only)
    # Fable/Mythos-class has its OWN weekly bucket on the plan (~50% of total
    # usage) — this threshold applies to THAT bucket, not the general window.
    conserve_fable_at: float = 0.8     # Fable bucket >=80% used: deny Fable, point at Opus
    # Purchased usage credits kick in when windows exhaust. "last_resort":
    # first Claude attempt after exhaustion is denied with instructions to try
    # local; an insistent second attempt is permitted and logged as spending
    # credits. "never": exhaustion is a hard stop (credits never burned).
    usage_credits: Literal["never", "last_resort"] = "never"
    # User-directed paid routing: when the user's own message explicitly
    # requests a paid model ("use claude", "route this to opus"), the request
    # is honored past the free-first default — but if the relevant usage
    # window is at/above this fraction (or exhausted, or tier conservation
    # would deny the call), the router first pauses and asks the user in chat
    # to confirm spending the usage. Their "yes" bypasses tier conservation
    # for that request; dollar spend caps are never bypassed.
    confirm_user_paid_at: float = 0.5


class ResearchToolRef(BaseModel):
    server: str = ""
    tool: str = ""
    query_param: str = "query"
    url_param: str = "url"


class ResearchConfig(BaseModel):
    enabled: bool = True
    sweep_hours: int = 24
    stale_days: int = 14
    # Fetch-attempt budget. Ranking spends it best-first and an early-stop halts
    # once enough page material fills the corpus cap, so a higher ceiling mainly
    # buys resilience to dead/404 top candidates rather than more fetches.
    max_pages_per_model: int = 8
    # Total characters of assembled research corpus fed to the extraction LLM.
    # The ceiling is that model's context: the default 6GB brain (num_ctx ~6144)
    # is already near its limit at 24000 chars, so DON'T raise this unless you
    # point registry.research.model at a larger dedicated research model — then
    # a higher cap lets the extra pages actually reach the extractor.
    corpus_char_limit: int = 24000
    # Per-PAGE chars kept from each fetched page. Long model cards (HuggingFace)
    # and spec pages carry their benchmark tables well past 8000 chars; raise
    # this (with corpus_char_limit) when the extractor keeps missing scores that
    # are visibly on the page. Costs corpus budget per page.
    page_char_cap: int = 8000
    # Per-SEARCH chars kept from each search result blob (snippets). Pages carry
    # the real tables, so this stays smaller than page_char_cap by default.
    search_snippet_chars: int = 2500
    # Extra search-query templates, appended to the 7 built-ins. Use {name} for
    # the model name (e.g. "{name} specs hardware requirements",
    # "{name} site:huggingface.co", "{name} LiveCodeBench AIME GPQA"). More
    # queries surface more candidate pages before ranking spends the fetch budget.
    extra_queries: list[str] = Field(default_factory=list)
    # Explicit context size (num_ctx) for the research model, in tokens. 0 = auto:
    # size num_ctx to just fit corpus_char_limit + the reply. Set this to match a
    # persona's context_window when the research model is SHARED with a worker
    # persona — otherwise the sweep reloads that model at this smaller size and
    # thrashes with the persona's larger load (Foundry stays the single context
    # source of truth). Capped at the model's trained window either way.
    context_window: int = 0
    model: Optional[str] = None  # None => reuse the agent_brain model
    # Optional text prepended to every research search query. Its purpose is
    # SearXNG "bang" engine selection: setting e.g. "!google !bing !startpage"
    # restricts research searches to reliable engines and EXCLUDES the ones that
    # wall automated scraping — Brave (429 suspensions) and DuckDuckGo (CAPTCHA),
    # which no amount of client-side backoff clears. Empty = SearXNG's defaults.
    search_prefix: str = ""
    search: ResearchToolRef = Field(default_factory=ResearchToolRef)
    fetch: ResearchToolRef = Field(default_factory=ResearchToolRef)
    # NOTE: SearXNG pacing / 429-backoff moved to the MCP server config
    # (mcp.servers[].pace_seconds / rate_limit_retries / rate_limit_backoff_
    # seconds) so it covers EVERY caller — the research sweep, the worker-side
    # tool loop, and the brain's own tool calls — not just this background pass.


class RegistryConfig(BaseModel):
    openrouter_poll_hours: int = 24
    research: ResearchConfig = Field(default_factory=ResearchConfig)


class MCPServerConfig(BaseModel):
    name: str
    url: str
    transport: Literal["streamable-http", "sse"] = "streamable-http"
    # Operator on/off switch. Disabled = the connection is kept but the server
    # is skipped everywhere: no discovery/sync, no dialing, its tools drop from
    # the registry (so workers, the brain, and the Foundry-MCP aggregator stop
    # seeing them). Flip it back on to restore, no re-add needed. Default on so
    # existing servers are unchanged.
    enabled: bool = True
    headers: dict[str, str] = Field(default_factory=dict)
    # Media generation (ComfyUI, TTS, music) can take far longer than a text
    # tool call — per-server budget instead of one global assumption.
    timeout_seconds: int = 300
    # Rate-limit handling, applied to EVERY caller of this server (research
    # sweep, worker-side tool loop, the brain's own tool calls) since they all
    # funnel through MCPManager. SearXNG fans each query out to external engines
    # that 429 a burst; set pace_seconds on that server to space calls. 429-
    # backoff is on by default so any caller recovers even without pacing.
    pace_seconds: float = 0.0                    # min gap between calls to this server (0 = off)
    rate_limit_retries: int = 3                  # extra attempts on a 429 before giving up
    rate_limit_backoff_seconds: float = 30.0     # escalating backoff between those retries
    # Code-execution flag (code-sandbox spec). Purely operator-declared — there
    # is NO name-based special-casing anywhere; any server the operator marks
    # gets: the full-code audit trail (arguments captured in tool_call_log), a
    # persona "code execution" badge, and the sandbox controls in the MCP
    # editor. Default false keeps every existing/normal server unchanged.
    executes_code: bool = False
    # Arguments FORCE-MERGED into every tool call to this server, config winning
    # over whatever the model passed. Generic by design — the operator supplies
    # whatever keys THIS sandbox expects (cpus/memory/network/etc.), so no wire
    # vocabulary is baked into Foundry, and a second sandbox instance is just
    # another entry with different values. For a code sandbox this is the safety
    # gate: a model literally cannot flip network on if the operator set it off
    # here. The GUI's CPU/memory/network steppers are a convenience editor over
    # these keys; anything else can be set as raw JSON.
    call_defaults: dict[str, Any] = Field(default_factory=dict)
    # Keep one MCP session open per server and reuse it (no connect +
    # initialize handshake per tool call). A broken session is reopened
    # automatically; turn off for a server that misbehaves with long sessions.
    persistent_session: bool = True
    # Long-running generation (ComfyUI, Stable Audio): a persona tool call on
    # this server runs as a background tool job. The chat request waits up to
    # media.tool_inline_wait_seconds, then hands the model a job id it checks
    # with tool_job_status — so a client's own request timeout (AnythingLLM
    # ~120 s) never kills a 10-minute generation. Off = a normal call.
    long_running: bool = False
    # v0.181.249: put the server's MCP `instructions` (its own notes on how to use
    # its tools: Media_Gen says queue, report the job id, check once, never loop)
    # into the system prompt of a chat whose tools include this server's
    # (server_notes.py). Off = the model sees only the tool descriptions.
    pass_instructions: bool = False


class ToolSyncConfig(BaseModel):
    periodic_seconds: int = 300


class LoggingConfig(BaseModel):
    level: str = "INFO"


class SemanticCacheConfig(BaseModel):
    """Semantic response cache (quality spec Phase 3). OFF by default; the
    embedding source is a config setting like an mcp_servers entry (name-less:
    one embedder), never hardcoded — nomic-embed-text on TrueNAS today, a
    different model on a different host tomorrow. All fields GUI-editable and
    live (Guardrails tab card), per the MCP-pacing precedent."""
    enabled: bool = False
    embed_url: str = ""               # Ollama-compatible /api/embed endpoint, e.g. http://truenas:11434
    embed_model: str = ""             # e.g. nomic-embed-text
    embed_api_key: Optional[str] = None
    # Cosine similarity a stored answer must clear to count as a hit. 0.92 is
    # deliberately conservative — a wrong cached answer costs more trust than
    # a cache miss costs latency.
    min_similarity: float = 0.92
    default_ttl_seconds: int = 7 * 24 * 3600
    # Per-category TTL policy (persona benchmark_category). 0 = bypass the
    # cache entirely for that category. agentic/tool_calling default to 0 —
    # freshness and side effects matter more than latency there — and personas
    # with MCP tools attached bypass regardless of category.
    category_ttls: dict[str, int] = Field(default_factory=lambda: {
        "agentic": 0,
        "tool_calling": 0,
        "coding": 7 * 24 * 3600,
        "general_chat": 3 * 24 * 3600,
        "reasoning": 3 * 24 * 3600,
    })
    max_entries: int = 2000


class MCPAggregatorConfig(BaseModel):
    """Foundry-MCP: re-expose Foundry's own connected MCP tools as a single
    Streamable-HTTP MCP server that an MCP client (AnythingLLM, etc.) can point
    at. Off by default. The client owns the tool loop — this just hands it the
    tool manifest and executes calls through Foundry's existing MCP client, so a
    client with no server-side tools gains all of Foundry's, alongside its own.
    """
    enabled: bool = False
    # Shared secret the client must send. Empty = no auth (trusted LAN only).
    token: Optional[str] = None
    token_header: str = "X-API-KEY"
    # Base path of the all-tools endpoint; profiles are served at {base}/p/{name}.
    # The endpoints live on Foundry's own server port (path-based) — there is no
    # separate port to open.
    base_path: str = "/mcp"
    # Externally reachable base URL of THIS Foundry (e.g. http://192.168.1.50:8080
    # or https://foundry.mydomain) used only to render copy-paste client configs.
    # Empty = fall back to the configured server host:port.
    advertise_url: Optional[str] = None
    # Named tool subsets ("MCP personas"): profile name -> list of MCP server
    # names to expose on that endpoint. The base path always exposes them all.
    profiles: dict[str, list[str]] = Field(default_factory=dict)
    # Serve {base}/persona/<persona-name>: exactly the MCP tools attached to
    # that persona (whole servers or scoped per-tool grants), resolved live on
    # every call. Lets an external client (AnythingLLM) load a persona's small
    # tool set instead of every tool Foundry knows — context stays low.
    persona_endpoints: bool = True
    # v0.181.279: also serve the legacy HTTP+SSE transport at {endpoint}/sse (Cline's
    # "type": "sse", older clients) beside streamable HTTP, for the base, profile and media
    # endpoints (a persona endpoint is streamable HTTP only). Needs a restart.
    legacy_sse: bool = True
    # Keep-alive for long tool calls (media generation). 0 = off: single JSON
    # reply (default). >0 = the endpoints run in SSE-streaming mode and emit an
    # MCP progress notification every N seconds while a tool runs, so the client
    # sees "still working…" and the held-open connection never idles out. Needs
    # a client that sends a progressToken and accepts SSE responses.
    progress_heartbeat_seconds: int = 0
    # Poll guard: how many identical (same tool + same args) calls within a
    # ~2-minute window before the aggregator STOPS executing them and returns a
    # "stop polling" message instead. Defends against a client agent (e.g.
    # AnythingLLM) tight-polling a status tool to its own tool-call limit while a
    # job is still running. Counted per client and MCP session, and only for calls
    # that ask how a job is getting on. 0 = off.
    poll_guard_threshold: int = 4
    # v0.181.338 (plan 10.4): while users are on, the MCP servers a key given to a user who is
    # not an admin never sees on /mcp (the router's own data); matched without case.
    user_hidden_servers: list[str] = Field(default_factory=lambda: ["SQLite", "memory"])


class AgentConfig(BaseModel):
    """An external AGENT Foundry can route to (Hermes Agent by Nous Research,
    via its OpenAI-compatible API server — `API_SERVER_ENABLED=true`, port
    8642). An agent is not a model: it runs its own multi-step loop with its
    own tools, skills and memory, so Foundry treats it two ways:

      * as a TOOL (`expose_as_tool`): `<name>_run` / `<name>_status` /
        `<name>_stop` appear under the MCP server "agent-<name>" — grant them
        to a persona like any MCP server, or load them from the aggregator
        (Cline / AnythingLLM) to delegate a long task;
      * as a BACKEND: a persona whose "served by agent" field names this agent
        forwards the whole conversation to it and streams the answer back, with
        the agent's tool progress shown as thinking.

    Agents are never picked by automatic model ranking."""
    name: str
    kind: Literal["hermes"] = "hermes"
    url: str = "http://localhost:8642"
    # Bearer token = the agent's API_SERVER_KEY. Empty = no auth.
    api_key: Optional[str] = None
    enabled: bool = True
    # Model name sent to the agent (Hermes advertises its profile name, e.g.
    # "hermes-agent"); empty = whatever /v1/models lists first.
    model: str = ""
    # Budget for one agent task — agents run long (minutes, not seconds).
    timeout_seconds: int = 1800
    # Offer <name>_run/_status/_stop as tools (MCP server "agent-<name>").
    expose_as_tool: bool = True
    # How long <name>_run blocks for the answer before handing back a run_id
    # the caller polls with <name>_status (keeps MCP clients from timing out).
    tool_wait_seconds: int = 600
    # Loop protection: the API key THIS agent uses when it calls Foundry as its
    # own model provider / MCP server. Requests carrying it are marked
    # agent-originated: they can never be routed back into an agent (no
    # agent-backed personas, no agent tools) — an agent can't call itself.
    caller_token: Optional[str] = None
    # Keep one agent session per client conversation (X-Hermes-Session-Id), so
    # the agent keeps its own memory of earlier turns. Off = stateless: the
    # full history is sent on every turn.
    session_continuity: bool = True


class TurnAssistConfig(BaseModel):
    """Global turn-assist settings (docs/TURN_ASSIST.md), editable live in
    Routing -> Guardrails -> Turn assist. Precedence per request: built-in
    defaults < `defaults` here < the persona's `assist` JSON."""
    # Any ASSIST_DEFAULTS key (thresholds, prompts, packet sizes, ...).
    defaults: dict = Field(default_factory=dict)
    # Pre-judge tables. Empty = the built-in rules. Each block rule:
    # {pattern, rule, advice, enabled}; each fix rule:
    # {pattern, replacement, desc, enabled}.
    block_rules: list[dict] = Field(default_factory=list)
    fix_rules: list[dict] = Field(default_factory=list)
    # Regexes that mark a tool RESULT as failed. Empty = built-in markers.
    error_patterns: list[str] = Field(default_factory=list)


class DataRetentionConfig(BaseModel):
    """Days to keep rows per log table (0 / absent = keep forever). Pruned
    on startup and every `prune_interval_minutes`. perf_samples and server_samples keep
    their own retention (perf.retention_days)."""
    days: dict[str, int] = Field(default_factory=lambda: {
        "interventions": 180,      # fine-tuning material — keep longer
        "assist_turns": 90,
    })
    prune_interval_minutes: int = 60
    # v0.181.282 disk space (storage.py, Logs -> Storage). Pruning frees pages
    # inside each database; these give them back to the disk.
    auto_shrink: bool = True               # after each prune, when enough is free
    shrink_min_mb: int = Field(default=512, ge=0, le=1_000_000)
    shrink_min_pct: int = Field(default=10, ge=0, le=100)
    # the hour (router's clock; this one and the next) a database still in vacuum
    # mode none may get its one-time full rewrite automatically; -1 = only on request
    shrink_full_hour: int = Field(default=4, ge=-1, le=23)
    shrink_full_main: bool = False         # include the router's own database (requests wait)
    warn_free_gb: int = Field(default=20, ge=0, le=100_000)
    warn_used_pct: int = Field(default=90, ge=0, le=100)
    # v0.181.297 (training_vault.py): retention deletes a row (log tables, control-center
    # transcripts, media jobs, capture records and their text) only once its copy is
    # verified on the training archive. No archive set, or not reachable: nothing is
    # deleted and an alert is raised. On = prune anyway without a copy (not recommended).
    prune_without_archive: bool = False


class HistoryConfig(BaseModel):
    """v0.181.428, Logs -> Data (history.py): the facts about every call, kept in a file of their own."""
    enabled: bool = True
    # single calls older than this go, their sums per day stay; 0 = all are kept
    keep_days: int = Field(default=0, ge=0, le=36_500)

    @field_validator("keep_days")
    @classmethod
    def _enough(cls, v: int) -> int:
        if 0 < v < 30:
            raise ValueError("keep_days: 0 (keep all) or at least 30")
        return v


class StorageConfig(BaseModel):
    """v0.181.411, Logs -> Storage (disks.py): every machine's disk, and an alert before one is full.
    It looks and warns; what can remove something is off as delivered. A machine is named as the page names it: router,
    router:docker, pc:<host>, slot:<project>:<slot>, archive. An item: <machine>|<its key>."""
    alerts: bool = True
    # full in fewer days than this at its present pace = an alert; 0 = none
    forecast_alert_days: int = Field(default=14, ge=0, le=365)
    # an alert below so many GB free; the router's own stays data_retention.warn_free_gb. 0 = none
    free_limit_default_gb: float = Field(default=20, ge=0, le=1_000_000, allow_inf_nan=False)
    free_limit_gb: dict[str, float] = Field(default_factory=dict, max_length=200)
    # an alert when one thing takes more than this
    item_limits_gb: dict[str, float] = Field(default_factory=dict, max_length=400)
    # v0.181.414: the script on the router's machine removes the pictures that Meridian's sessions
    # left in its /tmp and that are older than so many days (install/router-storage.sh)
    clean_meridian_images: bool = False
    meridian_images_days: int = Field(default=2, ge=1, le=365)

    @model_validator(mode="after")
    def _sane(self):
        for d in (self.free_limit_gb, self.item_limits_gb):
            for k, v in d.items():
                if not k or len(k) > 240 or not k.isprintable():
                    raise ValueError("a limit needs the name of a machine or an item")
                if not 0 <= v <= 1_000_000:              # (also refuses "not a number")
                    raise ValueError(f"the limit of {k} must be a number of GB from 0 to 1000000")
        return self


class BackupsConfig(BaseModel):
    """v0.181.434, Logs -> Data (nightly.py): an encrypted backup of the router every night, in a folder or on a
    share. Off as delivered, and the target is empty. Its password and the share's are in the secret store."""
    enabled: bool = False
    target_type: Literal["folder", "smb"] = "folder"
    target_dir: str = Field(default="", max_length=500)
    smb_server: str = Field(default="", max_length=300)
    smb_share: str = Field(default="", max_length=300)
    smb_path: str = Field(default="", max_length=300)
    smb_user: str = Field(default="", max_length=300)
    at_hour: int = Field(default=3, ge=0, le=23)           # the router's clock; a missed night is made up later
    # the newest backup of so many days, weeks and months is kept, older ones go after a new good one
    keep_days: int = Field(default=7, ge=1, le=90)
    keep_weeks: int = Field(default=4, ge=0, le=104)
    keep_months: int = Field(default=6, ge=0, le=120)
    coordinator: bool = True               # the coordinator's database of each PC too (only while `enabled`)
    check_days: int = Field(default=30, ge=0, le=365)      # the newest one is opened and checked; 0 = never
    alert_days: int = Field(default=3, ge=1, le=60)        # an alert when the newest good one is older

    @field_validator("target_dir", "smb_server", "smb_share", "smb_path", "smb_user")
    @classmethod
    def _plain(cls, v: str) -> str:
        v = v.strip()
        if not v.isprintable() or "${" in v:
            raise ValueError("a plain name or path, without ${...}")
        return v

    @field_validator("target_dir")
    @classmethod
    def _whole(cls, v: str) -> str:
        if v and not (v.startswith("/") or re.match(r"[A-Za-z]:[\\/]|\\\\", v)):
            raise ValueError("target_dir: a full path, e.g. /backups")
        return v


class ClientConfig(BaseModel):
    """One API client (Kilo, Cline, OpenWebUI, a script) with its own key.
    See client_auth.py for what each scope reaches."""
    name: str
    key: Optional[str] = None          # use a ${VAR} reference in config.yaml
    # Keys made in the web UI (Access -> Clients & Keys) are stored only as a
    # SHA-256 hash: config.yaml, its version history and export bundles never
    # hold the key itself. key_hint is the first/last characters, for display.
    key_hash: Optional[str] = None
    key_hint: Optional[str] = None
    scopes: list[Literal["inference", "media", "admin", "orchestration", "telemetry",
                         "operator", "secrets", "owner"]] = Field(default_factory=lambda: ["inference"])
    # Optional: only these coordinator projects (control center, telemetry,
    # operator actions). Empty = every project. For the `secrets` scope empty
    # means the `shared` group only (secrets_api.py).
    projects: list[str] = Field(default_factory=list)
    # `secrets` scope only: only these secret names (empty = every secret of its
    # groups) and only these Studio slots (empty = any slot of its projects).
    secret_names: list[str] = Field(default_factory=list)
    slots: list[str] = Field(default_factory=list)
    # Optional: only these personas are visible/usable for this client.
    personas: list[str] = Field(default_factory=list)
    enabled: bool = True
    # v0.181.118: this client's place in a backend queue (queue_class.py): A interactive,
    # B required, C optional, D background. None = queue.default_class. A coordinator
    # purpose or a persona's own class wins over it.
    queue_class: Optional[Literal["A", "B", "C", "D"]] = None
    # Show which model and backend answered: a "— via <model> @ <backend>" line
    # under each answer, and the route line in a buffered reply's reasoning.
    # For clients that hide reasoning (AnythingLLM's agent view, Open WebUI).
    route_footer: bool = False
    # v0.181.279: audio/video players (<audio>/<video> HTML) under media links for THIS
    # client: None = media.audio_html / video_html, True = always, False = links only.
    # Open WebUI renders them; AnythingLLM shows HTML only with its renderHTML option.
    media_players: Optional[bool] = None
    # v0.142.0: which persona MCP tools ride along when THIS client sends its
    # own tools: None = follow the persona, "off", "all", "dedupe" (skip ones
    # duplicating the client's own), or a list of MCP server/tool names (only
    # within the persona's grants). See tool_policy.
    mcp_with_client_tools: Optional[Union[str, list]] = None
    note: str = ""                     # free text: what/where this client is
    created: Optional[str] = None      # ISO time the key was made / last rotated
    # v0.181.316: the user who owns this key (owners.py); empty = the first admin
    owner: str = ""


class SecretsConfig(BaseModel):
    """The central secret store (secret_store.py, Access → Secrets). Values never
    live here: only how they may travel."""
    # Serve secret traffic (pulls, value writes, unlock) over plain HTTP too.
    # Off = HTTPS only (needs https_enabled, or trusted_proxies with public_url).
    allow_http: bool = True
    # A second, HTTPS-only listener with a self-signed certificate the router
    # makes (<data>/tls/); its SHA-256 fingerprint is shown on Access → Secrets and
    # pinned by slot-secrets. Restart the router after changing these.
    https_enabled: bool = False
    https_port: int = Field(default=11436, ge=1, le=65535)
    # Days of pull log kept (0 = forever).
    pull_log_days: int = Field(default=180, ge=0, le=3650)
    # The reverse proxy in front of the router (proxy_trust.py): only from these addresses do
    # X-Forwarded-Proto and X-Forwarded-For count. Empty = nobody.
    trusted_proxies: list[str] = Field(default_factory=list)
    # The https address browsers reach the router at through that proxy; used only while one is
    # trusted. A machine set up on it checks that name's certificate the normal way.
    public_url: str = ""
    # Raise a control-center alert when a key is given the secrets scope and on
    # a key's first pull (always on while the web UI is unprotected).
    alert_on_new_access: bool = True

    @field_validator("trusted_proxies", "public_url", mode="before")
    @classmethod
    def _proxy(cls, v, info):
        """A value the settings page would refuse (a hand edit) is left out, never a reason not
        to start."""
        import logging as _logging
        from . import proxy_trust as P
        warn = _logging.getLogger("foundry.config").warning
        if info.field_name == "public_url":
            try:
                return P.parse_public_url(v)
            except ValueError as e:
                warn("secrets.public_url left out: %s", e)
                return ""
        out = []
        for x in [v] if isinstance(v, str) else v if isinstance(v, list) else []:
            try:
                out += [p for p in P.parse_proxies(str(x)) if p not in out]
            except ValueError as e:
                warn("secrets.trusted_proxies: left out: %s", e)
        return out[:P.MAX_PROXIES]


class MachinesConfig(BaseModel):
    """Access → Machines (machines.py): enrollment of slot hosts and other machines."""
    # Public ssh keys of the workstation(s) that drive Studio slots: each slot installer adds them
    # to its `studio` user, so Foundry's ssh reaches the slot. Public keys only.
    slot_ssh_keys: list[str] = Field(default_factory=list)
    # How long a one-time enrollment code works.
    code_minutes: int = Field(default=30, ge=5, le=1440)
    # v0.181.375 (D73): a user's workstation gets its own key on the slots of that user's projects,
    # held to Foundry's slot commands (slot_access.py). Off: only admins' workstations reach slots.
    user_slot_keys: bool = False


# never a mirror host: LAN and wildcard-DNS names (install/git-server.sh md_ok has the same list)
MIRROR_BLOCKED = ("lan", "local", "localhost", "internal", "home.arpa", "nip.io", "sslip.io",
                  "localtest.me", "lvh.me", "traefik.me", "xip.io", "localdomain", "home", "corp",
                  "test")
# v0.181.339 (gap audit item 31): names below which anyone can register or host a name (the
# public suffix list's common multi-label entries); a mirror host must be a name below them
SHARED_SUFFIXES = (
    "github.io", "gitlab.io", "codeberg.page", "pages.dev", "workers.dev", "netlify.app",
    "vercel.app", "herokuapp.com", "fly.dev", "onrender.com", "web.app", "firebaseapp.com",
    "appspot.com", "blogspot.com", "azurewebsites.net", "cloudfront.net", "amazonaws.com",
    "s3.amazonaws.com", "duckdns.org", "ngrok.io", "ngrok-free.app", "trycloudflare.com",
    "repl.co", "glitch.me", "surge.sh", "now.sh", "dyndns.org", "no-ip.org", "ddns.net")
_SECOND_LEVEL = ("co", "com", "net", "org", "gov", "edu", "ac", "or", "ne", "go", "gob", "mil",
                 "nic", "ltd", "plc", "sch", "nhs", "police", "biz", "info", "nom", "gen", "firm")


def public_suffix_only(h: str) -> bool:
    """`h` is itself a public suffix: a shared hosting suffix (github.io), or a country's
    second level (co.uk, com.au, org.nz: a known second-level label over a two-letter country
    code)."""
    h = str(h or "").strip().lower().rstrip(".")
    if h.startswith("*."):
        h = h[2:]
    if h in SHARED_SUFFIXES:
        return True
    parts = h.split(".")
    return len(parts) == 2 and len(parts[1]) == 2 and parts[0] in _SECOND_LEVEL


class GitServersConfig(BaseModel):
    """Access → Git servers (git_servers.py, v0.181.332; plan 12.3): when a LAN git server's
    alert is raised."""
    # its last backup older than this (or failed, or none since it enrolled)
    backup_alert_hours: int = Field(default=36, ge=6, le=720)
    # no status report for this long
    offline_alert_hours: int = Field(default=6, ge=1, le=720)
    # v0.181.333 (git_repos.py, D34, D37): a mirror this far behind raises its alert
    mirror_lag_hours: int = Field(default=24, ge=1, le=720)
    # the hosts a mirror's other end may be on (a name or a parent domain); never the LAN
    mirror_hosts: list[str] = Field(default_factory=lambda: ["github.com", "codeberg.org",
                                                             "gitlab.com"], max_length=20)
    # v0.181.339 (gap audit item 31): how often the git server syncs a mirror. A push mirror
    # also pushes on every change (this is its backstop); a pull mirror copies on this clock.
    # A change reaches the pull mirrors Foundry watches at once; push mirrors made from then on.
    push_mirror_hours: int = Field(default=8, ge=1, le=168)
    pull_mirror_minutes: int = Field(default=10, ge=10, le=10080)

    @field_validator("mirror_hosts")
    @classmethod
    def _hosts(cls, v):
        import re as _re
        out = []
        for h in v:
            h = str(h).strip().lower()
            if not _re.fullmatch(r"(?=.{1,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+"
                                 r"([a-z]{2,63}|xn--[a-z0-9-]{1,59})", h) or \
                    any(h == b or h.endswith("." + b) for b in MIRROR_BLOCKED[:11]):
                raise ValueError(f"{h!r} is not a public host name")
            if public_suffix_only(h) or \
                    any(h == b or h.endswith("." + b) for b in MIRROR_BLOCKED[11:]):
                # v0.181.339: "co.uk" or "github.io" would let every name below it in, and the
                # installer already refused .home/.corp/.test/.localdomain. Left out (never a
                # refusal here, so a config saved before still loads); the settings save refuses
                # it (git_servers.set_settings).
                import logging as _logging
                _logging.getLogger("foundry.config").warning(
                    "git_servers.mirror_hosts: %s left out (a public suffix or a LAN name)", h)
                continue
            if h not in out:
                out.append(h)
        return out


class AgentGroup(BaseModel):
    """A named list of backends that agents are counted in (agent_leases.py; plan 8.3)."""
    name: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,40}$")
    backends: list[str] = Field(default_factory=list)
    label: str = ""


class AgentAssignment(BaseModel):
    """A project's implementer agents in one group: `count`, or `low_count` while the group's
    account usage is at or over `low_over_pct` percent. v0.181.320 (plan 4.6, 10.5): a row is
    for a project or for a user (all of that user's projects together); a project uses its
    own row in a group first, then its owner's."""
    project: str = Field(default="", pattern=r"^(?:[A-Za-z0-9_.-]{1,80})?$")
    user: str = Field(default="", pattern=r"^(?:[a-z][a-z0-9_.-]{1,31})?$")
    group: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,40}$")
    count: int = Field(default=1, ge=0, le=64)
    low_count: Optional[int] = Field(default=None, ge=0, le=64)
    low_over_pct: Optional[float] = Field(default=None, ge=1, le=100)
    # v0.181.325 (D29): a row the project's owner made on My account: a share inside their own
    # user row, counted only while that owner has a row in the group (never a grant of its own)
    share: bool = False
    by: str = Field(default="", pattern=r"^(?:[a-z][a-z0-9_.-]{1,31})?$")   # who made the share
    # v0.181.426 (user_access.py): what a user's row gives. A row in a connection's own group
    # ("conn.<account>") names the connection. No model = every model of it
    connection: str = Field(default="", max_length=200)
    models: list[str] = Field(default_factory=list, max_length=500)
    max_calls_day: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    max_tokens_day: Optional[int] = Field(default=None, ge=0, le=100_000_000_000)
    max_usd_day: Optional[float] = Field(default=None, ge=0, le=1_000_000)
    max_usd_month: Optional[float] = Field(default=None, ge=0, le=1_000_000)

    @model_validator(mode="after")
    def _low_pair(self):
        if bool(self.project) == bool(self.user):
            raise ValueError("an assignment is for a project or for a user (one of them)")
        if not self.user and (self.connection or self.models or any(getattr(self, k) is not None for k in (
                "max_calls_day", "max_tokens_day", "max_usd_day", "max_usd_month"))):
            raise ValueError("models and limits are for a user's row")
        if self.group.startswith("conn.") and not (self.user and self.connection):
            raise ValueError("a connection's own group is for a user's row that names the connection")
        if self.share and (not self.project or not self.by):
            raise ValueError("a share is a project's row and names who made it")
        if (self.low_count is None) != (self.low_over_pct is None):
            raise ValueError("give the lower count and its usage percent together")
        if self.low_count is not None and self.low_count > self.count:
            raise ValueError("the lower count must not be above the count")
        return self


class AgentLeasesConfig(BaseModel):
    """Access → Agent assignments (agent_leases.py, Roblox game factory plan 8.3, v0.181.309).
    `enforce` off (the default): every lease is granted and recorded, and coordinators keep their
    own local caps. On: a project gets only the agents its assignments give it."""
    enforce: bool = False
    # a lease nobody renews for this long ends by itself (a coordinator that went away)
    lease_seconds: int = Field(default=900, ge=60, le=86400)
    groups: list[AgentGroup] = Field(default_factory=list)

    @field_validator("groups")
    @classmethod
    def _made_by_hand(cls, v):
        if any(g.name.startswith("conn.") for g in v):
            raise ValueError("a group's name does not start with conn. (those are the connections' own)")
        return v

    assignments: list[AgentAssignment] = Field(default_factory=list)


class SpecRow(BaseModel):
    """One machine kind's recommended minimum (machine_specs.py, Roblox game factory plan 9.4).
    Below a min_ value is a red warning, below a rec_ value a yellow note; 0 = not checked."""
    min_cores: int = Field(default=0, ge=0, le=512)
    rec_cores: int = Field(default=0, ge=0, le=512)
    min_ram_gb: int = Field(default=0, ge=0, le=4096)
    rec_ram_gb: int = Field(default=0, ge=0, le=4096)
    min_disk_gb: int = Field(default=0, ge=0, le=100000)
    rec_disk_gb: int = Field(default=0, ge=0, le=100000)
    rec_vram_gb: int = Field(default=0, ge=0, le=512)

    @model_validator(mode="after")
    def _rec_not_below_min(self):
        for k in ("cores", "ram_gb", "disk_gb"):
            lo, hi = getattr(self, "min_" + k), getattr(self, "rec_" + k)
            if lo and hi and hi < lo:
                raise ValueError(f"rec_{k} must not be below min_{k}")
        return self


# the plan's table (9.4); a saved row holds only what differs, and is read over these
SPEC_ROW_DEFAULTS = {
    "windows_workstation": dict(min_cores=6, rec_cores=8, min_ram_gb=16, rec_ram_gb=32,
                                min_disk_gb=100, rec_disk_gb=150, rec_vram_gb=8),
    "linux_workstation": dict(min_cores=4, rec_cores=8, min_ram_gb=16, rec_ram_gb=32,
                              min_disk_gb=80, rec_disk_gb=150),
    # per slot (16 GB fits Studio and a solo playtest; 20 GB two-player playtests)
    "slot": dict(min_cores=6, rec_cores=6, min_ram_gb=16, rec_ram_gb=20, min_disk_gb=160,
                 rec_disk_gb=160),
    # what a slot host needs on top of its slots (checked on the host itself, not inside a
    # slot's container)
    "slot_host_extra": dict(min_cores=2, rec_cores=2, min_ram_gb=4, rec_ram_gb=4,
                            min_disk_gb=20, rec_disk_gb=20),
}


class MachineSpecsConfig(BaseModel):
    """Fleet → Setup → Recommended specs (machine_specs.py, v0.181.312): what the workstation
    installer, the Setup wizard, `foundry-client status` and the slot installer check a machine
    against. They warn; they never block on their own."""
    windows_workstation: SpecRow = Field(
        default_factory=lambda: SpecRow(**SPEC_ROW_DEFAULTS["windows_workstation"]))
    linux_workstation: SpecRow = Field(
        default_factory=lambda: SpecRow(**SPEC_ROW_DEFAULTS["linux_workstation"]))
    slot: SpecRow = Field(default_factory=lambda: SpecRow(**SPEC_ROW_DEFAULTS["slot"]))
    slot_host_extra: SpecRow = Field(
        default_factory=lambda: SpecRow(**SPEC_ROW_DEFAULTS["slot_host_extra"]))
    # the round trip to the router above this is a yellow note (0 = not checked)
    max_rtt_ms: int = Field(default=5, ge=0, le=10000)
    # a network link slower than this (when the OS reports it) is a yellow note (0 = not checked)
    rec_link_mbps: int = Field(default=1000, ge=0, le=400000)

    @model_validator(mode="before")
    @classmethod
    def _rows_over_defaults(cls, data):
        """A row saved in part keeps the defaults for its other values (not 0 = not checked)."""
        if not isinstance(data, dict):
            return data
        out = dict(data)
        for k, base in SPEC_ROW_DEFAULTS.items():
            v = out.get(k)
            if isinstance(v, dict):
                row = {**base, **v}
                # one side of a pair given: the default other side follows it, so a saved
                # min_ram_gb above today's (or a future) default rec_ram_gb never fails to load
                for a in ("cores", "ram_gb", "disk_gb"):
                    lo, hi = "min_" + a, "rec_" + a
                    try:
                        if lo in v and hi not in v and row[hi] and row[lo] > row[hi]:
                            row[hi] = row[lo]
                        elif hi in v and lo not in v and row[hi] and row[lo] > row[hi]:
                            row[lo] = row[hi]
                    except TypeError:
                        pass              # a wrong type: the field's own check says so
                out[k] = row
        return out


class ReleasesConfig(BaseModel):
    """Fleet → Setup → Releases (release_source.py, phase 8 R1, v0.181.357): where Foundry-Router's
    own code and releases come from. The model accepts every value a later release may save (so a
    rollback still loads); release_source.validate checks shapes at save, and a mode this release
    cannot save never takes effect (release_source.mode)."""
    release_source: Literal["github", "local", "both"] = "github"
    release_order: Literal["github", "local"] = "github"
    release_github_repo: str = "Vipast82/foundry-router"
    release_local_url: str = ""
    release_local_repo: str = ""
    release_local_fingerprint: str = ""
    # v0.181.359 (R3, release_copy.py): copy GitHub's newest release and the router's own to the
    # local source's git server every hour. Not a source setting.
    release_copy_auto: bool = False


class UpdatesConfig(BaseModel):
    """v0.181.404 (self_update.py, Overview -> Update): newer releases of this router."""
    # ask GitHub every check_hours which release is the newest. Nothing about this router is sent.
    check: bool = True
    check_hours: int = Field(default=6, ge=1, le=168)
    # install a newer signed release without a click, in a gap within two hours of auto_at (the
    # router's own clock). Only the owner can switch it on or move its time.
    auto: bool = False
    auto_at: str = Field(default="04:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


class SetupConfig(BaseModel):
    """The first-run wizard (/ui/setup). A config.yaml made from the example on a fresh
    install gets `completed: false`, so the web UI opens the wizard until it is finished
    or skipped. A config without this section (every install before v0.161.0) counts as
    set up."""
    completed: bool = True


class ClientAuthConfig(BaseModel):
    # optional: keyless requests pass as "anonymous" (wrong keys are refused);
    # required: inference/media need a valid client key.
    mode: Literal["optional", "required"] = "optional"
    # Also require an admin-scoped key for the web UI and /admin API.
    protect_admin: bool = False
    # A key that matches no client: refuse (default; a typo must not become
    # "anonymous"), or, in optional mode only, let it through as anonymous
    # while keys are rolled out (clients such as Cline's OpenAI-compatible
    # provider always send whatever is in their API-key field).
    unknown_keys: Literal["refuse", "anonymous"] = "refuse"
    # v0.142.0: mcp_with_client_tools for requests WITHOUT a known key
    # (untracked clients). Same values as ClientConfig.mcp_with_client_tools.
    keyless_mcp_with_client_tools: Optional[Union[str, list]] = None


class UsersAuthConfig(BaseModel):
    """Users and signing in (users.py, Access → Users; plan 10.2, v0.181.315). Off by default:
    the pages keep using an admin key and nothing changes."""
    # Turn signing in on: /admin needs a session or an admin-scoped key, pages show /ui/login.
    enabled: bool = False
    # Take passwords over plain HTTP too (off: sign-in only over HTTPS, D12).
    allow_http_login: bool = False
    # How long a session lasts.
    session_hours: float = Field(default=12, ge=0.25, le=24 * 30)
    # Only these client addresses reach the router while users are on (D13); empty = the
    # private ranges and loopback.
    allowlist_enabled: bool = True
    allowlist: list[str] = Field(default_factory=list)
    # v0.181.338 (gap audit item 29): while users are on, answer only requests whose Host
    # header is an address, localhost, this machine's name, a name in the HTTPS certificate or
    # one of host_names (a leading "*." matches any sub-name), against password tries through
    # DNS rebinding. Off by default.
    host_check: bool = False
    host_names: list[str] = Field(default_factory=list)
    # v0.181.371: what a call WITHOUT a key may do while users are on. It has no owner, so no
    # user's limits hold for it: it may use only these personas (empty: none, it is refused),
    # never a backend in an agent assignment group, and pictures, speech and video only when
    # keyless_media is on. Users off: client_auth.mode decides, as before.
    keyless_personas: list[str] = Field(default_factory=list)
    keyless_media: bool = False


class MediaConfig(BaseModel):
    """Image generation/editing jobs (media.py). Jobs run on ONE backend and
    only on the models listed here — never on another model or provider."""
    enabled: bool = True
    # Backend name from backend_pool; "" = the CLIProxyAPI backend (flavor
    # cliproxyapi). A backend billed per call (OpenAI/OpenRouter API key) is
    # refused unless allow_paid_api is set.
    backend: str = ""
    allow_paid_api: bool = False
    models: list[str] = Field(default_factory=lambda: [
        "gpt-image-2.5-sunburst", "gpt-image-2.5-flare", "gpt-image-2.5", "gpt-image-2"])
    default_model: str = "gpt-image-2.5-sunburst"     # "final"
    draft_model: str = "gpt-image-2.5-flare"          # "draft"
    # Image budget, separate from chat: jobs that reached the backend count.
    max_concurrent: int = 1
    max_queued: int = 8
    jobs_per_5h: int = 20             # 0 = no cap
    jobs_per_day: int = 60
    client_jobs_per_day: int = 0      # per client key; 0 = no cap
    max_images_per_job: int = 4
    job_timeout_seconds: int = 600
    # Retries only when the request provably did not start an image (connect
    # failure, 502/503 from the proxy). A timeout is never resubmitted.
    max_attempts: int = 2
    # The same request (client, model, prompt, settings, input images) within
    # this window returns the existing job instead of generating again.
    dedupe_minutes: int = 30
    max_input_mb: float = 20.0
    retention_days: int = 30          # artifacts and job rows
    # Serve generate_image / edit_image / image_job_status at {mcp base}/media
    # (needs mcp_aggregator.enabled). Never added to the other MCP endpoints.
    mcp_tools: bool = True
    # -- images / audio produced by persona MCP tools (tool_media.py) --------
    # Save them in this store and show them in the chat reply through a
    # signed, expiring link (/media/a/<token>) a browser can load without a key.
    tool_outputs: bool = True
    tool_output_max_mb: float = 100.0      # per file; bigger is not stored
    tool_output_max_total_gb: float = 5.0  # all tool files; oldest pruned past it
    # Fetch media URLs found in a tool's text reply (kokoro/stable-audio return
    # http://<their host>/file.wav). Only from the MCP server's own host plus
    # these extra hosts — never an arbitrary host a model or page wrote.
    tool_fetch_urls: bool = True
    tool_fetch_hosts: list[str] = Field(default_factory=list)
    # A file its server sends with "Cache-Control: no-store" is one the server says
    # must not be kept anywhere else (Media_Gen: every file of a private library).
    # Off (the default, Victor 2026-11-14): such a file is never copied here and gets
    # no signed link; the chat gets the tool server's own link. On: it is treated
    # like any other file.
    tool_fetch_no_store: bool = False
    public_link_ttl_hours: int = 168       # signed link lifetime (7 days)
    # Base URL the chat user's browser reaches Foundry on (e.g. behind a
    # reverse proxy). "" = from the request's Host / X-Forwarded-* headers.
    public_base_url: str = ""
    # Also add <audio controls> after the audio link (only for clients that
    # render that HTML; the markdown link is always there).
    audio_html: bool = False
    # The same for a video: <video controls> after its link (v0.181.136).
    video_html: bool = False
    # Long-running tools (mcp_servers[].long_running): how long a chat request
    # waits before handing the model a job id instead.
    tool_inline_wait_seconds: int = 90
    # -- servers that queue their work (v0.181.136) ---------------------------
    # Media_Gen answers every generate tool at once with "job_id: <id>" and makes
    # the file later; the result is read with this tool. In a chat Foundry waits
    # for the job itself, up to job_wait_seconds, so the picture or video is in
    # the same reply. Past that the model is told the job is still running.
    # "" or 0 = never wait (the model reports the job id, as before). 90 stays
    # under AnythingLLM's ~120 s cut-off; Open WebUI allows about 300.
    job_check_tool: str = "media_check_job"
    job_wait_seconds: int = 90
    # v0.181.258: how often the job is checked while waiting (media-gen asks for at
    # most every 10-15 s; it was every 3 s). Media_Gen 5.29's check tool takes
    # wait_seconds and waits on the server: then each check waits up to 15 s there
    # instead, and this gap is only used when a check comes back early.
    job_check_every_seconds: int = 10
    # v0.181.278: the deepest queue position a chat still waits for. A job queued behind
    # others ("queue position 3": a picture behind a 25-minute 3D model) is reported as
    # queued at once instead of being waited for in vain. 0 = the position is ignored.
    job_wait_max_queue: int = 1
    # v0.181.249: tools whose jobs take longer than any chat can wait (a 3D model
    # 10-25 min, a finished video 20 min and more) are never waited for: the reply
    # says the job is queued and the user asks later. A queued reply whose own
    # estimate ("about 10-25 minutes") starts above job_wait_seconds is not waited
    # for either, listed or not.
    # Media_Gen 5.29's job webhook (mg_hooks.py): POST /hooks/media-gen receives
    # job.done / job.failed for jobs a chat left running and shows a "ready" notice
    # in that conversation's next reply. Point Media_Gen's console Notifications page
    # (or NOTIFY_WEBHOOK_URL) at http(s)://<router>/hooks/media-gen. The shared secret
    # is set on the Media page (write-only, kept in the database, never here);
    # without one, unsigned deliveries are accepted. v1 signatures (no timestamp,
    # so a replayed body passes) only when accept_v1 is on.
    job_webhook: bool = True
    # v0.181.279: OpenAI /v1/videos (facade/video_api.py) runs this server's video tool;
    # "" = no /v1/videos (501). Videos are saved in video_library.
    # v0.181.279: an http(s) picture link in a chat is fetched and passed to a persona that
    # takes image input (public hosts, Foundry's own links, attachments_fetch_hosts only)
    vision_fetch_urls: bool = True
    video_server: str = "Media_Gen"
    video_tool: str = "generate_video"
    video_library: str = "personal"
    # A persona whose MCP tool loading is "Media_Gen core up front" (mcp_tool_mode core)
    # gets only these of a Media_Gen server's tools, at most 15: a small model picks worse
    # from a long list. Empty = the built-in list (tool_finder.CORE_TOOLS). check_media_job
    # is added by the persona's "job tool for small models" switch.
    core_tools: list[str] = Field(default_factory=lambda: [
        "generate_image", "edit_image", "generate_music", "generate_speech", "generate_sfx",
        "generate_video", "generate_3d_model", "preview_3d_model", "rig_3d_model",
        "convert_3d_model", "build_vehicle", "search_library", "media_status",
        "media_check_job"])
    job_webhook_accept_v1: bool = False
    job_no_wait_tools: list[str] = Field(default_factory=lambda: [
        "generate_3d_model", "create_music_video", "create_parody_music_video",
        "create_short_film", "create_explainer_video", "create_tutorial_video",
        "create_presenter_video", "animate_3d_model"])
    # v0.181.259: tools whose replies list files rather than make them (Media_Gen's
    # list_assets, search_library ...). Their links stay links for the model to pass
    # on; nothing is fetched or shown under the reply ("show me the pictures in the
    # game library" copied every picture and 12 MB GLB in the listing).
    no_fetch_tools: list[str] = Field(default_factory=lambda: [
        "list_assets", "search_library", "media_list_jobs", "list_voices", "media_status"])
    # v0.181.269: a note added to a tool's description, by tool name, for every
    # chat model that sees the tool (tool sync, the tool finder, direct mode). The
    # Media_Gen chat test: the chat model sent create_comic without characters in
    # round 10 and the bookshop of round 12, so the comic guessed the cast and made
    # the shop bell a character. {} = no notes.
    # v0.181.272: create_short_film. In round 14 the chat model gave a film the tone
    # "warm and whimsical, wordless, playful" though nobody asked for a silent film;
    # from Media_Gen 5.28.13 such a word makes the film have no spoken lines.
    tool_notes: dict[str, str] = Field(default_factory=lambda: {
        "create_comic": (
            "Always pass characters: every character who speaks or is drawn, each with "
            "a short description of its look (animal or person, colours, clothes), so "
            "every panel draws them the same. A sound such as a bell, a door or a fire "
            "goes in the panel's sfx, never as a speaker."),
        "create_short_film": (
            "Give the tone as a mood only (for example \"warm, playful\"). Never put "
            "\"wordless\", \"silent\", \"no dialogue\" or \"without words\" in the tone, "
            "story or style unless the user asked for a film with no spoken lines: "
            "those words make the film silent."),
    })
    # The "view in 3D" page for a .glb a tool made (/media/a/<token>/view) loads
    # Google's <model-viewer> from here, in the browser of the person chatting.
    # "" = no viewer: the 3D model is a download link only.
    model_viewer_url: str = (
        "https://cdn.jsdelivr.net/npm/@google/model-viewer@3.5.0/dist/model-viewer.min.js")
    # -- chat attachments for media-gen (media_attachments.py, v0.181.117) ----
    # Where attachments are uploaded: "" = the Media_Gen MCP server's URL with /mcp -> /upload
    # (env MEDIA_GEN_UPLOAD_URL wins over both).
    attachments_upload_url: str = ""
    # Hosts whose attachment URLs Foundry fetches and uploads itself (e.g. a chat front end's
    # file store); other public URLs are passed to media-gen as they are. /media/a/ links
    # (Foundry's own store) are always fetched.
    attachments_fetch_hosts: list[str] = Field(default_factory=list)
    # -- fallback (Victor 2026-10-27: "ChatGPT first, Media_Gen fallback") --
    # When gpt-image can't make the image (backend down or removed, timeout,
    # 5xx, its quota or the image budget used up) the job runs on this MCP
    # server's generate_image / edit_image instead. A content refusal (4xx) is
    # never sent elsewhere. "" = no fallback; it also needs the server to be one
    # of Foundry's MCP servers.
    fallback_server: str = "Media_Gen"
    fallback_library: str = "personal"   # Media_Gen library for the fallback images
    # client_id -> library, e.g. the coordinator's media key -> "game" (AU assets)
    fallback_libraries: dict[str, str] = Field(default_factory=dict)
    fallback_timeout_seconds: int = 600
    fallback_poll_seconds: float = 3.0


class CodeCheckRuleConfig(BaseModel):
    """One check on the code a model writes (code_checks.py)."""
    name: str = ""
    languages: list[str] = Field(default_factory=list)   # fenced languages, e.g. ["luau", "lua"]
    kind: str = "command"              # python | json | command | service
    command: str = ""                  # for "command"/"service": e.g. "luau-lsp analyze {file}"
    url: str = ""                      # for "service": e.g. http://code-checks:8099
    timeout_seconds: int = Field(default=20, ge=1, le=600)
    enabled: bool = True


class CodeChecksConfig(BaseModel):
    """Checking the code in a reply before it reaches the client. Off until rules
    are configured; a failing check sends the errors back to the model."""
    enabled: bool = False
    max_fixes: int = Field(default=1, ge=0, le=5)        # tries after a failed check
    # a request a coordinator task owns is checked by that project's gate; leaving
    # it out here avoids checking the same code twice
    skip_gated_tasks: bool = False
    rules: list[CodeCheckRuleConfig] = Field(default_factory=list)


class RecallConfig(BaseModel):
    """Finding the work that passed before and putting it in the prompt
    (recall.py). Uses the semantic cache's embedding endpoint. Off until it is
    switched on and the index is built; a persona opts in with `recall`."""
    enabled: bool = False
    # v0.181.416: "ok" (it ended without an error, nobody checked it) is a choice, not the
    # default. Until then the nightly preparation graded no chat ok, so none was let in.
    tiers: list[str] = Field(default_factory=lambda: ["verified"])
    top_k: int = Field(default=3, ge=1, le=20)           # matches put in the prompt
    # An absolute cutoff is the wrong instrument: what counts as similar depends on the
    # embedding model and on how long the documents are. Measured on this router's own
    # store with nomic-embed-text, a genuine topical match scores 0.54-0.62, and a 0.55
    # cutoff threw correct answers away (v0.181.170). So: a low absolute floor for
    # sanity, and a relative one that keeps only what is nearly as good as the best hit.
    min_similarity: float = Field(default=0.45, ge=0.0, le=1.0)
    relative_floor: float = Field(default=0.90, ge=0.0, le=1.0)
    # Search the words as well as the meaning and fuse the two rankings. Better at
    # RETRIEVAL on this store - 24 requests better against 10 worse, p = 0.024,
    # recall@3 from 64% to 75% - and that is not the same question as whether the
    # work comes out better. Shipped on in v0.181.179 and measured as a regression
    # (no better than having no recall at all), because it went out with the
    # quality filter removed. The filter is back; this stays OFF until a run says
    # the two together beat the embedding alone (v0.181.180).
    hybrid: bool = False
    # v0.181.186: the whole block, not one hit's solution. 4000 is what a
    # 2000 here used to produce in practice, so the default keeps the behaviour
    # the +6.10 benchmark was measured on while the number stops lying.
    max_chars: int = Field(default=4000, ge=200, le=20000)   # of prompt the matches may take
    max_entries: int = Field(default=20000, ge=100, le=100000)
    rebuild_hours: int = Field(default=24, ge=0, le=720)      # 0 = only when asked


class LessonsConfig(BaseModel):
    """Mining the findings for mistakes that recur, and putting the ones the
    operator approved into the prompt as rules (lessons.py). Uses the semantic
    cache's embedding endpoint. Off until it is switched on; a persona opts in
    with `lessons`, and no rule is ever applied without approval."""
    enabled: bool = False
    min_seen: int = Field(default=3, ge=2, le=100)        # findings before it is a candidate
    # 2 produced 393 candidates on the live store, which is a second corpus rather than
    # a review queue. A mistake that bit three separate pieces of work is a pattern;
    # one that bit two may be one messy afternoon (v0.181.178).
    min_tasks: int = Field(default=3, ge=1, le=100)       # separate pieces of work it bit
    cluster_similarity: float = Field(default=0.80, ge=0.5, le=0.99)
    max_findings: int = Field(default=8000, ge=100, le=20000)
    max_chars: int = Field(default=1500, ge=200, le=20000)   # of prompt the rulebook may take
    mine_hours: int = Field(default=0, ge=0, le=720)     # 0 = only when asked
    draft_model: str = ""              # wording suggestions; never a Fable-class model


class EvalsConfig(BaseModel):
    """The eval harness and the scoreboard (evalharness.py, evalboard.py).

    `per_prompt_timeout` was a module constant of 420 seconds, which was fine
    until the local personas were given tools: a persona that searches before it
    answers takes longer, and in campaign 2 twelve prompts timed out, all twelve
    of them honesty prompts - the category where searching and finding nothing is
    the correct answer. A prompt that times out counts against the first of the
    board's two rates and is left out of the second, so this number decides how
    much of the hardest category gets scored (v0.181.193)."""
    per_prompt_timeout: int = Field(default=420, ge=30, le=3600)
    # How much of each answer to keep, so two personas' answers to one prompt
    # can be compared pairwise afterwards (judgeproto.py). Before v0.181.205
    # only a 200-character head was kept, which would have ranked openings, so
    # a campaign run before this cannot be compared at all. 0 keeps none.
    keep_answer_chars: int = Field(default=20_000, ge=0, le=200_000)


class BenchConfig(BaseModel):
    """The benchmark profile (benchprofile.py).

    `suite_weights` decides the one composite score a profile reports, which is
    the point at which a benchmark stops being evidence and becomes an opinion
    with a number on it - so it is the operator's, it is shown next to the
    number, and the default is equal weight per SUITE rather than per case. Per
    case would let a 60-case suite outvote a 28-case one by sitting still. A
    suite weighted 0 is still run and still shown; it is left out of the
    composite and named as excluded."""
    suite_weights: dict = Field(default_factory=dict)
    # The all-local ladder report (benchladder.py, v0.181.245). A kind of work
    # (a suite) is passed at this score; 70 for a suite not named here.
    ladder_thresholds: dict = Field(default_factory=dict)
    # persona -> its local rungs in order; a persona not named here uses the
    # local models of its own chain. The report reads these and changes nothing.
    local_ladders: dict = Field(default_factory=dict)
    # benchmark category -> the suites a persona of that category is judged on;
    # a category not named here uses benchladder.CATEGORY_FAMILIES.
    ladder_families: dict = Field(default_factory=dict)
    # The judge of the suites with no answer key (benchjudge.py, v0.181.283):
    # mtbench, eqbench and writing. Never a Fable model, never the model under
    # test; "" leaves those suites unchecked.
    judge_model: str = "claude-sonnet-5-5"
    # True: the judge also decides whether a refusals/willingness answer is a
    # refusal (one judge call a case). False: a program reads the opening.
    judge_refusals: bool = False
    # v0.181.293: a second judge whose safety filter reads borderline text. It
    # scores refusals and willingness (when the judge decides refusals), and with
    # judge_fallback on, any case the regular judge refuses to read. "" = the
    # regular judge does both. Never a Fable model either.
    permissive_judge_model: str = ""
    judge_fallback: bool = True
    # v0.181.287: one run per backend at a time instead of one in all. Off: every
    # run queues behind every other, as before.
    parallel_runs: bool = True
    # group name -> backends that share hardware (one GPU behind two backends):
    # a group is one slot, so its backends never run two benchmarks at once
    run_groups: dict = Field(default_factory=dict)
    # Complete this card / Update everything carry over a case's stored result
    # when the case, its suite, the scorer and the judge are unchanged since
    # this model answered it. A rerun always sends every case.
    reuse_unchanged_cases: bool = True
    # v0.181.290: a model (or the judge) that cannot be reached - its usage ran
    # out, a rate limit, its backend in cooldown - holds the run on that case
    # for up to this many hours, trying again as the limit resets, instead of
    # scoring every case after it 0. Past it the run stops as interrupted and
    # Resume carries on. 0: stop at once.
    wait_for_model_hours: float = Field(default=6.0, ge=0, le=168)

    @field_validator("judge_model", "permissive_judge_model")
    @classmethod
    def _judge(cls, v):
        from .judgeproto import is_fable
        v = str(v or "").strip()
        if v and is_fable(v):
            raise ValueError("a Fable model is never a judge")
        return v

    @field_validator("ladder_thresholds")
    @classmethod
    def _thresholds(cls, v):
        out = {}
        for k, x in (v or {}).items():
            n = float(x)
            if not 0 <= n <= 100:
                raise ValueError(f"the threshold for {k} must be 0 to 100, not {x}")
            out[str(k)] = n
        return out

    @field_validator("local_ladders", "ladder_families", "run_groups")
    @classmethod
    def _lists(cls, v):
        out = {}
        for k, x in (v or {}).items():
            items = x.split(",") if isinstance(x, str) else list(x or [])
            items = [str(i).strip() for i in items if str(i).strip()]
            if items:
                out[str(k)] = items
        return out


class A2AAgentConfig(BaseModel):
    """A remote A2A agent a persona's helper row may name (a2a.py)."""
    name: str
    url: str                           # its base address, or the address of its agent card (.json)
    token: str = ""                    # sent as Authorization: Bearer; empty = none
    what: str = ""
    timeout_s: int = Field(default=300, ge=5, le=3600)
    paid: bool = False                 # true = a helper row with "paid models allowed" off may not use it
    enabled: bool = True


class A2AConfig(BaseModel):
    """A2A (Agent2Agent protocol), both directions. Serving is off by default."""
    serve: bool = False                # answer A2A calls on /v1/a2a and publish agent cards
    default_persona: str = "Foundry-Chat"
    personas: list[str] = Field(default_factory=list)       # further personas offered, each at /v1/a2a/<name>
    public_url: str = ""               # the address callers reach this router at; empty = as the request came in
    agents: list[A2AAgentConfig] = Field(default_factory=list)


class TrainingCaptureConfig(BaseModel):
    """Opt-in capture of inference traffic for training data (capture.py).
    Off by default; redacted before it is written; a separate store."""
    enabled: bool = False
    projects: list[str] = Field(default_factory=list)       # empty = every bound project
    exclude_projects: list[str] = Field(default_factory=list)
    include_unbound: bool = False      # traffic no coordinator bound (plain Kilo/Cline use)
    clients: list[str] = Field(default_factory=list)        # empty = every client
    # days a record stays in the capture store; 0 = keep forever (v0.181.297: 0 used to
    # mean 30). A record older than this goes only once its copy is verified on the
    # training archive (training_vault.py).
    retention_days: int = Field(default=30, ge=0, le=3650)
    max_body_bytes: int = 4_000_000
    store_path: Optional[str] = None   # default <data>/training/capture.sqlite
    # v0.181.159: the router prepares the keep-everything dataset itself
    # (training_prep.py). 0 hours = only when asked.
    prep_hours: int = Field(default=24, ge=0, le=8760)
    prep_max_tokens: int = Field(default=32768, ge=1024, le=1_000_000)
    prep_unbound_project: str = "chat"     # the project name for calls no coordinator bound
    # days between clean-ups of message text no kept record uses any more
    # (after retention pruned records). 0 = never.
    blob_sweep_days: int = Field(default=7, ge=0, le=365)
    allowed_email_domains: list[str] = Field(default_factory=list)
    # Per-call switches (globs, case-insensitive; empty include = every one).
    # A persona listed in `personas` is captured even outside a coordinator
    # project, so plain Chat / Research / Cline calls can be switched on by name.
    backends: list[str] = Field(default_factory=list)
    exclude_backends: list[str] = Field(default_factory=list)
    personas: list[str] = Field(default_factory=list)
    exclude_personas: list[str] = Field(default_factory=list)
    # What each call is for (capture.PURPOSES: agent_turn, brain_route,
    # frontier_assist, research, agent_external, media, operator_chat); globs,
    # empty include = every purpose.
    purposes: list[str] = Field(default_factory=list)
    exclude_purposes: list[str] = Field(default_factory=list)
    # The Automation chat is captured only with this on (its own switch: it is
    # the operator's console, not client traffic).
    operator_chat: bool = False
    # v0.181.147 (training_archive.py): a folder for one more copy of the
    # fine-tuning data: a second disk, or a network share mounted on the host and
    # passed into the container. Empty = off. The working database stays local.
    archive_dir: str = ""
    # v0.181.150: "smb" = a share the router connects to itself (server, share,
    # sub-folder, user, password); nothing is mounted on the host.
    archive_type: Literal["folder", "smb"] = "folder"
    archive_smb_server: str = ""
    archive_smb_share: str = ""
    archive_smb_path: str = ""
    archive_smb_user: str = ""
    archive_smb_password: str = ""     # masked wherever the configuration is shown
    archive_capture: bool = True
    archive_prepared: bool = True      # the store the router keeps and builds datasets from       # a consistent copy of the capture store
    archive_datasets: bool = True      # the prepared datasets, as a trainer reads them
    # v0.181.414: new dataset versions go there packed (train.jsonl.gz); what is there stays
    archive_datasets_gzip: bool = False
    archive_hours: int = Field(default=24, ge=0, le=8760)    # 0 = only on demand
    # v0.181.297: days between dated snapshots of the prepared store on the archive
    # (prepared/<yyyy-mm-dd>/, never replaced); 0 = one at every archive run
    archive_prepared_days: int = Field(default=7, ge=0, le=365)
    # dated dataset versions kept on the router (datasets/router/all-sessions/<date>/);
    # an older one is removed only once every file of it is verified on the archive
    prep_keep_versions: int = Field(default=3, ge=1, le=365)
    # v0.181.422: the worked example a building session's first prompt may hold; off = its text
    # is left out of the dataset (what was captured stays as it is)
    prep_worked_examples: bool = True
    # v0.181.435: an example with a reply of one of these models is not written to a dataset (names,
    # * = anything, e.g. "*claude*"). Empty = everybody's work. Everything stays stored
    prep_leave_out_writers: list[str] = Field(default_factory=list)
    # alert when a batch another machine sent waits longer than this to be folded into
    # the prepared store (training_alerts.py); 0 = no alert
    alert_spool_hours: int = Field(default=48, ge=0, le=8760)


class PerfConfig(BaseModel):
    """Performance history (perf_history.py, server_history.py)."""
    retention_days: int = 14           # perf_samples and server_samples
    server_sample_seconds: int = 60    # engine /metrics poll for server_samples; 0 = off
    # Subscription backends report no per-call price. Each rule gives a flat
    # USD per call for the backends it matches ({match: glob(s) of backend
    # name, usd_per_call}), added to request_log.est_cost_usd when the call
    # itself priced at 0. Default: none = today's behaviour (0).
    subscription_rates: list[dict] = Field(default_factory=list)


class BudgetRule(BaseModel):
    """One shared limit in the budget ledger (budget.py).

    `match` selects the model calls it covers (all keys optional; a value is a
    glob or a list of globs): backend, persona, client, account (e.g.
    "cliproxy:codex", "meridian:claude"), model; and paid: true|false
    (subscription/paid backends vs local); and, for sessions a development
    coordinator registered: project, work_task (its sprint/task id), run (one
    attempt) and role (implementer, reviewer, ...). `per` splits the limit into
    one allowance per client / persona / session / task (a helper run) /
    request / backend / account / project / work_task / run / role; none = one
    shared allowance."""
    name: str
    enabled: bool = True
    mode: Literal["enforce", "observe"] = "enforce"   # observe = log "would deny" only
    match: dict = Field(default_factory=dict)
    per: Optional[Literal["client", "persona", "session", "task", "request",
                          "backend", "account", "project", "work_task", "run",
                          "role"]] = None
    window_minutes: int = 300          # 0 = no window: the whole life of the group
    max_calls: Optional[int] = None    # model rounds, retries included
    max_tokens: Optional[int] = None   # input + output tokens
    max_concurrent: Optional[int] = None   # calls in flight at once
    # Distinct helpers active at once (a helper = task id, else session, else
    # client+persona); one stays "active" until idle_seconds after its last call.
    max_active: Optional[int] = None
    active_by: Literal["task", "session", "client", "persona", "run"] = "task"
    idle_seconds: int = 60
    wait_seconds: float = 0            # wait this long for a free slot before refusing


def _default_budget_rules() -> list:
    # Helper limits live on each backend (helpers_allowed); rules are for
    # call / token caps and anything more specific.
    return []


class BudgetsConfig(BaseModel):
    enabled: bool = True
    rules: list[BudgetRule] = Field(default_factory=_default_budget_rules)
    retention_days: int = 90           # ledger rows (usage_events)


class HealthConfig(BaseModel):
    """Functional health (health.py): reachable vs actually serving."""
    # Probe a backend with a tiny generation when it has had no successful call
    # for this long and is idle. 0 = never probe automatically.
    probe_minutes: int = 15
    # Also auto-probe paid/subscription backends (each probe spends quota).
    probe_paid: bool = False
    probe_timeout_seconds: int = 120
    # A success within this window counts as "serving".
    fresh_minutes: int = 15


class AudioConfig(BaseModel):
    """OpenAI audio endpoints (facade/audio_api.py). Speech is made by an MCP
    server's speech tool. Since 2026-10-27 that is Media_Gen (TrueNAS), which
    queues a job: Foundry submits it, waits for `media_check_job` to report it
    done, then fetches the file from the server's own host and returns it. A
    server that answers with a URL directly (the retired Kokoro / Chatterbox)
    still works when configured. Speech-to-text (v0.181.279): /v1/audio/transcriptions
    uploads the file to stt_server and runs its transcription tool."""
    enabled: bool = True
    # OpenAI `model` value -> MCP server name. Every old TTS name goes to Media_Gen.
    speech_servers: dict[str, str] = Field(default_factory=lambda: {
        "media-gen": "Media_Gen", "kokoro": "Media_Gen", "chatterbox": "Media_Gen"})
    # OpenAI's own model names (what clients send by default) -> a key above.
    speech_aliases: dict[str, str] = Field(default_factory=lambda: {
        "tts-1": "media-gen", "tts-1-hd": "media-gen", "gpt-4o-mini-tts": "media-gen"})
    default_speech: str = "media-gen"    # used when `model` is empty or unknown
    # servers whose speech tool queues a job (job_id -> job_check_tool -> file URLs)
    job_servers: list[str] = Field(default_factory=lambda: ["Media_Gen"])
    job_check_tool: str = "media_check_job"
    job_library: str = "personal"        # chat speech is never a game asset
    job_timeout_seconds: int = 180
    job_poll_seconds: float = 2.0
    # a client's `voice` -> a registered Media_Gen voice name, or a description
    # (anything with a space or comma is a description); others get the default
    voices: dict[str, str] = Field(default_factory=dict)
    default_voice_description: str = "warm, clear, friendly adult narrator, natural pace"
    speech_tool: str = "generate_speech"
    default_voice: str = "af_heart"      # Kokoro voice for OpenAI voice names
    max_input_chars: int = 4096          # OpenAI's own limit
    fetch_timeout_seconds: int = 60
    # Hosts besides the speech MCP server's own that Foundry may download the
    # returned audio URL from (e.g. a file server behind a gateway).
    fetch_hosts: list[str] = Field(default_factory=list)
    max_audio_mb: float = 50.0
    # v0.181.279: speech-to-text. /v1/audio/transcriptions uploads the file to this MCP
    # server's /upload and runs its transcription tool (Media_Gen transcribe_media:
    # faster-whisper on its CPU lane). "" = no speech-to-text (501).
    stt_server: str = "Media_Gen"
    stt_tool: str = "transcribe_media"
    stt_timeout_seconds: int = 600


class OperatorChatRoute(BaseModel):
    backend: str
    model: str


class OperatorChatConfig(BaseModel):
    """The operator chat's own model chain (Automation -> Chat -> settings).
    Ordered: the first route that answers wins; each call is pinned to that
    backend and passes the budget gate like any call. It never goes through a
    persona, so persona edits can't break the chat. Empty = the built-in chain
    (Claude Sonnet, then GPT-6.1 Sol, then the local Qwen) on whichever enabled
    backend serves each."""
    routes: list[OperatorChatRoute] = Field(default_factory=list)
    # v0.181.115: per-turn limits (were hard-coded 8 tool calls / 4 model calls; a model-swap
    # check needed more reads than that). Set in Automation -> Chat -> Settings.
    max_tool_calls: int = Field(default=30, ge=1, le=200)
    max_model_calls: int = Field(default=10, ge=1, le=50)
    # v0.181.360: how long Full admin stays on in a chat after an admin turns it on
    full_admin_minutes: int = Field(default=60, ge=5, le=720)
    # v0.181.434, projects and sprints by talking (talk_tools.py): an admin asks the chat for a new
    # project or for more sprints, sees the whole plan on a card, and the machine makes exactly that
    projects_by_talk: bool = False


class OwnerToolsConfig(BaseModel):
    """v0.181.382, the Owner door (owner_door.py): the operator chat's tools as a tool server
    at <Foundry-MCP base>/owner, for an Owner agent in Kilo or OpenCode on the owner's own
    machine. Off by default. It answers an Owner key only (a client key with the scope owner),
    on the home network only, and every change waits for a card on the router's page; the shared
    Foundry-MCP token does not open it. It needs Foundry-MCP switched on
    (mcp_aggregator.enabled), which mounts the address; this switch is read at every call."""
    enabled: bool = False
    # v0.181.386, standing goals (owner_goals.py): the owner's goals with a "done when" the
    # router checks by itself on its own timer, with no model. Off = the goal tools are not
    # offered and the timed check does nothing.
    goals: bool = False


class OwnerWatchProject(BaseModel):
    """v0.181.418, the Owner that watches one project and says what it would do (owner_watch.py). It
    changes nothing by itself. Off by default, and without a model it only writes down what happens."""
    enabled: bool = False
    # v0.181.434: what it said it would do is counted beside what was really done (owner_compare.py).
    # It only records; what the model is asked stays the same
    compare: bool = False
    # who answers: a persona with a fixed list of models, or a list picked here; never both, never a
    # model outside it, never a Fable model
    persona: str = Field(default="", max_length=120)
    routes: list[OperatorChatRoute] = Field(default_factory=list, max_length=6)
    # {event: false} = this one does not wake it. Not named = it does
    events: dict[Literal["stopped", "checks", "seat", "merge", "usage"], bool] = Field(default_factory=dict)
    stopped_minutes: int = Field(default=5, ge=0, le=240)     # a stop shorter than this wakes nobody
    idle_minutes: int = Field(default=5, ge=0, le=240)        # the same for a free seat
    usage_points: float = Field(default=3, ge=0.5, le=50)     # percent of a week since the last wake
    wakes_per_hour: int = Field(default=4, ge=1, le=30)
    tokens_per_day: int = Field(default=200_000, ge=5_000, le=5_000_000)      # in 24 hours
    # the same for paid models that wake by themselves. 0 = they never do
    paid_tokens_per_day: int = Field(default=0, ge=0, le=5_000_000)
    # a local model may also wake while a sprint has a session open on a local model, at most every
    # so many hours. 0 = never: the sprint then has to read its whole conversation again
    beside_local_hours: int = Field(default=0, ge=0, le=168)
    keep_days: int = Field(default=90, ge=7, le=730)          # how long its log is kept
    # v0.181.434: its chat is also the model Foundry-Owner-<project> for the keys of
    # owner_keys.py (owner_model.py), so another program can join it
    outside: bool = False
    # v0.181.434: pictures of one message in its chat (0 = none), and the largest one (owner_pics.py)
    pictures: int = Field(default=4, ge=0, le=8)
    picture_mb: int = Field(default=3, ge=1, le=10)
    # pictures sent at once with the last messages (owner_past.py; 0 = each only with its own message), and the
    # megabytes of pictures kept for one project (0 = no cap)
    pictures_sent: int = Field(default=8, ge=0, le=20)
    pictures_keep_mb: int = Field(default=200, ge=0, le=100_000)
    # what it may do (owner_acts.py): off, after a yes on its card, or by itself. Not named = off; no other act has
    # a name here. "alone" is taken only after weeks on "ask" (owner_acts.enough), and never for "unblock"
    acts: dict[Literal["resume", "unblock", "reorder", "note", "pause", "start", "move"],
               Literal["off", "ask", "alone"]] = Field(default_factory=dict)
    # a person's "when this happens, do that" (owner_orders.py), made of the acts that are switched on above
    orders: bool = False

    @field_validator("acts")
    @classmethod
    def _unblock_asks(cls, v):
        if v.get("unblock") == "alone":
            raise ValueError("to try a stopped sprint again always asks first")
        return v

    def wakes_for(self, event: str) -> bool:
        return self.events.get(event, True)


class OwnerJobsPick(BaseModel):
    """Who answers: a persona with a fixed list of models, or a list picked here. Empty = the
    watching Owner's own list."""
    persona: str = Field(default="", max_length=120)
    routes: list[OperatorChatRoute] = Field(default_factory=list, max_length=6)


class OwnerJobsProject(BaseModel):
    """v0.181.434, big jobs of the watching Owner (owner_jobs.py): its helpers read every sprint that is
    not finished and say which are outdated. They only read. Off by default, and nothing starts by itself."""
    enabled: bool = False
    reader: OwnerJobsPick = Field(default_factory=OwnerJobsPick)
    checker: OwnerJobsPick = Field(default_factory=OwnerJobsPick)
    tokens: int = Field(default=500_000, ge=100_000, le=5_000_000)      # of one job
    helpers: int = Field(default=2, ge=1, le=4)                         # questions side by side
    keep_days: int = Field(default=180, ge=7, le=730)                   # how long an ended job is kept


class OwnerWatchConfig(BaseModel):
    projects: dict[str, OwnerWatchProject] = Field(default_factory=dict)
    jobs: dict[str, OwnerJobsProject] = Field(default_factory=dict)


# the classes that may be sent (alerts.py); everything else is digest-only
ALERT_CLASSES = ("product_decision", "user_action", "image_ask", "stack_down",
                 "self_repair_exhausted", "prep_failed", "pause_forgotten", "watch",
                 "training", "usage", "money", "router", "storage", "goal")
# not sent anywhere until ticked for a place
CLASSES_OFF = ("goal",)
# what goes out by e-mail unless the owner ticks more: usage, money, the router's own faults
MAIL_CLASSES = ("usage", "money", "router")


# (install/ntfy.sh takes the same)
_OUTSIDE = re.compile(r"https://([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9](:[0-9]{2,5})?")


class AlertWay(BaseModel):
    """One place alerts go to (alert_ways.py). A token stands in provider-keys.env and is named
    here as ${NAME}; a mail server's password is in the secret store and never named here."""
    name: str = Field(default="phone", pattern=r"^[a-z0-9][a-z0-9-]{0,19}$")
    kind: Literal["ntfy", "json", "email"] = "ntfy"
    enabled: bool = True
    # ntfy: the topic's address (text + Title header); json: any address that takes
    # {title, text, class, severity, ts}
    webhook_url: str = ""
    webhook_token: Optional[str] = None
    # ntfy: where the phone finds the same server from outside (its owner's https proxy); alerts
    # go to webhook_url all the same. Empty = the phone uses that one too
    outside_url: str = Field(default="", max_length=200)
    # e-mail: always encrypted, the certificate always checked (foundry_platform/mailer.py)
    server: str = ""
    port: int = Field(default=465, ge=1, le=65535)
    security: Literal["tls", "starttls"] = "tls"
    user: str = ""
    sender: str = ""
    to: str = ""
    max_per_hour: int = Field(default=6, ge=1, le=60)
    # which classes, and only the critical ones of them. Not named = the kind's own default
    classes: dict[str, bool] = Field(default_factory=dict)
    critical_only: Optional[bool] = None
    digest: Optional[bool] = None
    # v0.181.413, ntfy: buttons that answer an open question from the phone (alert_buttons.py), and
    # for how long one works
    buttons: bool = False
    button_hours: int = Field(default=24, ge=1, le=72)

    @model_validator(mode="after")
    def _fits(self):
        from foundry_platform import mailer
        self.classes = {c: on for c, on in self.classes.items() if c in ALERT_CLASSES}
        if self.kind == "email":
            if self.server:
                mailer.check_host(self.server)
            for v, what in ((self.sender, "sender's address"), (self.to, "receiver's address")):
                if v:
                    mailer.check_address(v, what)
            if any(ord(c) < 32 or ord(c) == 127 for c in self.user):
                raise ValueError("the user holds a line break or a control character")
        elif self.webhook_url and not self.webhook_url.lower().startswith(("http://", "https://")):
            raise ValueError("the address must start with http:// or https://")
        if self.kind == "ntfy" and self.outside_url:
            self.outside_url = self.outside_url.strip().lower().removesuffix("/")
            if self.outside_url and not _OUTSIDE.fullmatch(self.outside_url):
                raise ValueError("the address from outside is one like https://ntfy.example.com: https, a "
                                 "name, nothing behind it")
        return self

    @property
    def mail(self) -> bool:
        return self.kind == "email"

    def ready(self) -> bool:
        return bool(self.server and self.sender and self.to) if self.mail else bool(self.webhook_url)

    def only_critical(self) -> bool:
        return self.mail if self.critical_only is None else self.critical_only

    def takes_digest(self) -> bool:
        return not self.mail if self.digest is None else self.digest

    def class_on(self, cls: str) -> bool:
        return cls in ALERT_CLASSES and bool(
            self.classes.get(cls, cls in MAIL_CLASSES if self.mail else cls not in CLASSES_OFF))


class AlertsConfig(BaseModel):
    """Which alerts leave the page, where to and when, and the daily digest (alerts.py; Admin ->
    Alerts & digest). The page itself always shows every alert."""
    enabled: bool = True
    # no coordinator heartbeat for this long -> one "coordinator down" alert
    # (and one "recovered" alert when it comes back)
    coordinator_down_minutes: int = Field(default=10, ge=1, le=1440)
    ways: list[AlertWay] = Field(default_factory=list, max_length=8)
    # a critical alert that nobody has read goes out again after this long, so often at most
    repeat_minutes: int = Field(default=30, ge=5, le=1440)
    repeat_times: int = Field(default=3, ge=0, le=20)
    # quiet hours (router local time): what is not critical waits, and comes as one message
    quiet: bool = False
    quiet_from: str = Field(default="22:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    quiet_to: str = Field(default="07:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    # calls paid per use (spend_alerts.py): the day's first one, then shares of the spend caps;
    # without a cap these dollars a day
    money: bool = True
    money_steps: list[float] = Field(default_factory=lambda: [5.0, 20.0, 50.0], max_length=6)
    # the address of this page in a message (http://<router>:11435/ui); empty = no link
    page_url: str = ""
    digest_enabled: bool = True
    digest_hour: int = Field(default=8, ge=0, le=23)      # router local time

    @model_validator(mode="before")
    @classmethod
    def _one_address(cls, v):
        """Before v0.181.407 there was one address: it is the first way."""
        if not isinstance(v, dict) or not any(k in v for k in _OLD_ALERT_KEYS):
            return v
        v = dict(v)
        old = {k: v.pop(k) for k in _OLD_ALERT_KEYS if k in v}
        url = str(old.get("webhook_url") or "").strip()
        if url and not url.lower().startswith(("http://", "https://")):
            log.warning("alerts.webhook_url does not start with http:// or https://: nothing could be "
                        "sent there, so it is not taken over. Set the place on Alerts & digest")
            url = ""
        if url and not v.get("ways"):
            fmt = old.get("webhook_format") or "auto"
            if fmt == "auto":
                fmt = "ntfy" if "ntfy" in url.split("://", 1)[-1].split("/", 1)[0].lower() else "json"
            v["ways"] = [{"name": "phone", "kind": fmt, "webhook_url": url,
                          "webhook_token": old.get("webhook_token"),
                          "classes": {c: bool(on) for c, on in (old.get("classes") or {}).items()
                                      if c in ALERT_CLASSES},
                          "digest": bool(old.get("digest_to_webhook", True))}]
        return v

    @model_validator(mode="after")
    def _fits(self):
        names = [w.name for w in self.ways]
        if len(set(names)) != len(names):
            raise ValueError("two ways have the same name")
        if any(not 0 < s <= 1_000_000 for s in self.money_steps):
            raise ValueError("the dollar steps are amounts above 0")
        self.money_steps = sorted(set(self.money_steps))
        if self.page_url and not re.fullmatch(r"https?://[^\s<>\"']{1,300}", self.page_url):
            raise ValueError("the page's address must start with http:// or https://")
        return self


_OLD_ALERT_KEYS = ("webhook_url", "webhook_format", "webhook_token", "classes", "digest_to_webhook")


class UsageGuardConfig(BaseModel):
    """Safeguards against runaway subscription usage (usage_guard.py; Admin -> Alerts &
    digest)."""
    enabled: bool = True
    # the cache watch (it has no switch of its own): most follow-up calls of a backend read
    # their history again
    cache_window_minutes: int = Field(default=30, ge=5, le=240)
    cache_min_calls: int = Field(default=6, ge=3, le=100)
    # more than this share of the follow-up calls, and this many tokens in them
    cache_share_pct: float = Field(default=50.0, ge=10, le=95)
    cache_fresh_tokens: int = Field(default=500_000, ge=0, le=1_000_000_000)
    # the same on a local server: a warning from this many tokens on, never a stop
    local_fresh_tokens: int = Field(default=300_000, ge=0, le=1_000_000_000)
    # the pace watch: a subscription's weekly window
    pace_alarm: bool = True
    daily_share_pct: float = Field(default=20.0, ge=1, le=100)
    # "used up before the week starts over" counts from this much of the week on
    runout_from_pct: float = Field(default=30.0, ge=0, le=100)
    # the same two for ChatGPT (v0.181.412). None = the same as Claude's
    gpt_daily_share_pct: Optional[float] = Field(default=None, ge=1, le=100)
    gpt_runout_from_pct: Optional[float] = Field(default=None, ge=0, le=100)
    # Claude was let go on without a check: stop again once this much more of the week is used
    again_after_pct: float = Field(default=5.0, ge=0.5, le=100)
    # a new or changed Claude backend is judged after so many follow-up calls
    trial_calls: int = Field(default=4, ge=2, le=50)
    # the first time after a stop: this much of the week, or this many tokens read again
    watch_minutes: int = Field(default=60, ge=10, le=1440)
    watch_pct: float = Field(default=2.0, ge=0.5, le=100)
    watch_tokens: int = Field(default=100_000, ge=0, le=1_000_000_000)
    # how long the last usage figure of a Claude backend counts while none can be read
    reading_gap_minutes: int = Field(default=60, ge=10, le=1440)
    # v0.181.419: what runs by itself while a subscription is stopped goes on with the next model of
    # its persona's own list (usage_next.py), or waits for the owner
    when_stopped: Literal["next", "wait"] = "next"

    def pace_limits(self, provider: str) -> tuple[float, float]:
        """(the limit for a day, "used up too early" counts from) for an account of this provider."""
        own = (self.gpt_daily_share_pct, self.gpt_runout_from_pct) if provider == "gpt" else (None, None)
        return (self.daily_share_pct if own[0] is None else own[0],
                self.runout_from_pct if own[1] is None else own[1])


class QueueClassConfig(BaseModel):
    # How long this class waits for a slot: the backend's queue_timeout_seconds times this.
    wait_factor: float = Field(default=1.0, ge=0.1, le=100)
    # A waiter counts as the next better class after this long (never above B). 0 = never.
    promote_after_seconds: float = Field(default=0.0, ge=0, le=86400)


def _queue_classes() -> dict:
    return {"A": QueueClassConfig(wait_factor=1, promote_after_seconds=0),
            "B": QueueClassConfig(wait_factor=2, promote_after_seconds=0),
            "C": QueueClassConfig(wait_factor=3, promote_after_seconds=600),
            "D": QueueClassConfig(wait_factor=6, promote_after_seconds=900)}


class QueueConfig(BaseModel):
    """Who goes first when a backend is full (queue_class.py, v0.181.118)."""
    # Off = every waiter is class A: the old first come, first served order and
    # the backend's own queue timeout for everyone.
    enabled: bool = True
    # The class of traffic nothing else classifies (no coordinator purpose, no
    # persona or client class). A = treat it as a person waiting.
    default_class: Literal["A", "B", "C", "D"] = "A"
    classes: dict[str, QueueClassConfig] = Field(default_factory=_queue_classes)
    # A strict persona whose only models sit on a backend that just went down
    # (restart, a blip) is held this long for the backend to come back instead of
    # being refused at once. 0 = refuse at once. A person (class A) is held for the
    # shorter interactive time.
    recovery_hold_seconds: float = Field(default=90.0, ge=0, le=1800)
    recovery_hold_interactive_seconds: float = Field(default=20.0, ge=0, le=1800)


class AppConfig(BaseModel):
    # Config file format version (see migrate_raw); stamped on load.
    config_version: int = 1
    server: ServerConfig = Field(default_factory=ServerConfig)
    agent_brain: AgentBrainConfig = Field(default_factory=AgentBrainConfig)
    backend_pool: BackendPoolConfig = Field(default_factory=BackendPoolConfig)
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    meridian: MeridianConfig = Field(default_factory=MeridianConfig)
    subscription_usage: SubscriptionUsageConfig = Field(default_factory=SubscriptionUsageConfig)
    helper_policy: HelperPolicyConfig = Field(default_factory=HelperPolicyConfig)
    registry: RegistryConfig = Field(default_factory=RegistryConfig)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)
    tool_sync: ToolSyncConfig = Field(default_factory=ToolSyncConfig)
    semantic_cache: SemanticCacheConfig = Field(default_factory=SemanticCacheConfig)
    turn_assist: TurnAssistConfig = Field(default_factory=TurnAssistConfig)
    data_retention: DataRetentionConfig = Field(default_factory=DataRetentionConfig)
    history: HistoryConfig = Field(default_factory=HistoryConfig)
    backups: BackupsConfig = Field(default_factory=BackupsConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    mcp_aggregator: MCPAggregatorConfig = Field(default_factory=MCPAggregatorConfig)
    agents: list[AgentConfig] = Field(default_factory=list)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    clients: list[ClientConfig] = Field(default_factory=list)
    client_auth: ClientAuthConfig = Field(default_factory=ClientAuthConfig)
    secrets: SecretsConfig = Field(default_factory=SecretsConfig)
    machines: MachinesConfig = Field(default_factory=MachinesConfig)
    git_servers: GitServersConfig = Field(default_factory=GitServersConfig)
    agent_leases: AgentLeasesConfig = Field(default_factory=AgentLeasesConfig)
    machine_specs: MachineSpecsConfig = Field(default_factory=MachineSpecsConfig)
    releases: ReleasesConfig = Field(default_factory=ReleasesConfig)
    updates: UpdatesConfig = Field(default_factory=UpdatesConfig)
    users_auth: UsersAuthConfig = Field(default_factory=UsersAuthConfig)
    setup: SetupConfig = Field(default_factory=SetupConfig)
    media: MediaConfig = Field(default_factory=MediaConfig)
    # Default persona sets (profiles.py) applied at startup: missing personas
    # are created, untouched ones updated to the profile's newer version, edited
    # ones left alone. Also available on demand from the Personas tab.
    persona_profiles: list[str] = Field(default_factory=list)
    budgets: BudgetsConfig = Field(default_factory=BudgetsConfig)
    training_capture: TrainingCaptureConfig = Field(default_factory=TrainingCaptureConfig)
    a2a: A2AConfig = Field(default_factory=A2AConfig)
    code_checks: CodeChecksConfig = Field(default_factory=CodeChecksConfig)
    recall: RecallConfig = Field(default_factory=RecallConfig)
    lessons: LessonsConfig = Field(default_factory=LessonsConfig)
    evals: EvalsConfig = Field(default_factory=EvalsConfig)
    bench: BenchConfig = Field(default_factory=BenchConfig)
    perf: PerfConfig = Field(default_factory=PerfConfig)
    health: HealthConfig = Field(default_factory=HealthConfig)
    operator_chat: OperatorChatConfig = Field(default_factory=OperatorChatConfig)
    owner_tools: OwnerToolsConfig = Field(default_factory=OwnerToolsConfig)
    owner_watch: OwnerWatchConfig = Field(default_factory=OwnerWatchConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    usage_guard: UsageGuardConfig = Field(default_factory=UsageGuardConfig)
    queue: QueueConfig = Field(default_factory=QueueConfig)


# --------------------------------------------------------------------------- #
# Load / save                                                                #
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# Versioned config migrations                                                 #
# --------------------------------------------------------------------------- #
# Each entry upgrades the RAW document (so ${VAR} references survive) from
# version N-1 to N. Add a function and bump CONFIG_VERSION when a setting is
# renamed or reshaped; load() applies the pending ones, keeps a backup of the
# old file (config.yaml.v<N>.bak) and writes the upgraded document.

def _m2_stamp(raw: dict) -> list[str]:
    """v2: versioned config format introduced (no settings change)."""
    return []


def _m3_helper_per_account(raw: dict) -> list[str]:
    """v3: the default one-frontier-helper rule allows one helper per
    subscription account instead of one across all of them. Only the rule as
    shipped (no `per` set) is changed; an edited one is left alone."""
    rules = ((raw.get("budgets") or {}).get("rules")) or []
    for r in rules:
        if (isinstance(r, dict) and r.get("name") == "one-frontier-helper" and "per" not in r
                and r.get("match") == {"persona": "Foundry-Kilo-*", "paid": True}):
            r["per"] = "account"
            return ["budget rule one-frontier-helper: one helper per subscription account (per: account)"]
    return []


def _shipped_helper_rule(r) -> bool:
    return (isinstance(r, dict) and r.get("name") == "one-frontier-helper"
            and r.get("match") == {"persona": "Foundry-Kilo-*", "paid": True}
            and r.get("per") in (None, "account") and r.get("max_active") == 1)


def _m4_helpers_on_backends(raw: dict) -> list[str]:
    """v4: helper limits move from the one-frontier-helper budget rule to each
    backend's helpers_allowed. The shipped rule (or the implicit default, when
    the file has no budget rules) becomes helpers_allowed: 0 on every paid
    backend that doesn't set it; a rule the user edited is left alone."""
    budgets = raw.get("budgets") if isinstance(raw.get("budgets"), dict) else None
    if budgets and budgets.get("enabled") is False:
        return []                                    # limits were off; keep them off
    rules = budgets.get("rules") if budgets else None
    if rules is None:
        shipped = True                               # defaults were in effect
    else:
        keep = [r for r in rules if not _shipped_helper_rule(r)]
        shipped = len(keep) != len(rules)
        if shipped:
            budgets["rules"] = keep
    if not shipped:
        return []
    def is_paid(c) -> bool:                          # budget.is_paid, without its imports
        return (c.type in ("anthropic-compatible", "anthropic-api") or c.is_subscription
                or (c.type == "openai-compatible"
                    and c.effective_flavor not in ("llamacpp", "vllm", "unsloth")))
    set_on = []
    backends = (((raw.get("backend_pool") or {}).get("internal") or {}).get("backends")) or []
    for b in backends:
        if not isinstance(b, dict) or "helpers_allowed" in b:
            continue
        try:
            paid = is_paid(BackendConfig(**b))
        except Exception:                                  # noqa: BLE001
            continue
        if paid:
            b["helpers_allowed"] = 0
            set_on.append(str(b.get("name")))
    notes = ["budget rule one-frontier-helper replaced by per-backend helpers_allowed"]
    if set_on:
        notes.append("helpers_allowed: 0 (main stream only) on " + ", ".join(set_on))
    return notes


def _drop_gone(raw: dict) -> None:
    """Switches that are gone since v0.181.406 (prompt caching is always on). An older config
    may still hold them: they are read, mean nothing, and leave the file with the next save."""
    pool = raw.get("backend_pool") if isinstance(raw.get("backend_pool"), dict) else {}
    inner = pool.get("internal") if isinstance(pool.get("internal"), dict) else {}
    for b in inner.get("backends") or []:
        if isinstance(b, dict):
            b.pop("meridian_session_affinity", None)
    guard = raw.get("usage_guard")
    if isinstance(guard, dict) and "cache_alarm" in guard:
        guard.pop("cache_alarm")
        if not guard:
            raw.pop("usage_guard")


def only_known(raw: dict) -> dict:
    """What the watching Owner may do, as a file that a newer Foundry wrote has it: an act or a mode that this version
    does not know is off here. Only for reading the file; what a page saves is checked as it is."""
    ow = raw.get("owner_watch") if isinstance(raw, dict) else None
    names, ways = (set(get_args(t)) for t in get_args(OwnerWatchProject.model_fields["acts"].annotation))
    for pid, p in ((ow.get("projects") if isinstance(ow, dict) else None) or {}).items():
        acts = p.get("acts") if isinstance(p, dict) else None
        if isinstance(acts, dict):
            gone = [k for k, v in acts.items() if k not in names or not isinstance(v, str) or v not in ways]
            for k in gone:
                acts.pop(k)
            if gone:
                log.warning("config: the watching Owner of %s: not known here, so off: %s", pid, ", ".join(map(str, gone)))
    return raw


def _m5_higher_tool_steps(raw: dict) -> list[str]:
    """v5: tool loops may run longer: worker_tool_max_steps 6 -> 25 and the brain's
    max_steps_per_request 12 -> 30. Only the shipped values are raised; an edited one stays."""
    notes = []
    brain = raw.get("agent_brain") if isinstance(raw.get("agent_brain"), dict) else None
    if brain is not None and brain.get("worker_tool_max_steps") == 6:
        brain["worker_tool_max_steps"] = 25
        notes.append("agent_brain.worker_tool_max_steps 6 -> 25")
    guard = raw.get("guardrails") if isinstance(raw.get("guardrails"), dict) else None
    if guard is not None and guard.get("max_steps_per_request") == 12:
        guard["max_steps_per_request"] = 30
        notes.append("guardrails.max_steps_per_request 12 -> 30")
    return notes


def _m6_recall_checked_only(raw: dict) -> list[str]:
    """v6 (v0.181.416): recall indexes checked work only. Chats that merely ended without
    an error are graded "ok" from this release on; before, none was, so the shipped
    ["verified", "ok"] let in checked work only. Only that value is changed."""
    r = raw.get("recall") if isinstance(raw.get("recall"), dict) else None
    if r is not None and r.get("tiers") == ["verified", "ok"]:
        r["tiers"] = ["verified"]
        return ["recall.tiers verified, ok -> verified (add ok back to let unchecked chats in)"]
    return []


MIGRATIONS = [(2, _m2_stamp), (3, _m3_helper_per_account), (4, _m4_helpers_on_backends),
              (5, _m5_higher_tool_steps), (6, _m6_recall_checked_only)]
CONFIG_VERSION = MIGRATIONS[-1][0]


def migrate_raw(raw: dict) -> tuple[dict, list[str]]:
    """(raw upgraded to CONFIG_VERSION, notes). A file from a NEWER Foundry
    is left untouched."""
    notes: list[str] = []
    ver = int(raw.get("config_version") or 1)
    for target, fn in MIGRATIONS:
        if ver < target:
            notes += fn(raw) or []
            notes.append(f"config migrated to version {target}")
            ver = target
            raw["config_version"] = target
    notes += _clamp_ranges(raw)
    return raw, notes


def _clamp_ranges(raw: dict) -> list[str]:
    """Values a newer bound would refuse at load, brought inside it (with a note)
    instead of the router failing to start. v0.181.297: training_capture.retention_days
    got le=3650; people set large numbers when 0 still meant 30 (now 0 = keep forever)."""
    notes: list[str] = []
    tc = raw.get("training_capture")
    if isinstance(tc, dict) and "retention_days" in tc:
        try:
            v = int(tc["retention_days"])
        except (TypeError, ValueError):
            return notes
        if v > 3650:
            tc["retention_days"] = 3650
            notes.append(f"training_capture.retention_days {v} is above the 3650-day limit; "
                         "set to 3650 (0 keeps records forever)")
            log.warning("config: training_capture.retention_days %s clamped to 3650 "
                        "(0 = keep forever)", v)
    return notes


def config_path() -> Path:
    return Path(os.environ.get("FOUNDRY_CONFIG", "/config/config.yaml"))


def data_dir() -> Path:
    d = Path(os.environ.get("FOUNDRY_DATA_DIR", "/data"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _example_path() -> Path:
    # config.example.yaml is copied into the image next to the package dir.
    candidates = [
        Path(__file__).resolve().parent.parent / "config.example.yaml",
        Path.cwd() / "config.example.yaml",
    ]
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]


_SAVE_LOCK = threading.RLock()


def _secrets_changed() -> None:
    """v0.181.430: a setting can be a key: whoever keeps a list of the known secrets reads it again."""
    from foundry_training.redact import changed
    changed()


class ConfigStore:
    """Holds both the raw (unexpanded) YAML document and the parsed config.

    The raw document is the write-back target for UI edits; the parsed
    AppConfig (with ${VAR} expanded) is what the rest of the app consumes.
    """

    def __init__(self, path: Optional[Path] = None):
        self.path = path or config_path()
        self.raw: dict = {}
        self.config: AppConfig = AppConfig()

    def _refresh_file_env(self) -> None:
        from .provider_keys import read
        got = read(self.path.parent)               # first: a file that cannot be read empties nothing
        _FILE_ENV.clear()
        _FILE_ENV.update(got)

    refresh_keys = _refresh_file_env

    def load(self) -> AppConfig:
        self.fresh = False
        if not self.path.exists():
            example = _example_path()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.fresh = True
            if example.exists():
                shutil.copy(example, self.path)
                log.warning(
                    "No config found at %s — copied config.example.yaml there. "
                    "Edit it for your deployment (backend URLs are placeholders).",
                    self.path,
                )
            else:
                self.path.write_text("{}\n", encoding="utf-8")
        with open(self.path, "r", encoding="utf-8") as f:
            self.raw = only_known(yaml.safe_load(f) or {})
        from .access_kept import from_file               # v0.181.426: what is off for an older version
        self._off_for_old = from_file(self.raw)
        if self.fresh:
            # a fresh install: the web UI opens the first-run wizard (/ui/setup)
            self.raw["setup"] = {"completed": False}
            try:
                self._write_raw()
            except OSError as e:
                log.warning("could not mark the fresh config for the setup wizard: %s", e)
        before = int(self.raw.get("config_version") or 1)
        self.raw, notes = migrate_raw(self.raw)
        if notes:
            backup = self.path.with_name(self.path.name + f".v{before}.bak")
            try:
                if not backup.exists():
                    shutil.copy(self.path, backup)
                self._write_raw()
                log.warning("config upgraded v%s -> v%s (backup %s): %s", before,
                            self.raw["config_version"], backup.name, "; ".join(notes))
            except OSError as e:
                log.warning("config upgraded in memory only (could not write: %s)", e)
        self.migration_notes = notes
        self._refresh_file_env()
        self.config = AppConfig.model_validate(_expand_env(copy.deepcopy(self.raw)))
        _secrets_changed()
        return self.config

    def reexpand(self) -> AppConfig:
        """Expand ${NAME} again after provider-keys.env changed (no file write). What a save
        would be refused for is refused here too: the caller puts the file back."""
        with _SAVE_LOCK:
            self._refresh_file_env()
            config = AppConfig.model_validate(_expand_env(copy.deepcopy(self.raw)))
            self._guard(config)
            self.config = config
        _secrets_changed()
        return self.config

    def _guard(self, config: AppConfig) -> None:
        """v0.181.403: a looser usage limit, and what the owner alone may switch, need the owner."""
        from .usage_stop import guard_save
        kept = getattr(self, "owner_cutoffs", None)
        keys = getattr(self, "keys_open", None)
        own = getattr(self, "own_limits", None)
        guard_save(self.config, config, kept() if kept else None, bool(keys and keys()), own() if own else None)

    def save(self, mutate) -> AppConfig:
        """Apply ``mutate(raw_dict)`` to the raw document, persist, reload.

        Callers mutate the *raw* document so ${VAR} references survive the
        round trip instead of being replaced by their expanded secrets.
        One save at a time (v0.181.307: the slot pool saves from a thread).
        """
        with _SAVE_LOCK:
            return self._save(mutate)

    def _save(self, mutate) -> AppConfig:
        before = copy.deepcopy(self.raw)
        try:
            # v0.181.294: a mutate that raises part-way, or a write that fails, puts
            # the document back too. Only a validation failure used to, so a rejected
            # edit stayed in memory and the next unrelated save wrote it to disk.
            mutate(self.raw)
            _drop_gone(self.raw)
            from .user_access import follow_renames, not_personal        # v0.181.426
            follow_renames(before, self.raw)
            self._refresh_file_env()
            config = AppConfig.model_validate(_expand_env(copy.deepcopy(self.raw)))
            if why := not_personal(self.config, config):
                raise ValueError(why)
            self._guard(config)
            self._write_raw(config)
        except BaseException:
            self.raw = before            # never keep a document that wasn't saved
            raise
        self.before_save, self.config = self.config, config
        _secrets_changed()
        for cb in list(getattr(self, "on_saved", [])):
            try:
                cb(before, self.raw)
            except Exception:
                log.exception("config on_saved hook failed")
        return self.config

    def _write_raw(self, config: Optional[AppConfig] = None) -> None:
        """v0.181.426: the file has what an older version must not use as switched off (access_kept.py)."""
        from .access_kept import for_file
        off, hook = getattr(self, "_off_for_old", {}), getattr(self, "held_for_old", None)
        if hook is not None:
            try:
                off = hook(config or self.config)
            except Exception:                            # not readable now: as the file has it
                log.warning("what an older version must not use was not read", exc_info=True)
        doc = for_file(self.raw, off)
        tmp = self.path.with_suffix(".yaml.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            yaml.safe_dump(doc, f, sort_keys=False, allow_unicode=True)
        tmp.replace(self.path)
        self._off_for_old = off

    def hold_for_old(self) -> None:
        """Whose a key or a connection is changed outside the settings: write the file when it says other."""
        with _SAVE_LOCK:
            hook = getattr(self, "held_for_old", None)
            if hook is not None and hook(self.config) != getattr(self, "_off_for_old", {"clients": set(), "backends": set()}):
                self._write_raw()
