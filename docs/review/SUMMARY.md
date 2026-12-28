# Production review, 2026-12-11 (release v0.181.294)

Victor asked for a review of the whole codebase for gaps, bugs and missing functionality,
using design and engineering skills, with several agents, then fixes, a full summary, a
summary of the skills used, and one MD file per skill (`docs/review/skills/`).

## How it was done

1. A worktree `review/prod-pass` was cut from v0.181.293 (origin/main 9a8bb6c), so the main
   checkout and the live stack were never touched.
2. Nine reviewer agents ran in parallel, one per dimension, each with its own skills and a
   shared brief: router core, router features, coordinator and client, security, tech debt,
   test gaps, UI/UX (four pages), docs, and the MCP gateway. Each wrote its findings, ranked
   and marked CONFIRMED or PLAUSIBLE, with file and line evidence, a failure scenario and a fix.
3. Every finding taken into the release was checked again by hand before it was fixed. One
   claim was wrong and dropped: the `cline` branch is not 811 commits behind (`git ls-remote`
   shows cline == main; the local origin/cline ref was stale).
4. Each fix has a test. Where it matters, the test was run against the unfixed code and failed
   (CR-2 track merge, RC-8 double confirm, TG-01 preflight).
5. The admin UI was crawled in the desktop app's browser pane against a local test router
   (127.0.0.1, scratch config, every backend down): all 35 tabs, no JS errors. The changed
   pages were checked again after the fixes.
6. Release rules: both versions bumped and the release notes written before the gate; the
   gate run in three parts under the client's 60-minute limit; one commit and an annotated
   tag. Nothing pushed.

Nothing in this release changes a persona, a model order, a cutoff, a router setting or a
judge setting, and nothing touched the live router, coordinator or client.

## Findings in numbers

| Reviewer | Findings | Fixed in v0.181.294 |
|---|---|---|
| Router core (RC) | 11 | RC-1, RC-3, RC-8, RC-11 |
| Router features (F) | 12 | F1, F2, F3, F4, F6, F7 |
| Coordinator and client (CR) | 10 | CR-1, CR-2, CR-4, CR-5 |
| Security (S) | 7 | S1, S2, S3 (deny list), S5 |
| Tech debt (TD) | 11 | TD-1, TD-7 (with MCP-02) |
| Test gaps (TG) | 11 | TG-01 |
| UI/UX (UIUX) | 16 | UIUX-01, 02, 03 (partly), 04, 05, 06, 14 (index.html), 15 (deletes) |
| Docs (D) | 12 | D1, D2, D3, D9, D10, D12 (TRAINING_DATA path) |
| MCP gateway (MCP) | 15 | MCP-01, MCP-02, MCP-08 |
| **Total** | **105** | **38** |

The full findings, with evidence, are in the reviewers' notes (kept outside the repository
in the session notes folder `prod-review/`). This file lists what was fixed and what is left.

## Fixed (most severe first)

### High

- **S1: any web page the operator opened could read and drive the admin API.** CORS applied
  to every path with `*`. Now `foundry_router/admin_origin.py` (ScopedCORS): /admin, /control,
  /hooks, /ui and /v1/foundry get no CORS headers, and a write there with a cross-site Origin
  or `Sec-Fetch-Site: cross-site` gets 403 `cross_site`. Inference paths keep CORS.
- **S2/S5: stored XSS through X-Request-ID**, and a quote in any backend, model or server name
  broke inline handlers. Request ids outside `[A-Za-z0-9._:-]{1,100}` are replaced; `esc()`
  escapes `'`; 42 handlers use `jsq()` (JSON, then escaped).
- **CR-1: Restart client killed the client and never started its successor on Windows** (the
  helper script used a name it could not see: NameError since v0.181.263).
- **CR-2: a track merge looped forever when git rebase failed without a conflict.** It now
  opens the merge decision.
- **RC-1: error frames inside a stream were taken as an empty success.** OpenAI `error`
  objects, llama.cpp `error:` lines, `finish_reason: "error"` and Ollama `error` lines raise.
- **F1: a blob clean-up during "Shrink the capture store" could delete training text.** The
  two jobs now hold one lock and refuse to start beside each other.
- **F2/RC-11: a failed config save left the in-memory document half-changed.** It rolls back.
- **F3/MCP-08: editing an MCP server dropped its headers and reset persistent_session.** Both
  are kept, and the form has a "keep one connection open" switch.
- **MCP-01: the gateway's admin tools (mcp-add, mcp-exec, code-mode, ...) could be called by
  name on /mcp** although tools/list hid them. Refused.
- **MCP-02: an MCP error reply reset the shared session**, cutting off and re-running other
  calls on it; saving one server reset all servers' sessions. Only a dead connection resets,
  and only changed servers are reset.
- **UIUX-01: a blank or mistyped answer to "Clear…" deleted every row.** Strict parsing, a
  second confirm for 0, and the server refuses a negative cutoff.
- **UIUX-02: one-click hard deletes.** Persona, MCP server, eval prompt, named benchmark score
  and dev-log clear now ask first.
- **TG-01: a test that could never fail** (its sentinel exception was swallowed). It records
  calls now and fails when the switch check is broken.

### Medium

- **S3: the operator chat ran admin calls with the admin scope**, so an operator-only session
  could widen its own key, run a command or reach secrets. Client keys and scopes, client
  auth, code checks, secrets, backups, MCP server definitions and gateway add/config are
  dashboard-only from the chat now.
- **F4: saving an agent or A2A token with a masked value wrote the expanded secret** over the
  `${VAR}` in config.yaml. The raw reference is kept (and for the semantic-cache key).
- **F7: GET /admin/api/config and /admin/api/mcp_servers showed some secrets.** Masked.
- **RC-3: a call cancelled between the queue and the backend leaked its slot** until a restart.
- **RC-8: a confirm card could run twice** (two clicks or two tabs).
- **CR-4: an adapter error that repeats in VERIFYING, CLOSING or AWAITING_HUMAN never
  escalated** and kept the task's locks. Three ticks in a row now block the task.
- **CR-5: a cancelled or paused main sprint's "waiting for gpu" note held every gpu track
  sprint back** with no end.
- **F6: retention_days 0 also switched off the tool-output size cap.**
- **TD-1: the AU Studio-MCP preflight failed on a kilo.jsonc with a BOM.** Shared parser now.
- **UIUX-03/04/05/06:** row labels tied to fields; failures nobody caught show a toast;
  "Stop using at" accepts 1-100 only (an empty field stopped every subscription model);
  toasts are announced and errors stay 8 s.
- **D1/D2/D3:** rollback procedures for the router and the workstation, upgrade order, and
  the secret-store unlock after every upgrade.

### Low

- UIUX-14 (undefined `--mono` / `--border` in index.html), UIUX-15 (delete toasts say what
  happened), D9 (config format version and what each migration changes), D10
  (worker_tool_max_steps default 25), D12 (TRAINING_DATA's AU profile path).

## Left for later (with the reason)

Ranked by severity. None is a regression from this release.

| ID | Sev | What | Why not now |
|---|---|---|---|
| RC-2 | high | rebuild_pool swaps in a cold pool: requests fail until the first health sweep; breaker and queue state wiped | Pool lifecycle change; needs its own design and live check |
| CR-3 | high (plausible) | The client relaunches the coordinator ~2 s after the upgrade supervisor stops it | Needs a client-supervisor handshake; test on the workstation |
| TG-02 / F5 | high | ~40 router settings have no UI control (some not in the POST allow-list); no global parity test | Large: dozens of controls; the parity test should land with them |
| TG-03 | high | 75 HTTP handlers never executed by a test | A route-sweep smoke test; large |
| S3 (rest) | medium | Router tools in the chat should need an admin-scope, all-project session | A security setting: the operator's decision |
| RC-4 | medium | A stall on the streaming path never records a breaker failure | Breaker semantics; tune with live data |
| RC-5 | medium | The tool loop leaves pool.chat tasks running after the client leaves | Cancellation plumbing through brain/agent.py |
| RC-6, RC-7 | medium | Bench threads use the live pool's loop objects; hot-path SQL lacks indexes | Threading redesign; index migration needs measuring |
| CR-6 | medium | Component logs are never rotated | Needs a setting plus a UI control |
| UIUX-07, 08, 09 | medium | Modal focus, tooltip removes `title`, no busy state on long actions | UI refactor across pages |
| MCP-03..07 | medium | Tool name collisions, a failed sync drops a server's tools, no tools/list pagination, /mcp/media double auth, persona endpoints hide the job tool | Behaviour changes for live MCP clients; plan with the operator |
| TD-2, TD-3, TD-4 | medium | Nine pid_alive copies, 67 atomic writes, non-stream path drift | Refactors |
| TG-04..07 | medium | Lane contract test, operator logout/drafts, sub-second timing bounds, Anthropic tool_use stream tests | Test work |
| D4..D8, D11 | medium/low | Config reference, main-model mode docs, database runbook, CONVENTIONS release gate, README first page, COORDINATOR limitations | Docs work, larger rewrites |
| S4 | low | Attachment fetch trusts any host with `/media/a/` in the path and follows redirects | Fix: read own-store links from disk by verified token, no redirects; changes how test fixtures resolve links |
| S6 | low | Media_Gen webhook accepts unsigned deliveries until a secret is set | Needs an "accept unsigned" setting with a UI control |
| S7 | low | X-Forwarded-For trusted without a trusted-proxy list | Needs a setting |
| CR-7..10 | low | Bare-pid identity for the gate pipeline and upgrade lock; plan file rewritten in place; _Tx lock on a failed BEGIN | Low impact; group with TD-2 |
| F8..F12 | low | Update-everything stall, double eval campaign, bench suite file writes, slot overlap, big DELETEs on the loop | Low impact |
| RC-9, RC-10 | low | Passthrough logs "ok" on errors; stream/non-stream parity | Low impact |
| UIUX-03 (rest), 10..13, 14 (rest), 15 (rest), 16 | low | Labels with no adjacent field; light-theme contrast (palette is the operator's call); mouse-only controls; tablist semantics; palette greyed command; `--muted` in automation.html; raw config keys as labels; secrets in prompt() | UI work |
| MCP-09..15 | low | Aggregator settings without controls, error shapes, poll guard scope, timeouts not passed down, protocol edge cases, heartbeat sessions, instructions | MCP work |
| TD-5, TD-6, TD-8..11 | low | Verdict parsers, dead code, fire-and-forget tasks, version parsers, git text encoding, requirements drift | Refactors |
| TG-08..11 | low | Weak assertions and process-wide monkeypatches | Test work |

## Tests and gate

- New: tests/test_prod_review_v294.py (32), tests/client/test_selfrestart_helper_v294.py (3),
  new cases in test_tracks_merge (2), test_chat_engine (1), test_tracks_manager (1),
  test_tool_media (1). Changed: test_studio_calls (TG-01), test_capture_store_once (reads
  the shrink's body, now `_compact`), test_a2a (the a2a save's new line).
- Gate (all of tests/, -n 2, three parts, short --basetemp):
  - tests/ without coordinator: 4516 passed, 1 skipped, 2 failed. One was this release's
    (test_a2a checks the a2a save's source line, which changed); the check was updated and
    the file passes (20). The other, test_compat_v278, failed only because that run used a
    venv with mcp 1.9.4; on the gate interpreter (mcp 1.30.0) it passes.
  - tests/coordinator, first 88 files: 1228 passed.
  - tests/coordinator, last 87 files: 1343 passed.

## Skills used

| Skill | Source | Used by | What it contributed |
|---|---|---|---|
| engineering:code-review | built in | router core, router features, coordinator, security | Correctness and security checklist on whole files: RC-1, RC-3, RC-8, F2-F4, F7, CR-2, CR-4, CR-5, S2 |
| engineering:debug | built in | router core, router features, coordinator, the fixes | Reproduce-isolate-diagnose for every finding; CR-1 reproduced; tests proved against unfixed code |
| security-review | built in | security | Input-to-sink tracing: S1, S2, S3 |
| engineering:tech-debt | built in | tech debt | Scored debt, picked mechanical fixes: TD-1, TD-7 |
| simplify | built in | tech debt (report only) | Duplicated drifting helpers, dead code, event-loop blocking |
| engineering:testing-strategy | built in | test gaps, the fixes | Route/config/assertion inventories: TG-01..11; a failing-first test per fix |
| frontend-design:frontend-design | built in | UI/UX | Quality floor (focus, motion); consistent action names |
| design:design-critique | built in | UI/UX | Cross-page consistency: UIUX-02, 06 |
| design:accessibility-review | built in | UI/UX, browser check | WCAG pass: UIUX-03, 06, 08, 10-12 |
| design:ux-copy | built in | UI/UX | Prompt, confirm and toast copy: UIUX-01, 04, 15 |
| design:design-system | built in | UI/UX | Token drift: UIUX-14 |
| engineering:documentation | built in | docs | README/runbook checklist: D1, D4-D12 |
| engineering:deploy-checklist | built in | docs, this release | Upgrade order, unlock, rollback: D1-D3; the release process |
| mcp-builder | downloaded (anthropics/skills c82f95bc) | MCP gateway | MCP checklist: MCP-01..15 |
| webapp-testing | downloaded (anthropics/skills c82f95bc) | UI crawl | Server + page-driving method, applied with the browser pane |

The plugin catalog search found four related plugins (code-review, Axe Accessibility,
Playwright, finecomb) and offered them for install; the skills catalog search returned
nothing new. One MD file per skill is in `docs/review/skills/`.

## Deploy notes

- Router and coordinator both change; deploy the router first, then the workstation.
- S1 refuses cross-site writes to the admin API. A tool that posts to /admin from a web page
  on another origin would now get 403; scripts and the dashboard are unaffected.
- The operator chat can no longer edit client keys, code checks, secrets, backups or MCP
  server definitions; use the dashboard for those.
- After the router restart, unlock the secret store (Access -> Secrets).
