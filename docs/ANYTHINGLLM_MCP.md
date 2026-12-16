# AnythingLLM + Foundry's MCP tools (the Foundry-MCP aggregator)

**Goal:** let AnythingLLM use the MCP servers you attached to Foundry-Router
(Media_Gen for music, SFX, speech and images, crawl4ai, …) *and* keep its own local MCP servers — as many
tools as possible, toggled on the AnythingLLM side.

## Why the plain persona route didn't do it

Foundry is normally an MCP **client**: it dials out to your MCP servers and runs
their tools *server-side*. AnythingLLM only speaks to an LLM endpoint, so it
never sees those tools. And in AnythingLLM's `@agent` mode, **AnythingLLM owns
the tool loop** — it sends its own tool definitions and executes the calls
itself; Foundry (in `direct` mode) just relays the completion. That's why every
AnythingLLM request logs as `direct · client tools`. It isn't a routing bug —
AnythingLLM simply had no way to *see* Foundry's tools.

## The fix: Foundry-MCP aggregator

Foundry can now also act as an MCP **server**: one Streamable-HTTP endpoint that
lists every tool Foundry knows about and, when called, dispatches through
Foundry's existing MCP client. You point AnythingLLM's MCP config at it, and its
agent gains all of Foundry's tools **alongside** your local MCP servers.

Who decides / runs what:
- **AnythingLLM's agent** drives the loop and decides which tool to call — using
  whichever model Foundry routes its completion to (your Qwen3.8:27b or Claude,
  per the persona). The small routing *brain* is not in this path.
- **Foundry** executes the tool (runs Media_Gen etc.) and returns the result.
- Your **local** AnythingLLM MCP servers keep working side-by-side.

## Enable it

1. **Foundry UI → Backends tab → Foundry-MCP aggregator.** Check **enabled**,
   set a **token** (shared secret; header defaults to `X-API-KEY`), set the
   **public base URL** (how clients reach this Foundry, e.g.
   `http://192.168.1.50:8080` — blank uses the configured server host:port), and
   optionally define **profiles** — curated subsets ("MCP personas"):
   ```json
   { "media": ["Media_Gen"], "research": ["searxng", "crawl4ai"] }
   ```
   Save, then click **↻ Restart Foundry** (endpoints mount at startup). The panel
   shows the live endpoints and **paste-ready AnythingLLM *and* Cline configs**
   (with a copy button each), already filled with your base URL and token.

   The endpoints live on **Foundry's own server port** (path-based) — there's no
   separate port to open:
   - `{base}/mcp/` — **all** enabled MCP servers' tools.
   - `{base}/mcp/p/<profile>/` — just that profile's servers.

   (Use the trailing slash — the bare path 307-redirects to it.)

   **Restart button:** it terminates the process; a supervisor (Docker
   `restart: unless-stopped`, systemd, …) brings it back. If nothing supervises
   the process, it just stops — restart it yourself.

2. **AnythingLLM** — edit `anythingllm_mcp_servers.json` in your AnythingLLM
   storage `plugins` directory (the UI shows a ready-to-paste block):
   ```json
   {
     "mcpServers": {
       "foundry": {
         "type": "streamable",
         "url": "http://HOST:PORT/mcp/",
         "headers": { "X-API-KEY": "your-token" }
       },
       "foundry-music": {
         "type": "streamable",
         "url": "http://HOST:PORT/mcp/p/music/",
         "headers": { "X-API-KEY": "your-token" }
       }
     }
   }
   ```
   Keep any **local** MCP servers in the same file — they coexist. Then enable
   the tools you want in AnythingLLM's agent-skills UI, and use `@agent` in chat.
   AnythingLLM (v1.20) gives each MCP tool call 60 s by default; a Foundry tool that waits
   for a media job needs more. Raise that server's tool timeout in AnythingLLM (its
   per-server `anythingllm` options in this file; check the key name in your version's
   docs), or turn on the aggregator's progress heartbeat below.

   **Authentication (v0.181.278):** the token is accepted in the header named in the
   aggregator panel (default `X-API-KEY`) or as `Authorization: Bearer <token>`. Open
   WebUI's MCP "Bearer" auth type, Cline and OpenCode can use the Bearer form; turn OAuth
   off for this server in the client (a wrong token gets a 401 with
   `WWW-Authenticate: Bearer`, not an OAuth challenge). Tool results keep their
   `structuredContent` and `resource_link` blocks (MCP 2025-06-18 and later) beside the
   text, so a client that reads them gets Media_Gen's job fields and file links as they are.

   **Transports (v0.181.279):** streamable HTTP at the endpoint itself, and the older
   HTTP+SSE transport at `<endpoint>/sse` (e.g. `http://HOST:PORT/mcp/sse`, Cline's
   `"type": "sse"`) on the base, profile and media endpoints. Persona endpoints are
   streamable HTTP only. Switch: Foundry-MCP panel → "legacy SSE at /sse" (restart).

## Cline

Cline can consume the same endpoints as a **remote MCP server**. Paste into
`cline_mcp_settings.json` (or use Cline's **MCP Servers → Add Remote Server**):
```json
{
  "mcpServers": {
    "foundry": {
      "type": "streamableHttp",
      "url": "http://HOST:PORT/mcp/",
      "headers": { "X-API-KEY": "your-token" },
      "disabled": false,
      "autoApprove": []
    }
  }
}
```
This gives Cline Foundry's server-side tools (music/TTS/etc.) in addition to its
own. Note this is *separate* from the `claude-cline-plan`/`act` LLM personas —
those choose the model; this adds tools. Add tool names to `autoApprove` to skip
the per-call approval prompt for trusted ones.

## Long tool calls: heartbeat + activity

Media tools run for **minutes**. Media_Gen (the TrueNAS media server, 2026-10-27) queues a job and
returns a `job_id` at once; the result comes from one `media_check_job` call later
(see `Media-Gen MCP — Connection & Tool Reference`). For servers that do run long inside the
call, two things help:

- **Raise the per-server timeout.** Edit the slow server's connection and set
  **timeout (s)** high enough (e.g. `1800`). The default 300s kills a music
  generation mid-render.
- **Progress heartbeat (opt-in).** In the aggregator panel set **heartbeat (s)**
  to e.g. `20`, save, and **restart**. The endpoints then run in SSE-streaming
  mode and emit an MCP progress notification every N seconds while a tool runs
  ("still working… 45s"), so the connection never idles out and a client that
  supports progress shows a live status instead of appearing hung. Off by
  default (single-JSON mode). The heartbeat only surfaces in clients that send a
  progressToken and render progress — verified against the MCP SDK; AnythingLLM
  support may vary.

**Activity view.** The aggregator panel's **Active now** line shows, live, which
models are generating, which MCP tools are mid-execution (e.g. `Media_Gen/
generate_music · 2s`), and what's loaded in VRAM — so you can see a long job is
actually running. Same data at `GET /admin/api/activity`.

## Notes & limits

- **Tools appear in `@agent` mode only** — that's how AnythingLLM's MCP works.
- **Restart to change endpoints.** enabled/token/profiles are saved immediately,
  but mounting a new endpoint set happens at startup.
- **Gateway-management tools are never exposed** — those are Foundry's own
  control surface.
- **Auth:** the `X-API-KEY` token is required if set; empty = open (trusted LAN
  only). It's masked in the UI and never returned to the browser.
- **Client keys (v0.181.338, only while users are on):** a Foundry client key with the
  `inference` (or `admin`) scope is accepted the same way as the token, and the token is read
  from the live settings. The token and an admin's key see every tool. A key with a persona
  list sees only those personas' tools. A key given to a user who is not an admin (Access →
  Users) sees only tools some persona grants (only the user's allowed personas' when the admin
  limited them) and never the servers in "hidden from users" (default SQLite and memory, the
  router's own data). An empty token no longer leaves `/mcp` open: a key or the token is
  needed, users cannot be turned on while the aggregator is on with no token, and the token
  cannot be emptied while users are on. With users off, `/mcp` works exactly as before.
- This path uses AnythingLLM's model choice (via Foundry's routing), not the
  Foundry brain's tool orchestration. If you'd rather Foundry's brain pick and
  run tools server-side while AnythingLLM just chats, that's the separate
  agent-mode persona path (`brain_handles_tools` OFF = the worker model runs the
  loop, brain as fallback).
