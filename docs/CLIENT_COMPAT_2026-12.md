# Compatibility check, 2026-12-04 (router v0.181.279)

A read-only audit of the router against the newest client releases and Media_Gen 5.29.0,
followed by the fixes in v0.181.277 (Media_Gen 5.29), v0.181.278 (the sweep) and v0.181.279
(what the sweep had left). Status is after v0.181.279. "Left" items are not done, with the
reason.

## Versions checked

| Client / server | Version | How it talks to Foundry |
|---|---|---|
| Open WebUI | 0.13.5 | Ollama connection or OpenAI connection (incl. `responses`); native MCP (streamable HTTP) |
| AnythingLLM | 1.20.0 | Ollama provider or Generic OpenAI; @agent mode (buffered); MCP client |
| OpenCode | 2.4.5 and 1.19.6 | OpenAI-compatible `/v1` (chat completions or Responses); MCP |
| Kilo | CLI 7.8.40 (pinned and installed since v0.181.303; 7.8.32 before) | OpenAI-compatible `/v1` through kilo.jsonc; MCP |
| Cline | 4.1.28 | Ollama `/api/chat` or OpenAI-compatible; MCP (streamable HTTP) |
| Ollama API | 0.40.x | the shape Foundry imitates |
| MCP | 2025-11-25 (SDK 1.30) | client side to Media_Gen and others; server side for Foundry-MCP |
| Media_Gen | 5.29.0 | MCP streamable HTTP `/mcp`, `/upload`, job webhook |

## Clients

| Area | Status | Notes |
|---|---|---|
| Ollama endpoints (`/api/tags`, `/api/show`, `/api/ps`, `/api/version`, `/api/chat`, `/api/embed`) | works | `/api/show` now has `thinking {values, default}` (AnythingLLM's reasoning menu) |
| Ollama chat: `think` levels, images, tools, `format`, `keep_alive`, `message.thinking` | works | |
| OpenAI chat completions: `max_completion_tokens`, `stream_options.include_usage`, reasoning fields, tool-call ids, `finish_reason`, error envelopes | works | |
| Freeform (`custom`) and hosted tools | fixed | dropped before the backend; only function tools go on |
| `n` > 1 | fixed | 400 with `param: n` instead of one choice without a word |
| `/v1/models` | fixed | adds `name` and `supported_parameters` to `context_length`, `architecture`, `capabilities` |
| Responses API (`/v1/responses`) | fixed | `item_reference` filled in from the items Foundry sent (6 h, not across a restart; unknown -> 400 asking for `store:false`); `function_call_output` arrays map to text + image parts; `input_file` kept; `previous_response_id` still refused (stateless) |
| File parts (`file` / `input_file`) | fixed | text, Markdown, CSV, code and JSON files are read into the message (200k characters); media and documents go to Media_Gen uploads as before |
| Buffered requests (`stream:false`, AnythingLLM @agent) | fixed | after 20 s: status 200 and a space every 20 s, then the JSON (Agent brain setting, 0 = off) |
| Session ids | fixed | `x-parent-session-id` read; `prompt_cache_key` stands in when no session header came |
| Foundry-MCP auth | fixed | `Authorization: Bearer <token>` accepted beside the configured header (constant-time); 401 with `WWW-Authenticate: Bearer` and a JSON hint |
| Foundry-MCP results | fixed | `structuredContent` and `resource_link` blocks passed through beside the text |
| AnythingLLM limits | documented | Generic OpenAI defaults 4096 / 1024 tokens cut answers; Ollama provider caps at 16384 unless `OLLAMA_MODEL_TOKEN_LIMIT`; MCP tool timeout 60 s |
| OpenCode 2.4.x config block | fixed (opt-in) | format `opencode2` (Profiles -> Provider config: "OpenCode 2.4+ native") writes `providers.foundry` with package, settings and `reasoningField`; the coordinator keeps the 1.x shape its 2.3.2 pilot passed with (2.5.1 is pinned since v0.181.303 without a separate pilot) |
| Anthropic `/v1/messages` | fixed | buffered and streamed (message_start ... message_stop), tools / tool_use / tool_result, images, documents, thinking, `count_tokens` (an estimate); key in `x-api-key` |
| Legacy HTTP+SSE MCP transport (Cline `"type":"sse"`) | fixed | `{endpoint}/sse` on the base, profile and media endpoints (Foundry-MCP panel "legacy SSE at /sse", on); same token guard; checked with the SDK's own SSE client |
| http(s) `image_url` for vision models | fixed | fetched for a persona that takes image input: public hosts (every resolved address public), Foundry's own links and attachment fetch hosts only, no redirects, 8 pictures of 20 MB, checked to be a picture (Media page switch) |
| MCP 2026-07-28 (stateless, SDK 2.x) | left | needs the mcp 2.x SDK, which renames FastMCP and changes the server API; the 5.29 prompt says stay on 1.x. Clients fall back to 2025-11-25, which works |
| Per-client audio/video HTML | fixed | Clients & keys -> Edit -> "media players": as the Media page / players / links only |
| `logprobs` | fixed | 400 with `param: logprobs` instead of an answer without them |
| `/v1/videos` | fixed | create / status / content on Media_Gen generate_video (Media page: video server, library); `video_<job id>` ids |
| Speech-to-text | fixed | `/v1/audio/transcriptions` on Media_Gen transcribe_media: json / text / srt / vtt / verbose_json (Media page: speech-to-text server); translations stay 501 (Media_Gen does not translate) |
| Foundry-MCP progress heartbeat | setting | off by default; clients with a 60 s tool timeout (TS SDK) need it on for long tools |

## Media_Gen 5.29.0

| Feature | Status | Notes |
|---|---|---|
| Images, music, SFX, speech, songs, comics | works | |
| Films, explainers, music videos, dub, captions, upscale | fixed | mp4 shown; srt / vtt / script / ass now download links; side copies named to the model |
| transcribe_media, podcasts | fixed | txt / srt / vtt / md now download links |
| image_to_svg | fixed | svg a download link, its preview shown |
| check / preview / convert / rig / animate_3d_model, R15, quad remesh | fixed | glb shown with 3D view; fbx / stl / obj_zip / json download links; rig keeps rigged_glb beside its preview |
| generate_3d_model (sheets, views, refiners, fix/paint views, drop_strays) | fixed | glb + 3D view; glb_detail a link; views_png now shown |
| build_vehicle | works (from source) | glb + preview shown; fbx / lua / vehicle_json download links |
| structuredContent, long-poll, STOP guard | works | long-poll everywhere now (chat wait, speech API, image fallback); the STOP line's UTC time becomes "in about N minutes" for the model |
| Queue | fixed | a job further back than `media.job_wait_max_queue` (1) is reported at once, not waited for in vain |
| Job webhook (v2 HMAC) | works | the notice links downloads and detail meshes only (max 8), not every side copy |
| Uploads (5.28.18), documents, private libraries, refusals | works | |
| `SERVE_SSE=0` | fixed | an SSE server entry that gets 404 says to switch to streamable HTTP at `/mcp` |
| `MCP_TOKEN` | works | per-server Bearer token |
| Coordinator 3D families | fixed (opt-in) | `[automation] media_gen_3d = "all"` also gives check / preview / convert / rig_3d_model, build_vehicle and generate_texture; "allow" (default) stays generate_3d_model only |

Media_Gen-side findings, in docs/prompts/MEDIA_GEN_529_ROUTER_FINDINGS_PROMPT.md: structured
`eta` is never filled in (`submit()` keeps it off the job record); the STOP line's clock time
is UTC; `.ass` gets mime `audio/aac`; `media_list_jobs` stops at 50.
