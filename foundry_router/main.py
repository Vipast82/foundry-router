"""Application wiring: one FastAPI service, one SQLite file, no intermediary
proxy layers (design doc §3).

`Services` is the composition root — everything is constructed here and
reached via `request.app.state.services`, which is also what lets the admin
API rebuild the pool or brain in place after a config edit.

Background work (all skipped when FOUNDRY_DISABLE_BACKGROUND=1, used by tests):
  - Backend Pool health loop (which doubles as model discovery)
  - Tool Sync: immediate on pool state changes + periodic fallback sweep
  - OpenRouter registry poll (daily by default)
  - Research Agent worker + staleness sweep
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI

from . import __version__
from .brain.agent import AgentRunner
from .brain.client import BrainClient
from .config import ConfigStore, data_dir
from .db import Database
from .facade import (anthropic_router, audio_router, media_hooks_router, media_router,
                     openai_router, router as facade_router, video_router)
from .guardrails import GuardrailEngine
from .personas import PersonaStore
from .pool.base import build_pool
from .logbuffer import RingLogHandler
from .pool.ollama_admin import OllamaAdmin
from .pool.openai_admin import OpenAIAdmin
from .registry.models_db import ModelRegistry
from .registry.openrouter_ingest import poll_openrouter
from .evalharness import EvalHarness, ensure_seed as ensure_eval_seed
from .registry.research_agent import ResearchAgent
from .semcache import SemanticCache
from .tools.mcp_client import MCPManager
from .agents import AgentManager
from .facade.mcp_aggregator import MCPAggregator
from .tools.sync import ToolRegistry
from . import history as _history
from . import nightly as _nightly
from . import self_update as _self_update
from .ui import router as ui_router
from .cliproxy_usage import CliproxyUsage
from .usage import MeridianUsage

log = logging.getLogger(__name__)

# one start-up warm-up step (agent probes, tool sync, context lengths) may take this long
WARMUP_STEP_TIMEOUT = 180.0


class Services:
    """Composition root; every route handler and background task reaches
    dependencies through this object."""

    def __init__(self, config_store: ConfigStore, db: Database):
        self.config_store = config_store
        self.db = db
        cfg = config_store.config

        # In-memory ring buffer of app logs (Dev-Log view). Attached to the root
        # logger so it captures foundry + third-party tracebacks; uvicorn access
        # spam is filtered out. Replace any prior instance so repeated app
        # construction (tests) doesn't fan every record to stale handlers.
        self.logbuffer = RingLogHandler(capacity=800)
        self.logbuffer.setLevel(logging.INFO)
        self.logbuffer.addFilter(lambda r: not r.name.startswith("uvicorn.access"))
        root = logging.getLogger()
        for h in [h for h in root.handlers if isinstance(h, RingLogHandler)]:
            root.removeHandler(h)
        root.addHandler(self.logbuffer)

        # One shared HTTP client: connection pooling for every backend, the
        # brain, telemetry, and OpenRouter. Long read timeout because local
        # GPU generations are slow; short connect timeout so failover is fast.
        # WRITE also uses the full budget: sending a large request body (big
        # Cline context + tool schemas) to a COLD-loading model blocks until
        # Ollama starts draining the socket (~an 18GB load at high context), so
        # a 30s write cap would fire mid-send (observed as WriteTimeout).
        # One client PER EVENT LOOP (v0.181.219): benchmarks, profiles and
        # judge calibrations run on their own asyncio.run() loop in a thread,
        # and httpx's connection pool cannot be shared across loops - a request
        # waiting for a connection raised "bound to a different event loop" or
        # hung to the read timeout. See loopclient.py.
        from .loopclient import LoopLocalClient
        _rt = float(cfg.backend_pool.request_timeout_seconds)
        self.http = LoopLocalClient(lambda: httpx.AsyncClient(timeout=httpx.Timeout(
            connect=5.0, read=_rt, write=_rt, pool=5.0)))

        self.pool = build_pool(cfg, self.http, db)
        self._pool_lock = asyncio.Lock()
        self.ollama_admin = OllamaAdmin(self.http, self.pool, db)
        self.openai_admin = OpenAIAdmin(self.http, self.pool, db)
        self.registry = ModelRegistry(db)
        self.personas = PersonaStore(db)
        self.mcp = MCPManager(cfg.mcp_servers, db)
        self.agents = AgentManager(cfg.agents, self.http, db)
        self.mcp.agents = self.agents
        self.tool_registry = ToolRegistry(db, self.registry, self.mcp)
        self.tool_registry.notes_source = (                  # v0.181.269
            lambda: getattr(self.config_store.config.media, "tool_notes", None) or {})
        # mcp_tool_mode "core": the Media_Gen tools a small model gets (media.core_tools)
        self.tool_registry.core_source = (
            lambda: getattr(self.config_store.config.media, "core_tools", None))
        self.meridian_usage = MeridianUsage(cfg.meridian, self.http, db)
        self.cliproxy_usage = CliproxyUsage(
            lambda: self.config_store.config.subscription_usage, self.http, db)
        self.guardrails = GuardrailEngine(cfg.guardrails, db, self.meridian_usage,
                                          pool_mode=cfg.backend_pool.mode)
        self.guardrails.cliproxy_usage = self.cliproxy_usage
        self.guardrails.config_fn = lambda: self.config_store.config
        from .budget import Ledger
        # Backend limits come from the live pool (rebuilt whenever backends are saved).
        self.ledger = Ledger(lambda: self.config_store.config.budgets, db,
                             lambda: {n: st.config for n, st in
                                      (getattr(self.pool, "backends", None) or {}).items()})
        self.guardrails.ledger = self.ledger
        self.pool.ledger = self.ledger
        from . import queue_class
        from .lanes import all_models as _all_models
        # v0.181.124: names what the event loop was doing whenever it freezes (loopwatch.py)
        from .loopwatch import LoopWatch
        def _stalled(row: dict) -> None:
            # v0.181.125: with the stack, what other threads were doing and which database
            # calls held the shared lock during the freeze (the usual cause)
            extra = ""
            if row.get("others"):
                extra += "other threads: " + "; ".join(row["others"]) + chr(10)
            slow = [c for c in list(self.db.slow_calls) if c["at"] >= row["at"] - 2]
            if slow:
                extra += "database lock: " + "; ".join(
                    f"{c['thread']} held {c['held']} s, waited {c['waited']} s: {c['what'][:90]}"
                    for c in slow[-4:]) + chr(10)
            if row.get("request"):
                extra = "request: " + row["request"] + chr(10) + extra
            self.db.log_event("warning", "stall",
                              f"router stalled for {row['seconds']} s in {row['where']}"
                              + (f" ({row['request']})" if row.get("request") else ""),
                              extra + row["stack"])
        self.loopwatch = LoopWatch(on_stall=_stalled)
        queue_class.configure(lambda: self.config_store.config.queue)
        from .capture import Capture
        from .configops import secret_values
        self.capture = Capture(lambda: self.config_store.config.training_capture,
                               Path(getattr(db, "path", data_dir() / "foundry.sqlite")).parent,
                               secrets_fn=lambda: secret_values(self))
        self.pool.capture = self.capture
        self.agents.capture = self.capture
        from . import perf_history, usage as _usage

        def _backend_kind(name):
            st = (getattr(self.pool, "backends", None) or {}).get(name)
            return None if st is None else (
                "subscription" if getattr(st.config, "is_subscription", False) else "local")
        perf_history.configure(retention=lambda: self.config_store.config.perf.retention_days,
                               backend_kind=_backend_kind)
        _usage.set_subscription_rates(lambda: self.config_store.config.perf.subscription_rates)
        _usage.set_known_secrets(lambda: secret_values(self))
        self.brain = BrainClient(cfg.agent_brain, self.http, db=db)
        self.brain.capture, self.brain.held = self.capture, self._brain_held
        self.research = ResearchAgent(
            cfg.registry.research, db, self.registry, self.mcp,
            llm=self._research_llm, available_models=lambda: list(_all_models(self.pool, every=True)))
        self.agent = AgentRunner(self.brain, self.pool, self.tool_registry,
                                 self.registry, self.guardrails, self.meridian_usage,
                                 research=self.research)
        self.semcache = SemanticCache(cfg.semantic_cache, self.http, db)
        self.agent.svc = self            # recall.py needs the index and the embedder
        from . import bench, recall as _recall
        bench.reconcile(db)              # a run the last restart cut off is not 'running'
        try:
            from . import benchprofile   # ...and neither is a profile (v0.181.212)
            benchprofile.reconcile(self)
            benchprofile.recount_stopped(self)   # once (v0.181.372)
        except Exception:                                         # noqa: BLE001
            log.exception("could not reconcile model profiles")
        _recall.catch_up_words(db)       # an index built before the word channel existed
        self.mcp_aggregator = MCPAggregator(self)
        from .media import MediaService
        self.media = MediaService(self)
        # images/audio from persona MCP tools reach the chat (tool_media.py)
        from .tool_media import ToolJobs
        self.tool_jobs = ToolJobs(self)
        self.mcp.foundry_svc = self
        from .health import HealthMonitor
        self.health = HealthMonitor(self)
        from .configops import ConfigHistory
        self.config_history = ConfigHistory(self)
        from . import proxy_trust, training_prep      # v0.181.326 (D15): users' keys noted
        proxy_trust.watch(self)
        training_prep.install(self)
        from .orchestration import WorkRegistry, set_registry
        self.work = WorkRegistry(db)
        set_registry(self.work)
        from .control_center import ControlCenter
        self.control = ControlCenter(db, secrets_fn=lambda: secret_values(self))
        from .clean_again import CleanAgain             # v0.181.430
        self.clean_again = CleanAgain(self)
        # stack-down alert, alert policy, webhook push and the daily digest
        from .alerts import AlertService
        from .alert_ways import password_of
        self.alerts = AlertService(self.control, lambda: self.config_store.config.alerts,
                                   password=lambda way: password_of(self, way))
        from .spend_alerts import SpendAlerts
        self.spend_alerts = SpendAlerts(self)
        from .history import History, NAME                       # v0.181.428
        where = str(getattr(db, "path", "") or ":memory:")
        self.history = History(db, ":memory:" if where.startswith((":memory:", "file:")) else Path(where).parent / NAME,
                               lambda: self.config_store.config.history, version=__version__,
                               keys=lambda: {c.name: c.owner for c in self.config_store.config.clients or []})
        from .usage_guard import UsageGuard                      # v0.181.403
        self.usage_guard = UsageGuard(self)
        if getattr(self, "meridian_usage", None) is not None:    # v0.181.425: whose usage is asked
            self.meridian_usage.who = self.usage_guard.reading_of
        self.pool.account_order = self.usage_guard.order
        self.ledger.usage_hold = self.usage_guard.holds_call
        from .user_limits import denial as user_denial
        self.ledger.user_limits = user_denial                    # v0.181.426
        self.ledger.usage_take = self.usage_guard.take           # v0.181.419
        from .automation_store import AutomationStore
        self.automation = AutomationStore(db)
        # the central secret store: its own file beside the DB, locked until the
        # passphrase is entered on Access → Secrets (secret_store.py)
        from .secret_store import SecretStore
        self.secret_store = SecretStore(
            Path(getattr(db, "path", data_dir() / "foundry.sqlite")).parent / "secrets.sqlite")
        # Access → Machines: enrollment codes for slot hosts (machines.py)
        from .machines import Machines, keys_saved
        self.machines = Machines(db)
        self.config_store.on_saved = getattr(self.config_store, "on_saved", [])
        self.config_store.on_saved.append(keys_saved(self))
        self.config_store.on_saved.append(self.usage_guard.saved)
        from . import connections                                # v0.181.406
        self.config_store.on_saved.append(connections.saved(self))
        from . import access_kept, user_access                   # v0.181.426
        self.config_store.on_saved.append(user_access.saved(self))
        self.config_store.held_for_old = access_kept.holder(self)
        self.config_history.tell_connections()
        self.config_store.owner_cutoffs = self.usage_guard.owner_cutoffs
        self.config_store.own_limits = self.usage_guard.own_limits
        self.config_store.keys_open = self.usage_guard.keys_open
        # the slot pool (plan 8.2): Assign to finishes a move on the coordinator's slot_release
        from .slot_pool import install as install_slot_pool
        install_slot_pool(self)
        from . import key_makers, owner_acts                     # what the watching Owner may do
        key_makers.install(self)
        owner_acts.install(self)
        from . import key_projects                               # before anything is served
        key_projects.first_start(self)
        self.config_store.on_saved.append(key_projects.saved(self))
        # operator chat (W3): threads, tool catalog, confirm cards; its model
        # calls go through this app's own /v1/chat/completions (app set in create_app)
        from .chat_engine import ChatEngine
        self.chat = ChatEngine(self)
        from .quota_gate import QuotaGate
        self.quota_gate = QuotaGate(self)
        self.ledger.gate = self.quota_gate
        ensure_eval_seed(db)
        self.evals = EvalHarness(self)
        self._eval_tasks: list[asyncio.Task] = []  # keep background runs alive
        self._bg_tasks: list[asyncio.Task] = []
        self._warmup_task: Optional[asyncio.Task] = None
        # "pending" until start_background runs (tests and FOUNDRY_DISABLE_BACKGROUND
        # never warm up: report that honestly instead of "warming").
        self.warmup: dict = {"state": "pending", "steps": {}}
        # Cached brain-health snapshot, refreshed by _brain_health_loop and on
        # demand via /admin/api/brain/health. Cached (not probed per status
        # call) so a down brain doesn't make the status endpoint hang on its
        # timeout. None = not probed yet.
        self._brain_health: dict = {"healthy": None, "checked_at": None,
                                    "provider": cfg.agent_brain.provider,
                                    "model": cfg.agent_brain.model,
                                    "model_present": None, "error": ""}

    # -- research LLM: dedicated model if configured, else the brain (§7) ------

    async def _research_llm(self, prompt: str) -> str:
        research_model = self.config_store.config.registry.research.model
        if research_model:
            try:
                # Size num_ctx to hold the whole research corpus + the JSON reply,
                # so a large corpus_char_limit actually reaches the extractor
                # instead of truncating at the backend default (Ollama only —
                # llama.cpp/OpenAI set context at launch). ~4 chars/token, plus
                # ~1024 for the prompt template and the 4096-token reply, capped
                # at the model's trained window.
                cfg = self.config_store.config.registry.research
                info = self.pool.backend_info(research_model)
                options = None
                if info and info.get("type") == "ollama":
                    # Explicit research context_window wins (source of truth, and
                    # avoids reload-thrash when the research model is shared with a
                    # persona worker); else auto-size to fit the corpus + reply.
                    if cfg.context_window and cfg.context_window > 0:
                        need = int(cfg.context_window)
                    else:
                        need = cfg.corpus_char_limit // 4 + 1024 + 4096
                    model_max = (self.registry.get(research_model) or {}).get("context_length")
                    options = {"num_ctx": min(need, int(model_max)) if model_max else need}
                from . import capture as _capture
                with _capture.purpose("research"):
                    result, backend = await self.pool.chat(
                        research_model, [{"role": "user", "content": prompt}],
                        options=options, max_tokens=4096)
                from . import telemetry
                from .usage import account_alone
                account_alone(self.db, self.registry, self.pool, research_model, backend, result,
                              "research")
                telemetry.record_call(self.db, self.registry, model=research_model,
                                      backend=backend, result=result, mode="research",
                                      max_tokens=4096)
                return result.content
            except Exception as e:
                self.db.log_event("warning", "research",
                                  f"dedicated research model {research_model} failed, "
                                  f"falling back to brain", str(e))
        return await self.brain.complete(prompt, aux=True)   # background job

    # -- discovery -> registry bridge ------------------------------------------

    def register_discovered(self) -> None:
        """Give every discovered model a registry row (provider = backend
        name), so ranking/ingest/research all have somewhere to attach.

        Cost tier is stamped at ingestion from what the backend actually is:
        ollama backends serve for free ("free" tier, zero cost fields);
        anthropic-compatible (subscription) ones are tiered by the well-known
        Claude ladder — Haiku(low) < Sonnet(medium) < Opus(high) <
        Fable/Mythos(very_high) — so ranking's "prefer the cheaper Claude tier"
        logic has something to differentiate on (was a flat "high" for all).
        Capability tags and content policy are seeded from name heuristics; the
        Research Agent refines them, manual overrides pin them (upsert_auto
        never replaces a hand-set value)."""
        import json as _json

        from .media import is_image_model
        from .registry.tagging import (content_policy_from_name,
                                       is_embedding_name, tags_from_name)
        from .usage import (CLAUDE_DEFAULT_CONTEXT, claude_cost_tier,
                            subscription_context, subscription_cost_tier)

        for s in getattr(self.pool, "backends", {}).values():
            if not s.healthy:
                continue
            for model_id in s.models:
                try:
                    # A row already refined by research/seed/manual owns its
                    # tags & content_policy — don't re-stamp name heuristics over
                    # them on every restart (that reverted real research
                    # findings). Backend FACTS (provider, cost tier, context)
                    # still refresh; source stays put (upsert_auto is monotonic).
                    existing = self.registry.get(model_id)
                    refined = bool(existing and existing.get("source") in
                                   ("research_agent", "reference_seed", "manual_override"))
                    fields: dict = {"provider": s.config.name, "display_name": model_id}
                    # Embedding-only models can't serve /api/chat — flag by name
                    # so they're never a chat candidate (the capability probe in
                    # populate_context_lengths confirms/corrects this). Only ever
                    # set to 1; never un-flags a model.
                    # Image-generation models (gpt-image-*, which CLIProxyAPI
                    # lists in /v1/models) can't chat either: same flag, so
                    # they're never a chat candidate. media.py serves them.
                    if is_embedding_name(model_id) or is_image_model(model_id):
                        fields["embedding"] = 1
                    if s.config.type == "ollama":
                        fields.update(relative_cost_tier="free",
                                      cost_per_1k_input=0.0, cost_per_1k_output=0.0)
                    elif s.config.type in ("anthropic-compatible", "anthropic-api"):
                        # Per-tier cost (Haiku<Sonnet<Opus<Fable) so ranking can
                        # prefer the cheaper Claude tier; plus a conservative
                        # context ceiling so oversized requests are gated before
                        # escalation (local windows can exceed Claude's). A
                        # manual override still wins over both.
                        fields.update(relative_cost_tier=claude_cost_tier(model_id),
                                      context_length=CLAUDE_DEFAULT_CONTEXT)
                    elif getattr(s.config, "is_subscription", False):
                        # Subscription proxy (CLIProxyAPI): GPT/Codex, Claude,
                        # Gemini behind the openai dialect. No dollar cost (plan
                        # quota), a tier so ranking prefers cheaper models, and a
                        # default window since its /v1/models carries none.
                        fields.update(relative_cost_tier=subscription_cost_tier(model_id),
                                      cost_per_1k_input=0.0, cost_per_1k_output=0.0)
                        ctx = subscription_context(model_id)
                        if ctx:
                            fields["context_length"] = ctx
                    elif s.config.type == "openai-compatible" and getattr(
                            s.config, "effective_flavor", None) in ("llamacpp", "vllm", "unsloth"):
                        # v0.181.118: a local llama.cpp / vLLM / Unsloth server is free too.
                        # Only Ollama backends were marked, so Strata's model had no cost
                        # and the brain ranked it as "unknown cost".
                        fields.update(relative_cost_tier="free",
                                      cost_per_1k_input=0.0, cost_per_1k_output=0.0)
                    if not refined:
                        tags = tags_from_name(model_id)
                        if tags:
                            fields["tags"] = _json.dumps(tags)
                        policy = content_policy_from_name(model_id)
                        if policy:
                            fields["content_policy"] = policy
                    self.registry.upsert_auto(model_id, source="discovery", **fields)
                except Exception:
                    log.exception("failed to register discovered model %s", model_id)

    async def populate_context_lengths(self) -> None:
        """Fill context_length for local Ollama models from /api/show GGUF
        metadata — a direct API fact (no research/verification needed), and the
        data completeness that lets the context-fit gate in ranked_for_category
        actually fire for local models. Only probes models still missing the
        value; once set it persists (upsert_auto fills NULLs, never clobbers a
        manual override)."""
        for s in getattr(self.pool, "backends", {}).values():
            # Ollama: GGUF metadata via /api/show. llama.cpp / vLLM: the
            # serving context (per-slot n_ctx / max_model_len) and llama.cpp's
            # declared modalities — what bounds a request on those servers.
            local_openai = (s.config.type == "openai-compatible"
                            and getattr(s.config, "effective_flavor", "") in ("llamacpp", "vllm"))
            if not s.healthy or not (s.config.type == "ollama" or local_openai):
                continue
            probe = getattr(s.protocol, "show_context_length", None)
            if probe is None:
                continue
            cap_probe = getattr(s.protocol, "show_capabilities", None)
            for model_id in list(s.models):
                meta = self.registry.get(model_id) or {}
                if not meta.get("context_length"):
                    try:
                        ctx = await probe(model_id)
                        if ctx:
                            self.registry.upsert_auto(model_id, source="discovery",
                                                      context_length=int(ctx))
                    except Exception as e:  # a probe failure must never break sync
                        log.debug("context-length probe failed for %s: %s", model_id, e)
                # Capability probe (vision/tools/thinking/insert): once, until the
                # model reports some — auto-tags vision so image-steering + client
                # capability advertising just work. Cheap; skip once populated.
                if cap_probe and not meta.get("capabilities"):
                    try:
                        caps = await cap_probe(model_id)
                        if caps and self.registry.set_capabilities(model_id, caps):
                            log.info("model %s capabilities: %s", model_id, caps)
                    except Exception as e:
                        log.debug("capability probe failed for %s: %s", model_id, e)

    def _on_pool_change(self) -> None:
        """Pool health/model-list change -> immediate Tool Sync (§4.2 cadence:
        event-driven first, periodic sweep as the safety net)."""
        self.register_discovered()
        loop = asyncio.get_running_loop()
        loop.create_task(self.tool_registry.sync(self.pool))
        loop.create_task(self.populate_context_lengths())

    # -- live rebuilds used by the admin UI --------------------------------------

    async def rebuild_pool(self) -> None:
        """The new pool is checked before it is used: until then requests go on in the old one.
        A backend that does not answer holds this up for POOL_CHECK_SECONDS at most."""
        async with self._pool_lock:              # two saves at once: the later one's pool stays
            old = self.pool
            new = build_pool(self.config_store.config, self.http, self.db)
            new.ledger = self.ledger
            new.capture = self.capture
            new.keep_states(old)
            if os.environ.get("FOUNDRY_DISABLE_BACKGROUND") != "1":
                self._pool_check = asyncio.create_task(new.start())
                await asyncio.wait({self._pool_check}, timeout=POOL_CHECK_SECONDS)
            new.keep_states(old)             # again: a call may have started meanwhile
            new.add_state_listener(self._on_pool_change)
            self.pool = new
            new.account_order = self.usage_guard.order           # v0.181.425
            self.agent.pool = new
            self.ollama_admin.pool = new
            self.openai_admin.pool = new
            self.guardrails.pool_mode = self.config_store.config.backend_pool.mode
            await old.stop()
        self.register_discovered()
        await self.tool_registry.sync(self.pool)
        await self.populate_context_lengths()
        # A backend added or re-flavored here fills profile personas that were
        # waiting for it (strict routing refuses on the placeholder until then).
        from . import profiles
        try:
            profiles.fill_placeholders(self)
        except Exception:                                          # noqa: BLE001
            log.exception("filling persona backends failed")

    def _brain_held(self, cfg) -> str:
        from .connections import router_model_held
        from .user_access import brain_shut
        return router_model_held(self.pool, cfg) or brain_shut(self, cfg)

    def rebuild_brain(self) -> None:
        self.brain = BrainClient(self.config_store.config.agent_brain, self.http,
                                 db=self.db)
        self.brain.capture, self.brain.held = self.capture, self._brain_held
        self.agent.brain = self.brain
        # New brain config — invalidate the health snapshot (unknown until the
        # next probe reflects the new endpoint/model).
        cfg = self.config_store.config.agent_brain
        self._brain_health = {"healthy": None, "checked_at": None,
                              "provider": cfg.provider, "model": cfg.model,
                              "model_present": None, "error": ""}
        try:
            asyncio.get_running_loop().create_task(self.refresh_brain_health())
        except RuntimeError:
            pass  # no loop (tests) — the background loop will catch up

    # -- background loops -----------------------------------------------------------

    async def start_background(self) -> None:
        await self.pool.start()
        self.pool.add_state_listener(self._on_pool_change)
        self.register_discovered()
        self._apply_seed()
        # One-shot cross-pass conflation reconcile — demotes identical-score
        # collisions across categories that accumulated before the cross-pass
        # guard existed (e.g. claude-opus-4-8 agentic==tool_calling). Idempotent.
        try:
            fixed = self.registry.reconcile_all_cross_category_collisions()
            if fixed:
                self.db.log_event("info", "registry",
                                  f"cross-pass conflation sweep demoted {fixed} row(s)")
            # One-shot: clear chat/named benchmark rows wrongly stamped on
            # embedding-only models (they can't serve chat).
            cleared = self.registry.clear_embedding_benchmarks()
            if cleared:
                self.db.log_event("info", "registry",
                                  f"cleared {cleared} benchmark row(s) from "
                                  f"embedding-only models")
        except Exception:
            log.exception("cross-pass conflation sweep failed")
        self.loopwatch.start()
        self._bg_tasks = [
            asyncio.create_task(self._openrouter_loop()),
            asyncio.create_task(self._tool_sync_loop()),
            asyncio.create_task(self._quota_poll_loop()),
            asyncio.create_task(self._subscription_usage_loop()),
            asyncio.create_task(self._brain_health_loop()),
            asyncio.create_task(self._pricing_loop()),
            asyncio.create_task(self._agent_health_loop()),
            asyncio.create_task(self._retention_loop()),
            asyncio.create_task(self._server_samples_loop()),
            asyncio.create_task(self._control_watchdog_loop()),
            asyncio.create_task(self.health.loop()),
            asyncio.create_task(_self_update.loop(self)),
            asyncio.create_task(_history.loop(self)),
            asyncio.create_task(_nightly.loop(self)),
        ]
        # The slow, network-bound start-up work (agent probes, MCP handshakes,
        # context lengths) must not hold the port closed: it runs after the app
        # is already serving, and /health reports its progress.
        self.warmup = {"state": "running", "started": time.time(), "steps": {}}
        self._warmup_task = asyncio.create_task(self._warmup())

    async def _warmup(self) -> None:
        steps = (("agent probe", self.agents.probe_all),
                 ("tool sync", lambda: self.tool_registry.sync(self.pool)),
                 ("context lengths", self.populate_context_lengths))
        for name, step in steps:
            t0 = time.monotonic()
            try:
                await asyncio.wait_for(step(), timeout=WARMUP_STEP_TIMEOUT)
                self.warmup["steps"][name] = {"ok": True, "seconds": round(time.monotonic() - t0, 1)}
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("startup warm-up: %s failed or timed out", name)
                self.warmup["steps"][name] = {"ok": False, "error": str(e) or type(e).__name__}
        try:
            self._apply_persona_profiles()
        except Exception:
            log.exception("persona profiles at startup failed")
        try:
            await self.refresh_brain_health()   # populate the indicator
        except Exception:
            log.exception("brain health at startup failed")
        self.research.start()
        self.warmup["state"] = "done"
        self.warmup["seconds"] = round(time.time() - self.warmup["started"], 1)
        self.db.log_event("info", "main", "startup warm-up finished")

    def _apply_persona_profiles(self) -> None:
        from . import profiles
        for pid in self.config_store.config.persona_profiles or []:
            try:
                profiles.apply(self, pid)
            except KeyError:
                self.db.log_event("warning", "profiles", f"unknown persona profile {pid!r}")
            except Exception:
                log.exception("persona profile %s failed", pid)

    async def _control_watchdog_loop(self) -> None:
        """Control center watchdog: source heartbeat expiry and unclaimed action
        expiry, on Foundry's own timer (independent of the coordinator), plus
        the control center's retention every hour."""
        n = 0
        while True:
            try:
                await asyncio.to_thread(self.control.watchdog)
                if n % 4 == 0:
                    # v0.181.386: the owner's standing goals. Its own step, before the alerts
                    # (a webhook that hangs holds what comes after it); no model, no network.
                    try:
                        from . import owner_goals
                        await asyncio.to_thread(owner_goals.tick, self)
                    except Exception:
                        log.exception("the goals check failed")
                if n % 4 == 2:
                    # v0.181.418: the Owner that watches. The look is code; a wake runs as a
                    # task of its own, so a model that thinks for long holds nothing here
                    try:
                        from . import owner_watch
                        await owner_watch.step(self)
                    except Exception:
                        log.exception("the watching Owner's look failed")
                    try:                   # v0.181.434: its big jobs go on
                        from . import owner_jobs
                        await owner_jobs.step(self)
                    except Exception:
                        log.exception("the big jobs of the watching Owner could not go on")
                try:
                    await asyncio.to_thread(self.spend_alerts.tick)
                except Exception:
                    log.exception("the look at paid calls failed")
                try:
                    # (sent from a thread of its own: a server that hangs holds up nothing here)
                    await asyncio.to_thread(self.alerts.tick, False)
                    self.alerts.send_soon()
                except Exception:
                    log.exception("alerts tick failed")
                try:
                    await asyncio.to_thread(self.clean_again.look)
                except Exception:
                    log.exception("rows to be cleaned once more could not be looked at")
                try:
                    await self.usage_guard.tick()
                except Exception:
                    log.exception("the usage check failed")
                if n % 4 == 0:
                    try:
                        from . import slot_pool                   # v0.181.375: a move that waits
                        await asyncio.to_thread(slot_pool.check_waits, self)
                    except Exception:
                        log.exception("slot move checks failed")
                    try:
                        from . import key_projects                # a coordinator's key that lacks a project
                        await asyncio.to_thread(key_projects.check, self)
                    except Exception:
                        log.exception("the coordinators' keys could not be compared with their projects")
                # hourly; the first one five minutes after a start (v0.181.131: at the
                # start it read old rows off the disk while clients were reconnecting)
                if n % 240 == FIRST_PRUNE_SECONDS // 15:
                    # v0.181.297: through the training archive gate (training_vault.py)
                    from . import training_vault
                    await asyncio.to_thread(training_vault.prune_control, self)
            except Exception:
                log.exception("control-center watchdog failed")
            n += 1
            await asyncio.sleep(15)

    async def _server_samples_loop(self) -> None:
        """Engine /metrics history (server_history.py): Strata / llama.cpp KV
        fill, slots, tokens/s and Meridian's counters, every
        perf.server_sample_seconds (0 = off)."""
        from . import server_history
        await asyncio.sleep(20)                       # let backends come up first
        while True:
            every = int(self.config_store.config.perf.server_sample_seconds or 0)
            if every > 0:
                try:
                    await server_history.sample_once(self)
                except Exception:
                    log.exception("server metrics sample failed")
            await asyncio.sleep(max(15, every) if every > 0 else 60)

    async def _retention_loop(self) -> None:
        """Keep log tables inside data_retention.days (Logs -> Data)."""
        from .datatools import prune
        from . import training_vault
        await asyncio.sleep(FIRST_PRUNE_SECONDS)
        while True:
            cfg = self.config_store.config.data_retention
            # v0.181.297: one gate per pass. A row that could be training material goes
            # only once its copy is verified on the archive; with no archive reachable
            # nothing goes (unless data_retention.prune_without_archive is on).
            gate = await asyncio.to_thread(training_vault.gate, self)
            try:
                await asyncio.to_thread(prune, self.db, cfg.days, gate)
            except Exception:
                log.exception("retention prune failed")
            try:
                from . import perf_history, server_history
                days = self.config_store.config.perf.retention_days
                await asyncio.to_thread(perf_history.prune, self.db, days)
                await asyncio.to_thread(server_history.prune, self.db, days)
            except Exception:
                log.exception("perf history prune failed")
            # v0.181.297: each prune on its own, so one failing does not skip the others
            try:
                await asyncio.to_thread(self.media.prune, gate)
            except Exception:
                log.exception("media prune failed")
            try:
                if not gate.waits:                            # v0.181.430: as the gated ones
                    await asyncio.to_thread(self.ledger.prune)
            except Exception:
                log.exception("ledger prune failed")
            try:
                tc = self.config_store.config.training_capture
                # retention_days 0 = keep forever (it meant 30 before v0.181.297)
                if tc.enabled and int(tc.retention_days or 0) > 0:
                    await asyncio.to_thread(gate.capture, self.capture.store,
                                            int(tc.retention_days))
            except Exception:
                log.exception("capture prune failed")
            try:
                if not gate.waits:
                    await asyncio.to_thread(self.work.prune,
                                            self.config_store.config.budgets.retention_days or 90)
            except Exception:
                log.exception("work prune failed")
            try:
                tc = self.config_store.config.training_capture
                from . import storage
                if tc.enabled and not storage.touches_training() and \
                        self.capture.store.sweep_due(int(tc.blob_sweep_days or 0)):
                    gate.sweep(self.capture.store)                # its own thread
            except Exception:
                log.exception("capture blob clean-up check failed")
            try:
                await asyncio.to_thread(gate.finish)
                from . import training_alerts
                await asyncio.to_thread(training_alerts.check, self)
            except Exception:
                log.exception("training data checks failed")
            try:
                from . import git_servers                         # v0.181.332: backups, reports
                await asyncio.to_thread(git_servers.check, self)
            except Exception:
                log.exception("git server checks failed")
            try:
                from . import git_repos                           # v0.181.333: mirrors
                await asyncio.to_thread(git_repos.check_mirrors, self)
            except Exception:
                log.exception("git mirror checks failed")
            try:
                # v0.181.359 (phase 8 R3): with release_copy_auto on, copy GitHub's newest
                # release and the router's own to the local source's git server (its own
                # thread). Off or not ready it copies nothing, reads nothing from GitHub and
                # clears the behind alert; each run keeps its outcome for the card. First,
                # whatever release_copy_auto says, the read-only release account's own re-check
                # (v0.181.362, release_read.hourly): it asks the git server when one is due.
                from . import release_copy
                await asyncio.wait_for(asyncio.to_thread(release_copy.auto, self),
                                       timeout=release_copy.AUTO_BOUND)
            except asyncio.TimeoutError:
                # the check goes on in its thread; the loop's other duties do not wait for it
                log.warning("release copy check still runs after %.0f s",
                            release_copy.AUTO_BOUND)
            except Exception:
                log.exception("release copy check failed")
            try:
                # v0.181.282: give the pages the prunes freed back to the disk, and warn
                # on a low disk (storage.py)
                from . import storage
                await asyncio.to_thread(storage.auto, self)
            except Exception:
                log.exception("storage check failed")
            try:
                # v0.181.411: today's reading of every machine's disk, and the alerts about them
                from . import disks
                await asyncio.to_thread(disks.tick, self)
            except Exception:
                log.exception("the machines' disks could not be looked at")
            try:
                from . import training_prep
                # v0.181.397: folders of builds that never finished go first; then records
                # are taken in, and a version is written when one is due and fits
                await asyncio.to_thread(training_prep.tidy, self)
                todo = await asyncio.to_thread(training_prep.plan, self)
                if todo["go"]:
                    # its own process; v0.181.340: off the loop (the leave-out list reads
                    # the captured rows of the users' sessions first)
                    await asyncio.to_thread(training_prep.start, self, todo["build"])
            except Exception:
                log.exception("training dataset preparation check failed")
            try:
                from . import lessons
                if lessons.due(self):
                    lessons.start(self)                           # proposes only; never applies
            except Exception:
                log.exception("lessons check failed")
            try:
                from . import recall
                if recall.due(self):
                    recall.start(self)                            # its own task on this loop
            except Exception:
                log.exception("recall index check failed")
            try:
                from . import training_archive
                if training_archive.due(self):
                    training_archive.start(self)          # its own thread; never awaited
            except Exception:
                log.exception("training archive check failed")
            try:
                await asyncio.to_thread(self.secret_store.prune,
                                        self.config_store.config.secrets.pull_log_days)
            except Exception:
                log.exception("secret pull log prune failed")
            await asyncio.sleep(max(5, int(cfg.prune_interval_minutes or 60)) * 60)

    async def refresh_brain_health(self) -> dict:
        """Probe the brain and update the cached snapshot. Called on the
        background loop, at startup, and on demand from the UI."""
        from .db import utcnow
        health = await self.brain.health()
        prev = self._brain_health.get("healthy")
        self._brain_health = {**health, "checked_at": utcnow()}
        # Feed the routing-mode gate: in auto mode an unreachable brain (or one
        # whose model isn't on its endpoint) is skipped instantly per request.
        if health.get("healthy") is False:
            self.brain.health_down = health.get("error") or "unreachable"
        elif health.get("model_present") is False:
            self.brain.health_down = f"model {health.get('model')} not on endpoint"
        else:
            self.brain.health_down = None
            self.brain._failed_at = 0.0
        # Edge-triggered Events entry so an outage is logged the moment it's
        # seen, not only when a request happens to hit the fallback path.
        if prev is not False and health.get("healthy") is False:
            self.db.log_event("error", "brain",
                              "brain health check FAILED — routing will degrade to the "
                              "static fallback rule until it recovers", health.get("error", ""))
        elif prev is False and health.get("healthy") is True:
            self.db.log_event("info", "brain", "brain recovered — health check OK")
        return self._brain_health

    async def _pricing_loop(self) -> None:
        """Scheduled automatic price refresh for the cost calculator (on unless
        switched off; interval set in the Cost tab). First check 90 s after start,
        so a restart doesn't wait an hour, then hourly; runs when due."""
        from . import pricing_update
        first = True
        while True:
            await asyncio.sleep(90 if first else 3600)
            first = False
            try:
                if pricing_update.due(self.db):
                    await pricing_update.update_prices(self.db, self.http, brain=self.brain)
            except Exception:
                log.exception("pricing update loop error")

    async def _brain_health_loop(self) -> None:
        """Periodic brain reachability check — the brain has no pool-style health
        surface of its own, so an outage was invisible until requests started
        failing (it degrades to the static fallback silently)."""
        interval = max(15, self.config_store.config.backend_pool.health_check_interval_seconds)
        while True:
            await asyncio.sleep(interval)
            try:
                await self.refresh_brain_health()
            except Exception:
                log.exception("brain health loop error")

    def _apply_seed(self) -> None:
        """Reference research seed (registry redesign item 4): fills tags,
        good_for, and estimated scores for known model families so the
        registry is useful before any research runs. Never-clobber semantics
        live in reference_seed.py; idempotent, so calling per cycle is cheap."""
        try:
            from .registry.reference_seed import apply_reference_seed
            count = apply_reference_seed(self.registry)
            if count:
                self.db.log_event("info", "registry",
                                  f"reference seed applied to {count} models")
        except Exception:
            log.exception("reference seed application failed")

    async def _openrouter_loop(self) -> None:
        while True:
            try:
                await poll_openrouter(
                    self.db, self.registry, self.http,
                    poll_hours=self.config_store.config.registry.openrouter_poll_hours)
                self._apply_seed()  # newly-ingested models get seeded on arrival
            except Exception:
                log.exception("openrouter poll loop error")
            await asyncio.sleep(3600)  # due-ness is checked inside via kv timestamp

    async def _agent_health_loop(self) -> None:
        """Re-probe external agents (Hermes) so the Agents card and the
        agent-backed personas see health / skills without a page action."""
        while True:
            await asyncio.sleep(60)
            if not self.agents.agents:
                continue
            try:
                await self.agents.probe_all()
            except Exception:
                log.exception("agent health loop error")

    async def _tool_sync_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config_store.config.tool_sync.periodic_seconds)
            try:
                await self.tool_registry.sync(self.pool)
            except Exception:
                log.exception("periodic tool sync failed")

    async def _quota_poll_loop(self) -> None:
        """Active oauth-staleness watch (Meridian's oauth quota source has
        silently gone null twice, quietly corrupting usage figures): poll the
        free read-only quota endpoint every few minutes so the flip raises an
        Events alert + UI banner the moment it happens. The alerting itself is
        edge-triggered inside MeridianUsage — this loop just guarantees a
        fetch happens even when no requests are flowing."""
        while True:
            interval = self.config_store.config.meridian.quota_poll_seconds
            if interval <= 0:
                await asyncio.sleep(60)  # disabled; re-check the knob later
                continue
            await asyncio.sleep(max(30, interval))
            try:
                from .usage import snapshot_of
                from .usage_stop import claude_backends
                for s in claude_backends(self):
                    # nobody else's reading within this interval: then it reaches the endpoint
                    await snapshot_of(self.meridian_usage, s.config, fresh=0.9 * interval)
            except Exception:
                log.exception("quota poll loop error")

    async def _subscription_usage_loop(self) -> None:
        """Keep CLIProxyAPI usage readings fresh for the dashboard even when no
        requests flow (requests read them on demand as well)."""
        while True:
            interval = self.config_store.config.subscription_usage.poll_seconds
            await asyncio.sleep(max(15, interval or 60))
            if interval <= 0:
                continue
            try:
                for s in getattr(self.pool, "backends", {}).values():
                    info = {"name": s.config.name, "url": s.config.url,
                            "flavor": s.config.effective_flavor,
                            "management_key": s.config.management_key,
                            "management_url": s.config.management_url,
                            "usage_limit_pct": s.config.usage_limit_pct}
                    if CliproxyUsage.configured(info):
                        await self.cliproxy_usage.snapshot(info, force=True)
            except Exception:
                log.exception("subscription usage poll error")

    async def shutdown(self) -> None:
        self.loopwatch.stop()
        for t in [*self._bg_tasks, self._warmup_task]:
            if t is not None:
                t.cancel()
        await self.research.stop()
        try:
            await self.mcp.close_sessions()
        except Exception:
            pass
        try:
            await self.agents.close()
        except Exception:
            pass
        await self.pool.stop()
        await self.http.aclose()
        await asyncio.to_thread(self.clean_again.stop)
        try:
            from .usage import written
            await asyncio.to_thread(written)
        except Exception:                                         # noqa: BLE001
            log.warning("some tool calls were not written before the stop")
        await asyncio.to_thread(self.history.close)
        self.db.close()


POOL_CHECK_SECONDS = 20.0      # rebuild_pool(): a backend's own check gives up after 10 to 15
FIRST_PRUNE_SECONDS = 300      # retention's first run after a start


def create_app(config_path: Optional[Path] = None,
               database_path: Optional[Path] = None) -> FastAPI:
    config_store = ConfigStore(config_path)
    # plain dict / list responses skip FastAPI's slow encoder (fastjson.py, v0.181.127)
    from . import fastjson as _fastjson
    _fastjson.install()
    # a restore staged from a backup (backup.py) goes in place before anything is opened
    from . import backup as _backup
    from . import self_update as _self_update
    from . import usage_stop as _usage_stop
    _data = Path(database_path).parent if database_path else data_dir()
    _file = Path(database_path or (_data / "foundry.sqlite"))
    _before, _again = _backup.before_restore(_data, _file, Path(config_store.path))
    try:
        restored = _backup.apply_pending(_data, Path(config_store.path).parent)
    except Exception:                                            # noqa: BLE001
        logging.getLogger("foundry_router").exception("applying the staged restore failed")
        restored = None
    cfg = config_store.load()
    logging.basicConfig(
        level=getattr(logging, cfg.logging.level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    db = Database(database_path or (data_dir() / "foundry.sqlite"))
    if restored or _again:                       # (again: the start that restored was cut off right after)
        _stops = _before["stops"]
        _usage_stop.put_back(db, _stops)         # v0.181.403: a restore ends no usage stop
        if any(k.startswith("stop:") for k, _ in _stops) and not cfg.usage_guard.enabled:
            config_store.save(lambda raw: raw.setdefault("usage_guard", {}).update(enabled=True))
        _usage_stop.keep_paid(config_store, _stops, _before["paid"])     # v0.181.406
        _self_update.after_restore(config_store, db, _before["by_itself"])
        from . import access_kept as _access_kept    # v0.181.426: and what users were given
        _prev = _data / "restore" / "previous"
        _was = _access_kept.read(_prev / "data" / _file.name, _prev / "config" / Path(config_store.path).name)
        _access_kept.note(_data, _was and {**_was, "keep_admins": _before["keep_admins"],
                                          "keep_projects": _before["keep_projects"]})
        _nightly.hold(db, restored or {})        # v0.181.434: the other router may still make the backups
    _backup.before_restore_done(_data)
    try:
        kept = _usage_stop.keep_limits(config_store, db, _data)  # v0.181.404: over an update
    except Exception:                                            # noqa: BLE001
        logging.getLogger("foundry_router").exception("the usage limits from before the update")
        kept = ["they could not be compared: look at Alerts & digest, Usage safeguards"]
    services = Services(config_store, db)
    services.restored_from = restored
    if kept:
        services.control.raise_alert(
            f"usage_limits_kept:{__version__}:{int(time.time())}", "usage", "warning",
            "The usage limits from before the update were put back", "; ".join(kept)[:900], {})

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from contextlib import AsyncExitStack
        async with AsyncExitStack() as stack:
            if os.environ.get("FOUNDRY_DISABLE_BACKGROUND") != "1":
                await services.start_background()
            # Foundry-MCP aggregator endpoints (opt-in): each session manager's
            # task group lives on the stack for the app's lifetime.
            try:
                await services.mcp_aggregator.start(app, stack)
            except Exception:
                log.exception("mcp aggregator failed to start")
            db.log_event("info", "main", "foundry-router started")
            if restored:
                db.log_event("warning", "backup",
                             f"restored from the backup made {restored.get('created')} on "
                             f"{restored.get('host')} (router v{restored.get('router_version')})")
            yield
            await services.shutdown()

    app = FastAPI(title="Foundry Router", version=__version__,
                  docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.services = services
    # CORS for the inference API only: operator paths (/admin, /control, /hooks,
    # /ui, /v1/foundry) never get it, and their cross-site writes are refused
    # (admin_origin.py, v0.181.294).
    from .admin_origin import ScopedCORS
    app.add_middleware(ScopedCORS, origins=config_store.config.server.cors_origins)
    from . import request_context as _rc
    from .client_auth import ClientAuthMiddleware
    from .request_context import RequestIdMiddleware
    # Added first = inner: client auth runs inside the request-id middleware,
    # so refusals still carry X-Request-Id.
    app.add_middleware(ClientAuthMiddleware, get_config=lambda: config_store.config,
                       get_agent_tokens=lambda: dict(_rc._agent_tokens))
    app.add_middleware(RequestIdMiddleware)
    # Added last = outermost: everything below sees the address and scheme a trusted reverse
    # proxy reports (Access → Secrets → Transport); nothing changes while none is set.
    from .proxy_trust import ProxyTrustMiddleware
    app.add_middleware(ProxyTrustMiddleware, get_config=lambda: config_store.config)

    from .usage_stop import UsageLimitRefused

    @app.exception_handler(UsageLimitRefused)
    async def _limit_refused(request, exc):                      # v0.181.403
        from fastapi.responses import JSONResponse
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=403)

    @app.exception_handler(Exception)
    async def _unhandled(request, exc):
        """An admin-API crash answers JSON naming the exception, so a UI tab
        shows what failed instead of a blank "failed to load:" (Starlette's
        default is a bare text/plain "Internal Server Error")."""
        from fastapi.responses import JSONResponse, PlainTextResponse
        from .errors import describe_exception
        if not request.url.path.startswith("/admin/api/"):
            return PlainTextResponse("Internal Server Error", status_code=500)
        return JSONResponse({"error": {"message": describe_exception(exc),
                                       "type": type(exc).__name__, "code": "internal_error"}},
                            status_code=500)

    @app.get("/health")
    async def health() -> dict:
        w = services.warmup
        return {"status": "ok", "version": __version__, "warmup": w.get("state"),
                "warming_up": w.get("state") == "running",
                "warmup_steps": w.get("steps", {}),
                # freezes of the event loop longer than 2 s (loopwatch.py)
                "stalls": services.loopwatch.summary()}

    app.include_router(facade_router)
    app.include_router(openai_router)
    app.include_router(media_router)
    app.include_router(audio_router)
    app.include_router(media_hooks_router)
    app.include_router(anthropic_router)
    app.include_router(video_router)
    from .facade.work_api import router as work_router
    app.include_router(work_router)
    from .control_api import router as control_router
    app.include_router(control_router)
    from .automation_api import router as automation_router
    from .ui.automation_routes import router as automation_ui_router
    app.include_router(automation_ui_router)
    app.include_router(automation_router)
    from .chat_api import router as chat_router
    app.include_router(chat_router)
    from .owner_watch_api import router as owner_watch_router
    app.include_router(owner_watch_router)
    from .owner_jobs_api import router as owner_jobs_router
    app.include_router(owner_jobs_router)
    services.chat.app = app
    from .ui.alerts_routes import router as alerts_router
    app.include_router(alerts_router)
    from .secrets_api import router as secrets_router
    app.include_router(secrets_router)
    from .machines import router as machines_router
    app.include_router(machines_router)
    from .git_servers import router as git_servers_router               # v0.181.332
    app.include_router(git_servers_router)
    from .slot_pool import router as slot_pool_router
    app.include_router(slot_pool_router)
    from .slot_access import router as slot_access_router
    app.include_router(slot_access_router)
    # the live dashboard's one answer (dash.py, v0.181.402)
    from .dash import router as dash_router
    app.include_router(dash_router)
    # what its detail pages ask for (dash_deep.py, v0.181.408)
    from .dash_deep import router as dash_deep_router
    app.include_router(dash_deep_router)
    # its saved layouts and what holds for every browser (v0.181.402)
    from .dash_store import router as dash_store_router
    app.include_router(dash_store_router)
    # Monitor → History: questions to the history file (history_ask.py, v0.181.432)
    from .history_ask import router as history_ask_router
    app.include_router(history_ask_router)
    # Access → Agent assignments and the lease API (agent_leases.py; plan 8.3, v0.181.309)
    from .agent_leases import router as agent_leases_router
    from .user_access_api import router as user_access_router
    app.include_router(agent_leases_router)
    app.include_router(user_access_router)                       # v0.181.426
    # v0.181.310: the budget-rule backstop and the closed backends (agent_guard.py; nothing
    # acts while agent_leases.enforce is off)
    from .agent_guard import install as install_agent_guard
    install_agent_guard(services)
    from . import access_kept as _access_kept                    # v0.181.426: over a restore, a way back
    try:
        _access_kept.apply(services, _data)
    except Exception:                                            # noqa: BLE001 (it stays noted: tried again)
        services.access_unsure = True                            # nothing is open to a user until then
        logging.getLogger("foundry_router").exception("what users may use was not compared with before")
    _access_kept.sync(services)
    from .user_access import start as start_user_access
    start_user_access(services)            # v0.181.426: whose connections, what closed at the update
    # Fleet → Setup → Recommended specs (machine_specs.py; plan 9.4, v0.181.312)
    from .machine_specs import router as machine_specs_router
    app.include_router(machine_specs_router)
    # Fleet → Setup → Releases and the open release source (releases.py; phase 8 R1, v0.181.357)
    from .releases import router as releases_router
    app.include_router(releases_router)
    # Overview -> Update (self_update.py, v0.181.404)
    from .self_update import router as update_router
    app.include_router(update_router)
    # Access → Users, /ui/login and /auth/* (users.py; plan 10.1-10.2, v0.181.315)
    from .users import router as users_router
    app.include_router(users_router)
    from .owners import router as owners_router                       # v0.181.316
    app.include_router(owners_router)
    from .owner_settings import router as owner_settings_router       # v0.181.318
    app.include_router(owner_settings_router)
    from .player_walk import router as player_walk_router             # v0.181.373
    app.include_router(player_walk_router)
    from .pictures import router as pictures_router                   # v0.181.373
    app.include_router(pictures_router)
    from .account import router as account_router                     # v0.181.319
    app.include_router(account_router)
    from .my_machines import router as my_machines_router             # v0.181.323
    app.include_router(my_machines_router)
    from .my_slots import router as my_slots_router                   # v0.181.325
    app.include_router(my_slots_router)
    from .my_secrets import router as my_secrets_router               # v0.181.338
    app.include_router(my_secrets_router)
    from .my_usage import router as my_usage_router                   # v0.181.326
    app.include_router(my_usage_router)
    from .my_access import router as my_access_router                 # v0.181.426
    app.include_router(my_access_router)
    from .new_game import router as new_game_router                   # v0.181.321
    app.include_router(new_game_router)
    from .fleet import router as fleet_router
    app.include_router(fleet_router)
    from .provider_keys import router as provider_keys_router
    app.include_router(provider_keys_router)
    from .backup import router as backup_router
    app.include_router(backup_router)
    from .nightly_api import router as nightly_router                 # v0.181.434
    app.include_router(nightly_router)
    from .a2a_routes import router as a2a_router
    app.include_router(a2a_router)
    from .ui.setup_wizard import router as setup_wizard_router
    app.include_router(setup_wizard_router)
    app.include_router(ui_router)
    return app
