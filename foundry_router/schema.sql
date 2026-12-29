-- Foundry Router SQLite schema.
-- Applied idempotently on every startup (CREATE TABLE IF NOT EXISTS), so this
-- file doubles as lightweight migrations for a v1: additive changes go here.
-- Starter personas are seeded from Python (db.py) so seeding logic can be
-- INSERT-OR-IGNORE and never clobber user edits.

-- §4.4 Model Registry ---------------------------------------------------------

CREATE TABLE IF NOT EXISTS models (
  id TEXT PRIMARY KEY,              -- e.g. "anthropic/claude-fable-5" or "qwen3.6:27b"
  display_name TEXT,
  provider TEXT,                    -- backend name that serves it, e.g. "meridian" | "openrouter" | "truenas-ollama"
  context_length INTEGER,
  cost_per_1k_input REAL,           -- NULL for subscription-based (Meridian) models
  cost_per_1k_output REAL,
  relative_cost_tier TEXT,          -- "low" | "medium" | "high" | "very_high"
  reasoning_style TEXT,             -- free-text summary from the Research Agent
  good_for TEXT,                    -- free-text, from Research Agent
  benefits_from_explicit_prompting INTEGER DEFAULT 0,  -- 1 => refine_prompt worth invoking for this target
  tags TEXT,                        -- JSON list of capability tags: coding, vision, tool-calling,
                                    -- reasoning, creative-writing, long-context. Seeded from name
                                    -- heuristics at discovery, refined by the Research Agent.
  content_policy TEXT,              -- "permissive" (uncensored/abliterated local models, detected
                                    -- from naming, confirmable via manual override) | "standard" | NULL
  research_status TEXT,             -- "queued" | "running" | "ok" | "failed" — surfaced in the UI so
                                    -- research never fails silently
  research_note TEXT,               -- human-readable outcome/error for the status above
  enabled INTEGER DEFAULT 1,        -- governance switch, independent of reachability: 0 excludes the
                                    -- model from ranking AND tool generation entirely
  tool_calls_ok INTEGER DEFAULT 0,  -- empirical tool-calling reliability counters, updated from live
  tool_calls_failed INTEGER DEFAULT 0,  -- traffic (a model can claim tool support and still misbehave)
  eval_tps_avg REAL,                -- observed WARM tokens/sec (running mean), from Ollama eval_duration
  eval_samples INTEGER DEFAULT 0,   -- calls behind eval_tps_avg (confidence scales with this)
  cold_load_ms_avg REAL,            -- informational only: typical cold-load time (Ollama load_duration);
  cold_load_samples INTEGER DEFAULT 0,  -- NEVER mixed into a quality/speed score — pool-contention noise
  adequacy_ok INTEGER DEFAULT 0,    -- outcome-judge verdicts on this model's answers (observed quality):
  adequacy_failed INTEGER DEFAULT 0,--   ok/failed roll into an `adequacy` benchmark, confidence-scaled
  calls_ok INTEGER DEFAULT 0,       -- call-level reliability: usable output vs failure/timeout/empty;
  calls_failed INTEGER DEFAULT 0,   --   used as a within-tier score MULTIPLIER (penalty), not a booster
  last_updated TEXT,
  source TEXT                       -- "openrouter_api" | "research_agent" | "discovery" | "manual_override"
);

CREATE TABLE IF NOT EXISTS model_benchmarks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  model_id TEXT REFERENCES models(id),
  category TEXT,                    -- "coding" | "reasoning" | "general_chat" | "tool_calling" | "agentic"
  score REAL,                       -- normalized 0-100
  score_type TEXT,                  -- "measured" | "estimated"
  source_type TEXT,                 -- "vendor" | "independent" | "community_report" | "manual_override"
  source_url TEXT,
  confidence REAL,                  -- 0-1
  last_updated TEXT
);

CREATE INDEX IF NOT EXISTS idx_benchmarks_model ON model_benchmarks(model_id, category);

-- Named, real, independently-verifiable benchmark results (SWE-Bench Verified,
-- MMLU-Pro, BFCL, Chatbot Arena, ...), kept SEPARATE from model_benchmarks on
-- purpose: these have heterogeneous, real scales (0-100 pass rate vs ELO vs raw
-- problem count) that must NOT be silently coerced into the router's internal
-- 0-100 composite. They are not a ranking category (most models have most of
-- them missing — sparse); they serve as an explicit within-tier TIEBREAKER when
-- composite scores are near-equal (see ranked_for_category). scale='percent'
-- rows participate in tiebreaks; elo/count/score are stored but flagged out.
CREATE TABLE IF NOT EXISTS model_named_benchmarks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  model_id TEXT REFERENCES models(id),
  benchmark_name TEXT,              -- canonical, e.g. "SWE-Bench Verified"
  category TEXT,                    -- router category this benchmark speaks to (coding/reasoning/...)
  score REAL,                       -- as reported, on the benchmark's own scale
  scale TEXT,                       -- "percent" | "elo" | "count" | "score"
  source_url TEXT,
  measured_date TEXT,               -- when the eval was run, if the source says (else NULL)
  source TEXT DEFAULT 'research',   -- 'research' | 'manual' — manual entries are never clobbered by a research pass
  last_updated TEXT
);

CREATE INDEX IF NOT EXISTS idx_named_bench_model ON model_named_benchmarks(model_id, category);

-- §4.8 Personas ---------------------------------------------------------------

CREATE TABLE IF NOT EXISTS personas (
  virtual_name TEXT PRIMARY KEY,    -- advertised via /api/tags
  description TEXT,
  benchmark_category TEXT,          -- which model_benchmarks category to weight
  local_bias_strength TEXT,         -- "strong" | "moderate" | "cost_aware_default"
  escalation_triggers TEXT,         -- JSON list of trigger conditions (free-text, fed to the brain prompt)
  preferred_mcp_tools TEXT,         -- JSON list of MCP server/tool names to surface for this persona
  guardrail_overrides TEXT,         -- JSON object overriding global guardrail fields
  pinned_models TEXT,               -- JSON ordered list: models boosted (not hard-required)
                                    -- to the top of this persona's candidate list; guardrail/
                                    -- quota denial falls through to the next pin, then the pool
  execution_mode TEXT,              -- NULL/"agent" = generic brain loop | "pipeline" = the
                                    -- Prepare->Execute->Check coding pipeline (§ coding spec)
  brain_handles_tools INTEGER DEFAULT 0,  -- 0 (default) = the selected WORKER owns the MCP tool
                                    -- loop for this persona's requests; 1 = old brain-mediated tool
                                    -- handling (the brain runs searxng/crawl4ai etc. itself)
  pipeline_check_enabled INTEGER DEFAULT 1,  -- pipeline mode: paid review of local output
  outcome_judge TEXT,               -- NULL = off | "paid" | "local_large" | "brain" — after a
                                    -- local answer, this judge decides adequate/escalate
  required_tags TEXT,               -- JSON list: when any candidate carries one of these tags,
                                    -- the candidate list is FILTERED to tag matches (Foundry-Vision)
  prefer_permissive INTEGER DEFAULT 0,  -- content_policy=permissive: prefer (this persona) vs the
                                    -- default avoid (permissive/uncensored models are for content other
                                    -- models refuse, not a general-quality choice) — see ranked_for_category
  context_window INTEGER,           -- admin-set override: tells clients (AnythingLLM, etc.) the
                                    -- max token budget to assume for this virtual persona;
                                    -- overrides the auto-detected MAX of routable workers
  selection_weights TEXT,           -- optional JSON overriding the multi-signal ranking weights for this
                                    -- persona, e.g. {"latency": 0.4} for a speed-sensitive workload
  enabled INTEGER DEFAULT 1,
  created_at TEXT,
  updated_at TEXT
);

-- §4.2 Tool Sync manual overrides ---------------------------------------------
-- The one manual action the Web UI supports on tools: disabling an
-- auto-discovered tool. Persisted here so it survives future sync cycles.

CREATE TABLE IF NOT EXISTS tool_overrides (
  tool_name TEXT PRIMARY KEY,
  disabled INTEGER DEFAULT 1,
  updated_at TEXT
);

-- §4.9 Usage log (item 6) -------------------------------------------------------

CREATE TABLE IF NOT EXISTS request_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,                          -- ISO8601 UTC
  persona TEXT,
  client_model TEXT,                -- raw model name the client asked for
  mode TEXT,                        -- "agent" | "direct" | "passthrough" | "fallback"
  summary TEXT,                     -- first ~200 chars of the user message
  models_used TEXT,                 -- JSON list of {model, backend, prompt_tokens, completion_tokens, est_cost_usd}
  tool_calls TEXT,                  -- JSON list of {tool, server, duration_ms, ok, error?} — every MCP
                                    -- invocation the request made (visibility: which requests actually
                                    -- used searxng/crawl4ai, and what failed where)
  steps INTEGER,
  duration_ms INTEGER,
  guardrail_events TEXT,            -- JSON list of guardrail firings
  est_cost_usd REAL DEFAULT 0,      -- summed metered cost for spend-cap accounting
  status TEXT,                      -- "ok" | "error" | "asked_user"
  error TEXT
);

CREATE INDEX IF NOT EXISTS idx_request_log_ts ON request_log(ts);

-- Per-model-call PERFORMANCE HISTORY -------------------------------------------
-- One row per completed model call, capturing every response metric we can pull
-- from llama.cpp/Ollama, so the dashboard can chart throughput / speculative
-- acceptance / KV-cache reuse over a multi-day run and correlate them against
-- context fill (prompt_tokens). This is the time-series behind the Performance
-- tab; the `models` table keeps only rolling averages, which can't show WHEN
-- something started degrading. Pruned to a retention window (see perf_history).
CREATE TABLE IF NOT EXISTS perf_samples (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,                          -- ISO8601 UTC of completion
  model TEXT,
  backend TEXT,
  persona TEXT,
  mode TEXT,                        -- "agent" | "direct" | "passthrough" | ...
  prompt_tokens INTEGER,            -- context fill at this turn (KV occupancy proxy)
  completion_tokens INTEGER,
  cached_tokens INTEGER,            -- prompt tokens served from the KV prefix cache
  draft_n INTEGER,                  -- speculative-decoding tokens proposed
  draft_n_accepted INTEGER,         -- ...and verified/kept by the target
  decode_tps REAL,                  -- output tokens / decode time
  prefill_tps REAL,                 -- prompt tokens / prefill time
  decode_ms REAL,                   -- decode wall time
  prefill_ms REAL,                  -- prefill wall time (~TTFT warm)
  ttft_ms REAL,                     -- measured time-to-first-token (streaming only)
  eff_tps REAL,                     -- output tokens / end-to-end wall time
  wall_ms INTEGER,                  -- total request wall time
  cache_hit_pct REAL,               -- cached_tokens / prompt_tokens * 100
  spec_accept_pct REAL,             -- draft_n_accepted / draft_n * 100
  finish_reason TEXT,
  run_label TEXT,                   -- operator tag (e.g. "2x2080ti-22gb") for before/after comparison
  timing_src TEXT,                  -- "server" | "estimated" | "burst" | "" — where the durations came from
  prefill_tokens INTEGER,           -- prompt tokens actually prefilled (excl. cache hits)
  reasoning_tokens INTEGER,         -- hidden thinking tokens inside completion_tokens
  load_ms REAL,                     -- cold model-load time this call (NULL when warm)
  headers_ms REAL,                  -- request sent -> response headers (streaming llama.cpp)
  start_ms REAL,                    -- request sent -> engine started processing the prompt
  tcp_retrans INTEGER,              -- TCP segments resent during this request (packet loss)
  tcp_rwnd_ms REAL,                 -- ms the upload stalled on the server's full receive window
  client_gap_ms REAL,               -- previous reply finished -> this request arrived (client/tool time)
  client_tool TEXT,                 -- tool(s) the client was running in that gap
  router_ms REAL,                   -- arrival at Foundry -> sent to the backend
  arrived_at TEXT,                  -- system clock (UTC): request arrived at Foundry
  sent_at TEXT,                     -- system clock: sent to the backend
  first_token_at TEXT,              -- system clock: first token back
  prev_reply_at TEXT,               -- system clock: previous reply in this conversation finished
  clock_diff_ms REAL                -- stopwatch vs system clock disagreement for this call
);

CREATE INDEX IF NOT EXISTS idx_perf_samples_ts ON perf_samples(ts);
CREATE INDEX IF NOT EXISTS idx_perf_samples_model_ts ON perf_samples(model, ts);

-- Paid-service token pricing, for the "what would this run have cost on a paid
-- API?" calculator. Editable in the UI (seeded with current public rates); the
-- point is a semi-close local-vs-cloud comparison, not billing-grade accuracy.
-- Rates are USD per 1,000,000 tokens.
CREATE TABLE IF NOT EXISTS service_pricing (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE,                 -- "Claude Opus 4.8", "GPT-5.6", ...
  input_per_1m REAL,                -- USD / 1M input (prompt) tokens
  output_per_1m REAL,               -- USD / 1M output (completion) tokens
  cached_input_per_1m REAL,         -- USD / 1M cached (prompt-cache hit) input tokens; NULL = no cache discount
  enabled INTEGER DEFAULT 1,        -- include in the comparison
  notes TEXT,
  updated_at TEXT,
  locked INTEGER DEFAULT 0,         -- 1 = never touched by the automatic price update
  source TEXT,                      -- "seed" | "manual" | "openrouter"
  source_id TEXT,                   -- matched OpenRouter model id (remembered for next update)
  last_checked TEXT                 -- last automatic price check
);

-- §4.9 Troubleshooting/error log (item 7) ---------------------------------------

CREATE TABLE IF NOT EXISTS event_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  level TEXT,                       -- "info" | "warning" | "error"
  source TEXT,                      -- "backend_pool" | "brain" | "tool_sync" | "research" | "guardrails" | ...
  message TEXT,
  detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_event_log_ts ON event_log(ts);

-- §4.7 Subscription-window consumption (Claude via Meridian) -------------------
-- Dollars are the wrong unit for subscription models: tokens against the
-- 5-hour/weekly window are what deplete. Our own historical record, not just
-- Meridian's live snapshot at any moment.

CREATE TABLE IF NOT EXISTS claude_usage_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  model TEXT,                       -- claude tier actually called
  backend TEXT,
  prompt_tokens INTEGER,
  completion_tokens INTEGER
);

CREATE INDEX IF NOT EXISTS idx_claude_usage_ts ON claude_usage_log(ts);

-- Output-quality tracking (feedback/quality spec, Phase 1) ---------------------
-- Everything downstream (review pass, eval harness, insight digest) writes into
-- or reads from these; they go first so the data accumulates from day one.

CREATE TABLE IF NOT EXISTS response_feedback (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  request_log_id INTEGER,           -- best-effort link to request_log (nullable:
                                    -- API feedback may not identify a request)
  persona TEXT,
  model TEXT,                       -- model that produced the answer, if known
  rating INTEGER,                   -- +1 (thumbs up) / -1 (thumbs down)
  comment TEXT,
  source TEXT                       -- 'gui' (router UI) | 'api' (POST /v1/feedback)
);

CREATE INDEX IF NOT EXISTS idx_feedback_ts ON response_feedback(ts);

-- Durable per-event MCP tool-call record. request_log.tool_calls (JSON per
-- request) answers "what did THIS request do"; this table answers the
-- aggregate questions — per-caller-model/per-tool reliability over time —
-- that were previously only visible via fallback logging.
CREATE TABLE IF NOT EXISTS tool_call_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  persona TEXT,
  caller TEXT,                      -- 'brain' or the worker model id that issued the call
  server TEXT,
  tool TEXT,
  ok INTEGER,
  duration_ms INTEGER,
  error TEXT,
  arguments TEXT,                   -- JSON of the call's arguments. For a code-
                                    -- execution server this captures the actual
                                    -- submitted code — the best audit trail in
                                    -- the system, per the code-sandbox spec.
  executed_code INTEGER DEFAULT 0   -- 1 = this call ran on an executes_code server
);

CREATE INDEX IF NOT EXISTS idx_tool_call_log_ts ON tool_call_log(ts);
CREATE INDEX IF NOT EXISTS idx_tool_call_log_caller ON tool_call_log(caller, tool);

-- Review-pass outcomes (schema ready ahead of Phase 2's tiered review).
CREATE TABLE IF NOT EXISTS review_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  persona TEXT,
  trigger_reason TEXT,              -- 'review_enabled' | 'prefilter_flagged' | ...
  review_model TEXT,
  corrected INTEGER,                -- 1 = the delivered answer was changed by review
  verdict TEXT,                     -- short judge verdict / reviewer notes
  duration_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_review_log_ts ON review_log(ts);

-- Eval harness (quality spec Phase 4) ------------------------------------------
-- A fixed, EDITABLE set of representative prompts per category, shape-checked
-- (not exact-match) and optionally LLM-judged; scores accumulate per persona
-- over time so trend lines are visible, not just before/after snapshots.

CREATE TABLE IF NOT EXISTS eval_prompts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  category TEXT,                    -- "coding" | "chat" | "research" | "rag"
  prompt TEXT,
  checks TEXT,                      -- JSON list of shape checks, e.g.
                                    -- ["code_block","no_refusal","min_length:100",
                                    --  "cites_source","valid_json","mentions:1912"]
  enabled INTEGER DEFAULT 1,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS eval_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  persona TEXT,
  judge_model TEXT,                 -- '' = shape checks only (judge skipped/denied)
  prompts_run INTEGER,
  shape_pass_rate REAL,             -- 0-1
  avg_judge_score REAL,             -- 0-10, NULL when no judge scored anything
  note TEXT,
  status TEXT                       -- "running" | "done" | "failed"
);

CREATE INDEX IF NOT EXISTS idx_eval_runs_persona ON eval_runs(persona, ts);

CREATE TABLE IF NOT EXISTS eval_results (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER REFERENCES eval_runs(id),
  prompt_id INTEGER,
  prompt TEXT,                      -- copied so history survives prompt edits
  response_chars INTEGER,
  shape_pass INTEGER,
  shape_detail TEXT,                -- per-check outcomes, human-readable
  judge_score REAL,
  error TEXT,                       -- why this prompt got no answer, when it got none
  judge_notes TEXT,
  duration_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_eval_results_run ON eval_results(run_id);

-- A campaign: the same prompts, repeated, across several personas, so the
-- scoreboard can rank them into tiers instead of reading one run at a time
-- (evalboard.py)
CREATE TABLE IF NOT EXISTS eval_campaigns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  name TEXT,
  personas TEXT,                    -- JSON list
  repeats INTEGER,                  -- runs per persona; >1 measures repeatability
  categories TEXT,                  -- JSON list, [] = each persona's default
  judge_model TEXT,
  status TEXT                       -- running | done | stopped | failed
);

-- One pairwise comparison, judged in BOTH orders (judgeproto.py). A row is
-- written per prompt per pair, so a disagreement between the orders stays
-- visible instead of being averaged into a tie rate.
CREATE TABLE IF NOT EXISTS eval_pairs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  campaign_id INTEGER,
  judge_model TEXT,
  left_persona TEXT,
  right_persona TEXT,
  prompt_id INTEGER,
  prompt TEXT,
  winner TEXT,                      -- a persona name, 'tie', or '' = no verdict
  flip INTEGER,                     -- 1 = the two orders disagreed
  matched INTEGER,                  -- 1 = the two answers were length-matched
  left_chars INTEGER,
  right_chars INTEGER,
  notes TEXT
);

CREATE INDEX IF NOT EXISTS idx_eval_pairs_campaign ON eval_pairs(campaign_id, ts);

-- Semantic response cache (quality spec Phase 3) -------------------------------
-- Embeddings are little-endian float32 BLOBs (the format sqlite-vec's
-- vec_distance_cosine consumes directly when the extension loads; the Python
-- fallback reads the same bytes). Vectors are L2-normalized at store time.

CREATE TABLE IF NOT EXISTS semantic_cache (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  persona TEXT,
  category TEXT,                    -- persona benchmark_category at store time (TTL policy key)
  prompt TEXT,                      -- the user message that produced the answer
  answer TEXT,
  embedding BLOB,
  dim INTEGER,
  ttl_seconds INTEGER,
  hits INTEGER DEFAULT 0,
  last_hit TEXT
);

CREATE INDEX IF NOT EXISTS idx_semcache_persona ON semantic_cache(persona, category);

-- Recall: past work that passed, indexed by what was asked (recall.py) ---------
-- Same float32 BLOB format and the same embedding endpoint as semantic_cache.
-- `case_id` identifies the piece of work, so a rebuild adds without duplicating.

CREATE TABLE IF NOT EXISTS recall_entries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  case_id TEXT UNIQUE,              -- task/session/turn the work came from
  task_id TEXT,
  tier TEXT,                        -- verified | ok | ... (the label the work earned)
  tags TEXT,                        -- JSON list
  tools TEXT,                       -- JSON list of tool names the work used
  request TEXT,                     -- what was asked, as it was asked
  gist TEXT,                        -- the same with the corpus boilerplate stripped: embedded
  solution TEXT,                    -- what was done about it
  embedding BLOB,
  dim INTEGER
);

CREATE INDEX IF NOT EXISTS idx_recall_tier ON recall_entries(tier, dim);

-- The boilerplate the last build found (normalized lines). Kept so a query is
-- stripped the same way the index was, which is the only way the two compare.

CREATE TABLE IF NOT EXISTS recall_boilerplate (
  line TEXT PRIMARY KEY
);

-- The same entries, searchable by their WORDS. An embedding blurs an identifier
-- like EN-BADGER or mesh_report.json into "asset-ish"; a word match nails it, and
-- the two channels miss different things, so both run and the rankings are fused.

CREATE VIRTUAL TABLE IF NOT EXISTS recall_fts USING fts5(entry_id UNINDEXED, body);

-- Which rules and which past work a conversation has in its prompt (prompt_kept.py): names
-- only, so that every later call gets the same words in the same place.

CREATE TABLE IF NOT EXISTS prompt_kept (
  conv TEXT NOT NULL,               -- hash of the caller, the persona and the conversation
  kind TEXT NOT NULL,               -- rules | past | turn (past work in front of a later question)
                                    -- | open (the search for the first question failed)
  turn TEXT NOT NULL,               -- hash of the question it was chosen for
  items TEXT,                       -- JSON [[lesson id]] or [[case_id, similarity, grade]]
  room INTEGER,                     -- characters the block may have
  task INTEGER DEFAULT 0,           -- 1: a client with its own tools; it is not searched again
  base TEXT DEFAULT '',             -- the row was taken over from this conv (one without an answer yet)
  ts TEXT,
  used REAL,
  PRIMARY KEY (conv, kind, turn)
);

CREATE INDEX IF NOT EXISTS idx_prompt_kept_used ON prompt_kept(used);

-- Lessons: the mistakes that recur, as rules the operator approved (lessons.py) -
-- lesson_findings is the embedding cache, so mining again only embeds what is new.
-- `anchor` is the newest finding of the cluster the lesson was mined from, which is
-- what keeps the operator's decision attached to it across a re-mine.

CREATE TABLE IF NOT EXISTS lesson_findings (
  finding_id TEXT PRIMARY KEY,      -- source + task + text, hashed
  ts TEXT,
  source TEXT,                      -- check | review | human | gate | vision | critique
  severity TEXT,
  task_id TEXT,
  text TEXT,
  gist TEXT,                        -- the finding with the corpus boilerplate stripped
  embedding BLOB,
  dim INTEGER
);

CREATE TABLE IF NOT EXISTS lessons (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  anchor TEXT UNIQUE,               -- the finding the cluster is named after
  rule TEXT,                        -- the operator's wording; what goes in the prompt
  draft TEXT,                       -- a model's suggested wording, never used as-is
  seen INTEGER,                     -- findings in the cluster
  tasks TEXT,                       -- JSON list of task ids it bit
  sources TEXT,                     -- JSON list
  examples TEXT,                    -- JSON list of real finding texts
  first_seen TEXT,
  last_seen TEXT,
  state TEXT,                       -- proposed | active | rejected
  scope TEXT DEFAULT '',            -- task-id patterns it applies to; '' is everywhere
  decided_by TEXT,
  decided_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_lessons_state ON lessons(state, seen);

-- Misc durable key/value state (last poll timestamps, etc.) --------------------

CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value TEXT
);

-- Every MCP tool call that passes through Foundry, whoever made it: the brain,
-- a worker's tool loop, direct-mode (client + persona tools), the Foundry-MCP
-- aggregator (external clients like AnythingLLM), the research agent, the
-- gateway admin. One row per call — the data behind the MCP Metrics tab.
CREATE TABLE IF NOT EXISTS mcp_call_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  source TEXT,              -- brain | worker | direct | aggregator | research | gateway | other
  caller TEXT,              -- persona / aggregator scope / model that owned the loop
  client TEXT,              -- external client (User-Agent) when known
  server TEXT,
  tool TEXT,
  ok INTEGER,
  duration_ms INTEGER,      -- total, incl. pacing + retries
  connect_ms INTEGER,       -- session setup (0 when a pooled session was reused)
  pace_ms INTEGER,          -- time spent waiting on the server's pace_seconds
  attempts INTEGER,         -- 1 + 429 retries
  rate_limited INTEGER,
  timed_out INTEGER,
  session TEXT,             -- "reused" | "new" | "per-call"
  error TEXT,
  args_chars INTEGER,
  result_chars INTEGER,
  result_tokens INTEGER,    -- ~chars/4: what the result costs in model context
  content_types TEXT,       -- e.g. "text,image"
  request_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_mcp_call_log_ts ON mcp_call_log(ts);
CREATE INDEX IF NOT EXISTS idx_mcp_call_log_tool ON mcp_call_log(server, tool, ts);

-- External agent runs (Hermes Agent): one row per task, whether the agent was
-- used as a tool (<agent>_run) or as a persona's backend.
CREATE TABLE IF NOT EXISTS agent_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  agent TEXT,
  mode TEXT,                -- tool | backend
  caller TEXT,              -- persona / aggregator scope / client
  run_id TEXT,              -- the agent's own run id, when it has one
  session_id TEXT,
  status TEXT,              -- running | completed | failed | cancelled | timeout | handed_off
  duration_ms INTEGER,
  ttft_ms INTEGER,
  tool_calls INTEGER,       -- tools the AGENT ran inside this task
  tools_used TEXT,          -- comma list of those tool names
  prompt_tokens INTEGER,
  completion_tokens INTEGER,
  cache_read_tokens INTEGER,
  model TEXT,               -- the model the agent itself ran on
  input_chars INTEGER,
  output_chars INTEGER,
  error TEXT
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_ts ON agent_runs(ts);

-- Turn assist (rule-based supervisor / pre-judge / auditor / advisor for coding
-- clients). One row per router intervention — the record of what Foundry did
-- to a conversation, and the raw material for fine-tuning data (a trigger
-- excerpt paired with the intervention text).
CREATE TABLE IF NOT EXISTS interventions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  conversation_key TEXT,
  persona TEXT,
  model TEXT,
  request_id TEXT,
  kind TEXT,                -- supervisor_loop | prejudge_block | prejudge_fix | dedupe | roblox |
                            -- audit_lint | audit_accept | audit_reject | advisor | auto_advice |
                            -- blocked | fallback_refused | frontier_denied
  mode TEXT,                -- observe | nudge | enforce | ...
  detail TEXT,              -- what was found / the rule hit
  intervention TEXT,        -- the text the model (or user) received
  excerpt TEXT,             -- what triggered it (tool result / report tail)
  frontier_model TEXT,
  prompt_tokens INTEGER,
  completion_tokens INTEGER,
  next_action TEXT,         -- the model's next reply after this intervention
  next_ts TEXT
);
CREATE INDEX IF NOT EXISTS idx_interventions_conv ON interventions(conversation_key, ts);
CREATE INDEX IF NOT EXISTS idx_interventions_ts ON interventions(ts);

-- One row per assisted request: this turn's new tool calls / errors and the
-- context size, so the scoreboard can show errors per 100 calls by context zone.
CREATE TABLE IF NOT EXISTS assist_turns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  conversation_key TEXT,
  persona TEXT,
  model TEXT,
  sprint TEXT,              -- sprint id parsed from the kickoff message, if any
  context_tokens INTEGER,   -- estimate of what the client sent
  new_calls INTEGER,
  new_errors INTEGER,
  total_calls INTEGER,
  think TEXT,               -- the thinking level this request actually ran with
  think_why TEXT,
  output_tokens INTEGER,
  prompt_tokens INTEGER,    -- full prompt of the last model call this request
  cached_tokens INTEGER,    -- of it, served from the server's KV cache
  prefill_ms REAL,          -- prompt-processing time summed over this request's calls
  cache_miss INTEGER,       -- 1 = a >20K-token prompt was mostly re-read (cached < 50%)
  cache_cause TEXT          -- conversation_start | guard_trim | think_change | compaction | unknown
);
CREATE INDEX IF NOT EXISTS idx_assist_turns_conv ON assist_turns(conversation_key, ts);
CREATE INDEX IF NOT EXISTS idx_assist_turns_ts ON assist_turns(ts);

-- Image generation/editing jobs (media.py). Input images are never stored;
-- outputs live under <data dir>/media/<id>/ and are pruned with the row.
CREATE TABLE IF NOT EXISTS media_jobs (
  id TEXT PRIMARY KEY,               -- img_<16 hex>
  created_at TEXT,
  created_ts REAL,                   -- epoch seconds (budget windows)
  started_ts REAL,
  finished_ts REAL,
  op TEXT,                           -- generate | edit | tool (persona MCP tool output) | tool_job
  status TEXT,                       -- queued | running | succeeded | failed | cancelled
  model TEXT,
  backend TEXT,
  persona TEXT,
  client_id TEXT,
  session_id TEXT,
  task_id TEXT,
  idem_key TEXT,                     -- k:<client key> or h:<request hash>
  params TEXT,                       -- JSON: prompt, size, quality, ... input hashes
  attempts INTEGER DEFAULT 0,
  charged INTEGER DEFAULT 0,         -- 1 = the request reached the backend (counts toward the budget)
  error TEXT,
  error_code TEXT,
  error_status INTEGER,
  artifacts TEXT,                    -- JSON list
  usage TEXT,                        -- JSON as the backend reported it
  duration_ms REAL,
  result_text TEXT                   -- tool_job: the tool's text result
);
CREATE INDEX IF NOT EXISTS idx_media_jobs_ts ON media_jobs(created_ts);
CREATE INDEX IF NOT EXISTS idx_media_jobs_key ON media_jobs(client_id, idem_key);

-- Budget ledger (budget.py): one row per model call (reserved before the call,
-- settled after with actual tokens), plus denials. Shared by every client.
CREATE TABLE IF NOT EXISTS usage_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL,                           -- epoch seconds
  request_id TEXT,
  client_id TEXT,
  session_id TEXT,
  task_id TEXT,
  parent_task_id TEXT,
  persona TEXT,
  backend TEXT,
  model TEXT,
  account TEXT,                      -- backend:provider for subscription backends
  paid INTEGER DEFAULT 0,
  status TEXT,                       -- reserved | settled | error | released | denied | observed
  est_tokens INTEGER DEFAULT 0,
  input_tokens INTEGER,
  output_tokens INTEGER,
  rule TEXT,                         -- denials: the rule (or "paused")
  detail TEXT,
  settled_ts REAL
);
CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events(ts);
CREATE INDEX IF NOT EXISTS idx_usage_events_session ON usage_events(session_id);
CREATE INDEX IF NOT EXISTS idx_usage_events_task ON usage_events(task_id);

-- Pause switches: scope = account | backend | persona | client.
CREATE TABLE IF NOT EXISTS budget_pauses (
  scope TEXT,
  value TEXT,
  paused_at TEXT,
  note TEXT,
  PRIMARY KEY (scope, value)
);

-- Config history (configops.py): every saved config.yaml state. The raw YAML
-- keeps ${VAR} references as written; it is shown and diffed redacted.
CREATE TABLE IF NOT EXISTS config_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  source TEXT,                       -- save | startup | restore #N | import
  sections TEXT,                     -- JSON list of top-level sections changed
  yaml TEXT
);

-- Snapshots of state that isn't in config.yaml (personas, pauses, overrides),
-- taken before bulk changes (import, profile apply) so they can be restored.
CREATE TABLE IF NOT EXISTS state_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  reason TEXT,
  data TEXT                          -- JSON {personas, budget_pauses, tool_overrides, model_overrides}
);

-- Work bindings (orchestration.py): a coding session (e.g. a Kilo session id
-- sent as x-session-id) registered by a development coordinator with its
-- project, task, run and role.
CREATE TABLE IF NOT EXISTS work_sessions (
  session_id TEXT PRIMARY KEY,
  project_id TEXT,
  task_id TEXT,
  run_id TEXT,
  role TEXT,
  parent_session_id TEXT,
  persona TEXT,
  client_id TEXT,
  meta TEXT,
  created_ts REAL,
  updated_ts REAL,
  ended_ts REAL,
  outcome TEXT
);
CREATE INDEX IF NOT EXISTS idx_work_sessions_project ON work_sessions(project_id, task_id);

-- The coordinator's latest reported state per task (display only).
CREATE TABLE IF NOT EXISTS work_tasks (
  project_id TEXT,
  task_id TEXT,
  state TEXT,
  data TEXT,
  updated_ts REAL,
  PRIMARY KEY (project_id, task_id)
);

-- Coordinator lifecycle events (display only); event_id dedupes resends.
CREATE TABLE IF NOT EXISTS work_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT UNIQUE,
  ts REAL,
  project_id TEXT,
  task_id TEXT,
  session_id TEXT,
  kind TEXT,
  state TEXT,
  detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_work_events_ts ON work_events(ts);

-- Training-data pipeline status as reported by foundry_training (display
-- only; redacted summaries, never raw payloads).
CREATE TABLE IF NOT EXISTS training_status (
  pipeline_id TEXT PRIMARY KEY,
  data TEXT,
  updated_ts REAL
);
CREATE TABLE IF NOT EXISTS training_episodes (
  episode_id TEXT PRIMARY KEY,
  pipeline_id TEXT,
  project_id TEXT,
  task_id TEXT,
  kind TEXT,
  status TEXT,               -- selected | excluded | eval | candidate | deleted
  data TEXT,                 -- JSON summary (redacted, truncated previews)
  updated_ts REAL
);
CREATE INDEX IF NOT EXISTS idx_training_episodes_project ON training_episodes(project_id, status);
-- Fine-tuning datasets uploaded by `foundry_training auto` after a sprint
-- (validated, redaction re-checked on arrival). Files live under
-- <data>/training/datasets/<project>/<dataset_id>/{data.jsonl, manifest.json}.
CREATE TABLE IF NOT EXISTS training_datasets (
  dataset_id TEXT PRIMARY KEY,
  project_id TEXT,
  kind TEXT,
  target TEXT,
  examples INTEGER,
  sha256 TEXT,
  bytes INTEGER,
  path TEXT,
  manifest TEXT,
  client_id TEXT,
  uploaded_ts REAL
);

-- Coordinator outcome labels for captured calls (training_quality.py): a verified
-- gate PASS / review APPROVED / vision approval, attached to the request ids it
-- covers. Joined to capture rows by request_id when they are read.
CREATE TABLE IF NOT EXISTS training_outcomes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL,
  request_id TEXT,
  label TEXT,                        -- gate_pass | review_approved | vision_approved | *_fail / *_changes
  source TEXT,                       -- who posted it (client id)
  project_id TEXT,
  task_id TEXT,
  evidence TEXT,                     -- JSON, small
  UNIQUE(request_id, label)
);
CREATE INDEX IF NOT EXISTS idx_training_outcomes_req ON training_outcomes(request_id);

-- What became of each implementer session of a finished sprint (v0.181.421, the coordinator's
-- session_grades.py): accepted | repaired | dropped | no_commit | not_known. The newest answer
-- replaces the one before (and gets a new id). Training data: kept for good.
CREATE TABLE IF NOT EXISTS session_grades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL,
  project_id TEXT,
  session_id TEXT,
  task_id TEXT,
  grade TEXT,
  why TEXT,                          -- the reason in one word (session_grades.WHY)
  detail TEXT,                       -- JSON: run, phase, at_once, repaired_by, commits, heads
  source TEXT,
  UNIQUE(project_id, session_id)
);
CREATE INDEX IF NOT EXISTS idx_session_grades_task ON session_grades(project_id, task_id);

-- A finished sprint's own files, code first (the coordinator's list; the game's repository keeps
-- the summary that was written at the time)
CREATE TABLE IF NOT EXISTS sprint_files (
  project_id TEXT,
  task_id TEXT,
  ts REAL,
  approved_head TEXT,
  files TEXT,                        -- JSON list
  files_total INTEGER,
  PRIMARY KEY (project_id, task_id)
);

-- Engine /metrics history (server_history.py): one row per backend, model and
-- metric every sample interval (perf.server_sample_seconds). Retention:
-- perf.retention_days.
CREATE TABLE IF NOT EXISTS server_samples (
  ts REAL,                           -- epoch seconds
  backend TEXT,
  model TEXT,                        -- loaded model when the engine says (else '')
  metric TEXT,                       -- e.g. kv_cache_usage_pct, avg_decode_tps, slots_busy
  value REAL
);
CREATE INDEX IF NOT EXISTS idx_server_samples ON server_samples(backend, metric, ts);
CREATE INDEX IF NOT EXISTS idx_server_samples_ts ON server_samples(ts);

-- Brain calls (v0.141.0) -------------------------------------------------------
-- One row per call to the routing brain model (brain/client.py): routing turns,
-- assist jobs (refine, judge, review) and background jobs (research, pricing).
-- outcome: ok | retried (ok after the malformed-tool-call retry) | failed |
-- skipped (brain not called: passthrough, down, cooling off — the request
-- falls back to the static rule). Joins request_log by request_id.
CREATE TABLE IF NOT EXISTS brain_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  purpose TEXT,                     -- routing | assist | background
  provider TEXT,
  model TEXT,
  latency_ms REAL,
  prompt_tokens INTEGER,
  completion_tokens INTEGER,
  tps REAL,                         -- completion tokens / wall seconds
  outcome TEXT,
  reason TEXT,
  request_id TEXT,
  persona TEXT,
  client_id TEXT,
  client_addr TEXT
);
CREATE INDEX IF NOT EXISTS idx_brain_calls_ts ON brain_calls(ts);
CREATE INDEX IF NOT EXISTS idx_brain_calls_rid ON brain_calls(request_id);

-- Your own benchmark (bench.py, v0.181.167): cases cut from work this router
-- already did, run against one model and scored on what can be measured.
CREATE TABLE IF NOT EXISTS bench_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  suite TEXT,
  model TEXT,
  label TEXT,                       -- what was being tried, in the operator's words
  cases INTEGER,
  scored INTEGER,
  tools_score REAL,                 -- 0-100: the tools it reached for
  code_score REAL,                  -- 0-100: code that passed this router's checks
  answer_score REAL,                -- 0-100: answered, at a sensible length
  score REAL,                       -- 0-100 overall
  seconds REAL,                     -- per case
  prompt_tokens INTEGER,
  completion_tokens INTEGER,
  status TEXT,                      -- running | done | stopped | failed
  recall INTEGER DEFAULT 0,         -- the work recall found was put in front of every case
  lessons INTEGER DEFAULT 0,        -- the approved rulebook was put in front of every case
  note TEXT,
  suite_hash TEXT DEFAULT ''        -- the suite file + scorer version this run used
);

-- A judge calibration, kept rather than returned once: the full check is
-- about fourteen minutes of judging and a dropped connection used to lose all
-- of it (judgeproto.py).
CREATE TABLE IF NOT EXISTS judge_checks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  judge_model TEXT,
  suite TEXT,
  pairs INTEGER,
  verdict TEXT,                     -- the sentence, never a bare rate
  by_kind TEXT,                     -- JSON: other / near, each with its rate
  detail TEXT,                      -- JSON: every pair, so the misses can be read
  note TEXT,
  status TEXT                       -- running | done | refused | failed
);

CREATE INDEX IF NOT EXISTS idx_judge_checks_model ON judge_checks(judge_model, ts);

-- A profile: every suite, one model, one card (benchprofile.py). The runs
-- stay ordinary bench_runs rows and carry profile_id, so nothing about a
-- single run changes and a profile is a grouping rather than a second format.
CREATE TABLE IF NOT EXISTS bench_profiles (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  model TEXT,
  label TEXT,
  suites TEXT,                      -- JSON list, in the order they were run
  repeats INTEGER,
  score REAL,                       -- the composite, weighted per suite
  status TEXT,                      -- running | done | stopped | failed
  note TEXT
);

CREATE INDEX IF NOT EXISTS idx_bench_profiles_model ON bench_profiles(model, ts);

CREATE TABLE IF NOT EXISTS bench_results (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER REFERENCES bench_runs(id),
  case_id TEXT,
  task_id TEXT,
  tags TEXT,                        -- JSON list
  tools_expected TEXT,              -- JSON list of tool names
  tools_called TEXT,
  tools_score REAL,
  code_pass INTEGER,                -- NULL when the answer had no code
  code_detail TEXT,
  answer_chars INTEGER,
  score REAL,
  seconds REAL,
  error TEXT,
  recalled TEXT,                    -- JSON list: the past work put in front of this case
  deliverable TEXT,                 -- an agent task's answer, kept for pairwise comparison
  answer TEXT DEFAULT '',           -- what the model answered (head), for reading a failure
  expected TEXT DEFAULT ''          -- what the case wanted, as the run saw it
);

CREATE INDEX IF NOT EXISTS idx_bench_results_run ON bench_results(run_id);
