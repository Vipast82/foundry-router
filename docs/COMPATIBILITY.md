# Backend ↔ client passthrough

What each backend reports, and how it reaches each kind of client. Foundry
normalizes everything into one internal shape (content, thinking, tool calls,
usage, timings, finish reason) and re-emits it in the client's own protocol.

## Clients

| Client | Protocol | Gets |
|---|---|---|
| Cline | Ollama `/api/chat` (or its OpenAI-compatible provider) | live content + `message.thinking`, tool calls (original ids), real `eval_duration` / `prompt_eval_duration` / `load_duration`, `done_reason: "length"` on truncation |
| Open WebUI (Ollama connection) | Ollama `/api/chat`, `/api/generate`, `/api/ps`, `/api/show`, `/api/embed` | same as above; its tok/s badge uses the backend's real decode time; running models from `/api/ps` |
| AnythingLLM | Ollama API or generic OpenAI | thinking (and the `/api/show` `thinking` level menu, v0.181.278), streaming, embeddings via `/api/embed`; buffered `stream:false` turns kept alive |
| Kilo (CLI 7.8.x, kilo.jsonc), OpenCode 1.x/2.x, Open WebUI (OpenAI connection), SDKs | OpenAI `/v1/chat/completions` (and `/v1/responses`) | tools → `tool_calls` (original ids), reasoning as `delta.reasoning_content`, `finish_reason` `tool_calls` / `length` / `stop`, `usage` with `prompt_tokens_details.cached_tokens` and `completion_tokens_details.reasoning_tokens`, llama.cpp-style `timings`, `served_by`; `/v1/models` with `context_length`, `name` and `supported_parameters` |

Checked against the client releases of 2026-12-04 (Open WebUI 0.13.5, AnythingLLM 1.20.0,
OpenCode 2.4.5 / 1.19.6, Kilo CLI 7.8.40, Cline 4.1.28); the findings and what v0.181.278 and
v0.181.279 changed are in docs/CLIENT_COMPAT_2026-12.md. Also served since v0.181.279:
Anthropic `/v1/messages` (Kilo's, OpenCode's and Cline's Anthropic option), OpenAI
`/v1/audio/transcriptions` (Media_Gen speech-to-text), OpenAI `/v1/videos` (Media_Gen video),
and the legacy HTTP+SSE MCP transport at `<endpoint>/sse`.

Both APIs share one dispatcher, so persona routing, direct mode (client tools),
telemetry and stats are identical whichever protocol a client speaks.

Extra per-reply detail is attached as `foundry` on Ollama final chunks
(ignored by clients that don't know it): `served_by` (which real model answered
a persona), `backend`, `cached_tokens`, `reasoning_tokens`, `timing_source`
(`server` or `estimated`) and the backend's raw `finish_reason`
(e.g. `tool_use`, `refusal`).

Client inputs forwarded: `tools`, `options` / sampling fields, `think` /
`reasoning_effort` / `reasoning.effort`, `format` / `response_format`,
`keep_alive` (raw-model requests), images (Ollama `images` or OpenAI
data-URI parts), prior-turn reasoning, session headers (see Meridian).

## Client API endpoints (input side)

Foundry answers both APIs on the same port. Every chat-style endpoint goes
through one dispatcher, so personas, direct mode, guardrails, the context
guard, compaction handling, telemetry and stats are the same whichever API a
client uses. Model names are persona names (raw backend model names also
work).

**Ollama API**

| Endpoint | Status |
|---|---|
| `GET` / `HEAD /` | `Ollama is running` (browsers are redirected to `/ui`) |
| `GET /api/version` | ✅ (advertises an Ollama API version + `foundry_router`) |
| `GET /api/tags` | ✅ personas, plus reachable embedding models under their real names (capability `embedding`; `server.list_embedding_models`) |
| `POST /api/show` | ✅ context length, capabilities (vision / tools from the backends; `thinking` when a served model really reasons — the same check that decides whether Foundry sends a think setting, so llama.cpp / Strata qwen3 and Claude count) |
| `GET /api/ps` | ✅ models resident on the backends |
| `POST /api/chat` | ✅ streaming + non-streaming, tools, images, `think`, `format`, `options` |
| `POST /api/generate` | ✅ (on top of chat; empty prompt = load / `keep_alive: 0` = unload) |
| `POST /api/embed`, `POST /api/embeddings` | ✅ raw embedding models |
| `POST /api/pull` | ✅ success for names Foundry serves (nothing to download), 404 otherwise |
| `POST /api/create`, `/api/copy`, `/api/push`, `DELETE /api/delete`, `/api/blobs/*` | ❌ clear Ollama-style error: manage models in the dashboard or on the backend |

**OpenAI API**

| Endpoint | Status |
|---|---|
| `GET /v1/models`, `GET /v1/models/{id}` | ✅ personas, plus embedding models (`capabilities.embedding: true`) |
| `POST /v1/chat/completions` | ✅ streaming (SSE, `stream_options.include_usage`) + non-streaming; tools / `tool_choice` / `parallel_tool_calls`; images (data URIs); `reasoning_effort` / `reasoning.effort`; `response_format`; `max_tokens` / `max_completion_tokens`; sampling incl. llama.cpp extras; reasoning out as `reasoning_content`; `context_length_exceeded` errors |
| `POST /v1/responses` | ✅ Responses API: `input` (string or items: messages with `input_text` / `input_image` / `output_text`, `function_call`, `function_call_output`), `instructions`, function `tools`, `tool_choice`, `reasoning.effort`, `text.format` (json schema), `max_output_tokens`; streams the typed events (`response.created`, `output_item.added/done`, `output_text.delta/done`, `reasoning_summary_text.delta/done`, `function_call_arguments.delta/done`, `response.completed` / `incomplete` / `failed`). Stateless: `previous_response_id` is refused (send the full input); hosted tools (web_search, file_search, computer use) are dropped |
| `POST /v1/completions` | ✅ legacy text completion (stream + non-stream); `suffix` (fill-in-the-middle) is given to the model as context; `n` > 1, `echo`, `logprobs`, `best_of` ignored |
| `POST /v1/embeddings` | ✅ `input` string / list / token arrays; `encoding_format: "base64"` (float32), `dimensions` |
| `POST /v1/feedback` | Foundry extension: rate an answer |
| `POST /v1/audio/speech` | ✅ `model` (media-gen; the old kokoro / chatterbox / tts-1 / tts-1-hd / gpt-4o-mini-tts names map to it), `input`, `voice` (`audio.voices` map, else the default designed voice), `speed` (as a delivery style), `response_format` (mp3 / ogg / flac file of the Media_Gen job). `media` scope |
| `POST /v1/audio/transcriptions`, `/v1/audio/translations` | ❌ 501 `no_stt_backend`: no speech-to-text backend exists yet |
| `POST /v1/images/generations`, `/v1/images/edits` | ✅ see [MEDIA.md](MEDIA.md) (`media` scope) |
| Files, batches, moderations, assistants, fine-tuning | ❌ not served |

## Backends

| | Ollama | llama.cpp | vLLM | Meridian (Claude) | CLIProxyAPI (ChatGPT/Codex…) |
|---|---|---|---|---|---|
| Thinking | `message.thinking` | `reasoning_content` | `reasoning_content` / `reasoning` | `thinking` blocks (redacted blocks shown as a note) | `reasoning_content` summaries (effort Low…Xhigh, Off → `none`) |
| Decode / prefill timing | server | server (`timings`) | estimated from stream | estimated from stream | estimated from stream |
| Cache hits | — | `cache_n` / cached_tokens | cached_tokens | `cache_read_input_tokens` | cached_tokens |
| Speculative acceptance | — | per call | engine-wide | — | — |
| Engine metrics (Live) | — | `/metrics`, `/slots` | `/metrics` | `/health` + `/metrics` | — (quotas in its own panel) |
| Errors | HTTP | HTTP | HTTP (+ context-overflow retry) | HTTP **and in-stream `event: error`** | HTTP (429 → failover) |

CLIProxyAPI setup and details: [CLIPROXYAPI.md](CLIPROXYAPI.md).

## Meridian notes

Foundry sends, on every call: `x-meridian-source: foundry-router`,
`x-request-id` (so requests are attributable in Meridian's own log),
`x-meridian-profile` (backend `meridian_profile`), `x-meridian-agent`
(backend `meridian_agent`, optional) and any client session header
(`x-opencode-session`, `x-session-affinity`, `x-session-id`, …). With
`meridian_session_affinity: true` Foundry derives a stable
`x-session-affinity` per conversation when the client sends none, so Meridian
resumes the same Claude session — warm prompt cache, and the model sees its own
previous turns. Effort goes out as `output_config.effort` alongside the
`thinking` block.

Settings that live on the Meridian side (its Settings page, per adapter):

* Foundry doesn't send a recognised User-Agent, so Meridian uses its default
  adapter — `MERIDIAN_DEFAULT_AGENT`, else **opencode**, which forwards thinking
  and returns tool calls to the caller. If you point that default at an adapter
  without thinking support (e.g. `passthrough`), set `meridian_agent: opencode`
  on the Foundry backend or enable *thinking passthrough* for that adapter.
* The OpenCode adapter defaults to layering the ~28 KB Claude Code system
  prompt onto every request. Foundry sends its own prompts, so turning off
  *Claude Code system prompt* for the adapter Foundry uses saves quota and
  latency.
* Meridian's tool mode should be passthrough (the default for these adapters):
  tool calls come back to Foundry / your client instead of running inside
  Meridian.

## Keep-alive, status lines and stalls

Long turns (a 27B model reading a 150k-token Cline context, a model writing a
big file as a tool call, a busy Claude session) send nothing visible for
minutes. Foundry handles that the same way on every path (direct / Cline,
agent, pipeline, raw model, Hermes backend, brain-down fallback):

* **Keep-alive bytes every heartbeat** (`direct_stream_heartbeat_seconds` for
  direct streaming, `heartbeat_seconds` elsewhere): an empty message for
  Ollama clients, an SSE comment line (`: keep-alive`) for OpenAI clients.
  Proxies (Cloudflare tunnel, NPM) and idle timers see traffic; nothing is
  rendered.
* **A visible status line only at milestones** — ~30s, ~60s, then every
  `heartbeat_visible_seconds` (default 60; 0 = never):
  `⏳ local · qwen-27b — still working · 3m 30s (writing write_to_file · 14.2k chars so far)`.
  The time is real wall time since the request started, and the detail says
  what the model is doing: `reading the prompt` (before the first token) or
  the tool call it is writing.
* **Tool calls count as output.** Tool-call arguments stream token by token
  but are delivered whole at the end; the llama.cpp / vLLM, Ollama and Claude
  adapters report that progress, so a long `write_to_file` is never mistaken
  for a stall.
* **Stall watchdog** (`direct_stream_stall_seconds`, default 600): no token,
  reasoning or tool-call progress for that long → the call is abandoned (its
  upstream request closed) and, if the client hasn't seen output yet, the next
  model the persona allows takes over. Set it above your slowest real prefill.
* **Abandoned requests are closed upstream.** When a client cancels or
  disconnects, the backend request is closed too — llama.cpp frees the slot,
  Meridian the session.

## Tool-call history (ids)

Ollama-API clients (Cline, Open WebUI) send earlier tool calls and their
results back **without ids** — Ollama pairs them by order and `tool_name`.
The OpenAI (llama.cpp / vLLM / OpenRouter) and Anthropic (Meridian) formats
need every result tied to its call (`tool_call_id` / `tool_use_id`). Foundry
pairs them once, when the request arrives: each call gets a stable id
(derived from its position, so the same history gives the same ids every
turn — prompt caches stay warm), each result gets its call's id and tool
name. For Claude, all results of one parallel call go into the single user
turn that follows it, and empty text blocks are dropped.

The test suite exercises every combination — Ollama and OpenAI clients,
streaming and not, raw model / direct streaming / direct buffered, against
Ollama, llama.cpp and Meridian backends — checking that thinking, text, tool
calls (name, arguments, id), finish reason, token counts and the serving
backend reach the client, and that backend errors arrive as a readable
message (with the reason on the failover line when another model takes over).

## Request ids

Every request has one id: the client's `X-Request-Id` if it sends one,
otherwise a new one. It is returned as the `X-Request-Id` response header,
forwarded to Meridian and vLLM (which adopts it as its own request id), and
stored in `request_log` and `mcp_call_log` — so a client report, Foundry's
Usage Log and the engine log can be matched line for line. The first thinking
line of a streamed turn shows it (`[Foundry 0.89.1 · req 3f9a…]`) and the Live
view lists every in-flight call with the same id and clock — if they don't
match, the client is talking to a different Foundry instance.

## MCP tools

Every MCP tool call goes through one place in Foundry, whatever triggered it,
so behaviour and metrics are identical on every route:

| Route | Who owns the loop | What the model sees |
|---|---|---|
| Agent mode, persona with MCP tools | the worker model (or the brain) | the persona's tools |
| **Direct mode** (Cline / OpenCode send their own tools) | the client, plus Foundry for persona tools | client tools **+** the persona's attached MCP tools (if `persona tools in direct mode` is on). Foundry runs its own tool calls and continues; client tool calls go back to the client. A turn with both: Foundry runs its own, hands the client's back, and puts its own calls + results back into that turn of the history on the next request (all calls stay paired; same prompt every later turn). A persona with no tools attached is unchanged. |
| Foundry-MCP aggregator (`/mcp/`, `/mcp/p/<profile>/`, `/mcp/persona/<Persona>/`) | the external client (AnythingLLM, Cline, …) | exactly that endpoint's tools |
| Agent tools (`agent-<name>`: `hermes_run` / `_status` / `_stop`) | whichever loop above holds the grant | three tools that hand a task to an external agent ([AGENTS.md](AGENTS.md)) |

* **Results keep every content type** — text, images, audio, embedded
  resources; structured results are rendered as JSON. The aggregator returns
  them natively; worker / direct loops pass images to vision-capable models.
* **Images from the client on the direct path**: when the request carries an
  image and the chosen model is known not to see images (its probed
  capabilities have no vision), Foundry switches to the first vision model on
  the persona's own route (strict: its chain; paid models still need the
  guardrail) and says so in the route note, or answers that no model on the
  route can read the image. A model whose capabilities were never probed
  (vLLM, CLIProxyAPI) is trusted as before; Claude routes count as vision.
* **Tool annotations** (title, readOnly, destructive, idempotent, openWorld)
  are relayed to aggregator clients, so they can ask before a destructive call.
* **Progress** reported by a downstream server (e.g. "step 12/30") is relayed
  to aggregator clients; `progress_heartbeat_seconds` adds "still working…".
* **Persona endpoints** `/mcp/persona/<Persona>/` serve only that persona's
  tools (live — no restart when grants change): point AnythingLLM there to
  load 3 tools instead of 57.
* **Find on demand** (persona setting *MCP tool loading*, `mcp_tool_mode = "finder"`):
  instead of every granted tool definition, the model gets two tools,
  `foundry_find_tools(query, limit?)` and `foundry_call_tool(name, arguments)`,
  about 400 tokens in all. It searches when it needs a tool, gets back the
  best matches with their argument schemas, and runs one. Search and calls
  reach only the persona's grants, so the grants stay the gate: grant
  *every server* (`"*"`, servers added later included) and untick what it may
  not use (stored as `"!server"` / `"!tool"`). The two tools are the same on
  every turn, so the prompt prefix stays cached. It applies on every route
  above: the brain, the worker tool loop, direct mode and
  `/mcp/persona/<Persona>/`, so a client pointed at a finder persona's endpoint
  loads two tools and can still reach all of them.
* **Pooled sessions**: one MCP session per server is kept open and reused
  (auto-reconnect; `persistent_session: false` per server to disable).
* **Result size**: workers get `worker_tool_result_chars` (default 24000) of a
  tool result; `mcp_result_limit_chars` only limits what the small brain sees.
* **tool_choice / parallel_tool_calls** from OpenAI clients reach llama.cpp,
  vLLM and Claude (translated to Claude's form; a forced choice is relaxed to
  auto while extended thinking is on). Ollama has no equivalent.
* **Malformed tool arguments**: in Foundry-run loops the model gets an error
  asking it to resend valid JSON, instead of the tool running with `{}`.

**MCP Metrics tab** (Tools & MCP): calls, failure / timeout / 429 rates, p50 /
p95 / max latency, session-reuse rate and connect time, result size in tokens,
content types — per tool, per server, and per source (brain / worker / direct /
aggregator / research / gateway, with persona or endpoint and the external
client's User-Agent). The **context budget** shows how many tokens each tool
set's definitions add to every request, as a % of your context window.

## A persona's fixed model list

Since v0.181.387. A persona has a fixed model list when its allow-list ("Only these models") is not
empty, or, without one, when a route is set by its pinned models. Such a persona **never answers
from a model outside its list**, on any path: main-model mode, the router model's path, the
direct path, their failovers, and the route for pictures. A persona with neither is routed as
before.

When none of its own models can answer, the request fails with one message that names the
persona and says why, and the event log gets a line (source `routing`, code
`list_unavailable`):

- none of them is reachable right now;
- none of the reachable ones can take pictures (a model whose backend reported nothing about
  itself is still tried);
- none of them is allowed right now (the guardrail's reason is given), or none answered.

Where the request is dispatched directly (a direct persona, and a main-model persona without
tools of its own or with the chat program's tools) this is HTTP 503 with
`code: "list_unavailable"` (category `route`). In main-model mode with the persona's own
tools, on the router model's path, in pipeline mode and when the router model itself is
unreachable, it is the text of the reply. On the direct path a picture none of its reachable
models can take is answered as before, with a plain reply that says so and asks no model; for
a persona with a list the event log gets its line too. On the router model's path the router
model's own words are never the answer of such a persona, and neither is a question of its
own: what one of the persona's models said is sent (else what a tool returned), or the
failure.

**What this changes for a persona that exists.** A persona whose listed models all sit on one
provider now fails while that provider is down. It used to be answered by another reachable
model, without a word. The personas Foundry makes itself:

| persona | its list | what changes |
| --- | --- | --- |
| Foundry-Chat | none when it is made; whatever you pin or allow for it | once it has a pinned route it is held to it, also while no pinned model is reachable |
| Foundry-Local | the local models pinned for Foundry-Chat when it was made (no list if there were none) | no answer from an online model while the local backend is down |
| Foundry-Max | Foundry-Chat's "Only these models" if it had any, else its own route, paid first | stays on that route |
| Foundry-Owner | Claude Sonnet, GPT (pinned; no allow-list) | no local model behind the two unless you add one to its route |
| claude-cline-plan, claude-cline-act, Foundry-FineTune | none as made; docs/CLINE.md asks you to set one | once set: Plan fails while its models cannot answer, where a local model wrote the plan before |
| Foundry-Kilo-Review and the Kilo profile's personas | their own models, strict routing | nothing: strict routing already held them to their list |

Your own personas are in the database: every one with "Only these models" or pinned models is
held to them from this release on. A pinned route names its models exactly: a persona whose
pins name a model that no backend serves under that name any more now fails and says so,
where the pins were passed over before.

**What stays your own choice**, because it is a setting you switch on for a persona (the page says so at the first three):

- "Divert when busy" may still take a request to a free lane model that is not on the list,
  and the conversation then stays on that lane.
- "Escalate when local busy" stays on the persona's list: a paid model of its allow-list, or
  of its pinned route when it has no allow-list. With no paid model on the list, nothing is
  escalated.
- A review model, a helper, the outcome judge and the turn assist's advisor are other models
  by design. A review model changes the text of the answer, and the advisor's remarks can be
  shown beside it; the others only inform it.
- A persona answered by an agent backend is answered by that agent's own model.
- Pipeline mode takes its three steps from the persona's own models when it has a list.
- A retired persona name is answered by its stand-in persona, under that persona's list.

**When the guardrail refuses one of its models**, the next of the persona's own models that is
allowed takes the request (the first six that can be reached are looked at), and the persona
fails when none of those may. With "fallback when paid denied" set to refuse, the request is
refused once the pinned models, or without pins the model picked first, are refused.

Also unchanged: an image persona whose image backend fails is still sent to the media
fallback server (`media.fallback_server`), and an answer kept by the semantic cache is served
as it was stored.
