# Owner seat plan

Status: phase 1 approved 2026-12-22, to be built after v0.181.381. Phases 2 to 5 are not approved.
Research done 2026-12-22.

## What this is for

Today the owner runs the software factory through a Claude Code session: status, decisions,
chasing stalls, checking and publishing releases. The goal is one "Owner" that lives in the
factory itself and can be reached from several places:

- inside Visual Studio Code, next to the code, so the owner can read and change code himself;
- stand-alone (a desktop window, a browser tab, a terminal, a phone);
- later from Open WebUI, which is planned as the main screen for everything that is not coding.

The Owner answers "status", takes direction in plain words, follows work until it is done,
and brings product questions back to the same place. The human has the last say. The design
must stay open to other kinds of projects than Roblox games, and to the factory one day
building and releasing itself, so that Claude Code is no longer needed.

## What the research found

Checked on 2026-12-22. "Verified" means I read it on the project's own page. "To test" means
no page says it and it has to be tried.

### OpenCode (current 2.6.7; the slots run 2.5.1)

- Verified: its Visual Studio Code add-on (`sst-dev.opencode`) is a launcher. It opens the
  OpenCode terminal screen in a split, shares the current selection and inserts file
  references. It is not a chat panel. (opencode.ai/v1/docs/ide)
- Verified: the server has its own web screen, a pairing link and QR code for a browser or
  the OpenCode phone app, a desktop app (beta) for Windows, macOS and Linux, and
  `opencode --server <url>` connects the terminal screen to a running server. Fixed password
  with `OPENCODE_PASSWORD`. (opencode.ai/docs/cli/web)
- Verified: named agents are Markdown files (`~/.config/opencode/agents/<name>.md` or in the
  project), with a model, a prompt and ordered permission rules (allow, ask, deny).
  (opencode.ai/docs/agents)
- Verified: remote tool servers (MCP over HTTP) with a token header from an environment
  variable. (opencode.ai/docs/mcp-servers)
- Verified: an outside program can post a message into a session
  (`POST /api/session/{id}/prompt`). Our coordinator already does this for worker sessions.
- To test: whether a message posted that way appears live in a screen that is attached to
  the same server.
- Verified: `opencode acp` lets editors that speak the Agent Client Protocol (Zed, others)
  use OpenCode as their agent.

### Kilo Code (current 7.11.2; the slots run 7.8.40)

- Verified: its Visual Studio Code add-on is a full chat panel with an agent picker and an
  Agent Manager for several sessions side by side. It always starts its own private server
  (`kilo serve --port 0`, a new random password each time), so an outside program cannot post
  into it. (kilo.ai/docs/contributing/architecture/vscode-extension)
- Verified: the terminal program has `kilo attach <url>` and `--agent <name>`.
  (kilo.ai/docs/code-with-ai/platforms/cli-reference)
- Verified: named agents (`~/.config/kilo/agent/<name>.md` or the `agent` key in
  `kilo.jsonc`) and remote tool servers with a token header, same shape as OpenCode.
- Kilo's phone app, cloud screen and Slack need a Kilo account. Not used here.

### Open WebUI (current 0.14.3)

- Verified: channels can receive messages from outside through a channel webhook, and a
  channel "app" (a small server Open WebUI connects to) can post messages with buttons, get
  the click back, and answer when it is mentioned. (docs.openwebui.com: Webhook Integrations,
  Building Apps)
- Verified: confirmation and input dialogs inside a normal chat work only for Python
  functions installed in Open WebUI. A model address or a tool server outside it cannot open
  them. A tool server can still send one-way updates (status line, files, embedded page).
  (docs.openwebui.com: Events & Rich UI)
- Verified: Automations (scheduled or started by a web call) can run a prompt and put the
  result in a chat or a channel. Good for a daily brief.
- Verified: it installs as an app on a phone. Its own notifications arrive only while the app
  is open; otherwise it calls a web address you give it.
- Not found: any way to show a lasting status board, queue or live log as its own page.
- To test: pictures from the router's signed links inside a chat reply, and how tool calls
  made by the router itself look in a reply.
- Licence: branding must stay unless there are 50 or fewer users. Fine for a household.

### Other front ends

- Paseo (Apache-2.0): desktop, web, iOS, Android and terminal on one self-hosted daemon; runs
  OpenCode and others, not Kilo; has plug-ins and a TypeScript client. Worth a later look as
  a viewer for many sessions. Not needed for the Owner.
- AG-UI with assistant-ui (both MIT): a ready pattern and screen parts for "the agent stops
  and asks the human". Useful when the router's own control center chat is rebuilt for 1.0.
- ntfy (self-hosted): phone alerts with up to three buttons. The cheapest phone path.
- Not to build on: Vibe Kanban (being shut down), Chainlit (archived October 2026), Agor
  (not open source), Conductor (closed, Mac only), Crystal (replaced).
- No project found offers a finished owner seat with standing goals and a daily brief.

### What our side already has (read on main, v0.181.379)

- The operator chat on the Automation page: 47 tools (status, queue, open questions, answer a
  decision, pause, resume, cancel, tracks, settings with draft and deploy, memory). Reads run
  at once, changes become a confirm card. Everything is recorded.
- The router speaks the OpenAI and Ollama formats, and can offer a chosen set of tools to
  outside programs as a tool server (`/mcp/p/<name>`).
- The coordinator writes the agent definitions for Kilo and OpenCode, and posts messages into
  their sessions.
- Alerts to a web address, a daily digest, the Lead, the watch duties.

## Design: one Owner, several doors

The Owner is a service in the router and the coordinator. Every screen is only a door to it.
Tools, rules, memory and goals are the same behind each door.

### The Owner itself

1. **Owner tools as a tool server.** The operator chat's tools, offered at their own address
   on the router. Admin token only, local network only, every change recorded under the
   owner's name. Each tool keeps its class (read, draft, change). Full admin stays on the
   router's own page.
2. **Approval of changes.** Reading tools run freely. Changing tools are set to "ask" in the
   Owner agent, so the screen in front of the owner shows its own approve prompt. The router
   still applies its own class rules, so a door that does not ask cannot change things
   silently.
3. **Owner memory.** The owner's standing preferences and past decisions kept in the factory:
   one decision at a time with a recommendation, standing approvals, things never to do. It
   is seeded once from the Claude Code memory folder and read at the start of every Owner
   conversation.
4. **Standing goals and follow-through.** A list of goals with a "done when" line each. A
   timed check compares them with the coordinator's state without a model call. A model is
   called only when something changed. The Owner pushes the Lead, and comes to the human only
   for product decisions, finished goals and real blocks.
5. **One inbox.** Open decisions, approvals, Lead cases and finished goals in one list that
   every door reads, so a question answered at one door is gone at the others.

### The doors

| Door | What it is | Pushed questions |
| --- | --- | --- |
| Visual Studio Code | Kilo's chat panel with the agent "Owner"; the code and diffs are beside it | No (private server). The Owner reads the inbox at the start of each turn; a phone or desktop alert says when to look |
| Visual Studio Code, second way | OpenCode's add-on or `kilo attach` in the editor's terminal, joined to the owner server | Yes, if the test passes |
| Stand-alone | OpenCode's desktop app, web screen or terminal, joined to the owner server | Yes, if the test passes |
| Phone | OpenCode's phone app on the home network, and alerts with buttons | Yes |
| Open WebUI | "Foundry-Owner" as a model from the router, plus an Owner app in a channel that posts questions with buttons | Yes (channel) |
| Router page | The Automation chat and the control center, as today | Inbox on the page |

The "owner server" is one OpenCode server that is always on and holds the Owner's session.
The coordinator posts into it the same way it posts into worker sessions.

### Open WebUI as the owner's screen

It can be a good chat door and phone door. It cannot be the status board.

- Works: talking to the Owner, getting status and pictures in the reply, a channel where the
  Owner posts questions with buttons, a daily brief from an Automation.
- Does not work: a lasting board for queue, sessions and logs. That stays the router's
  control center, opened by a link from the chat.
- Confirm dialogs in a normal chat need a small Python function inside Open WebUI. Without
  it, the Owner asks in text and the answer is typed, or the question goes to the channel
  with buttons.

### Keeping it open for later

- Nothing in the Owner is about Roblox. Its tools work on projects, sprints, decisions and
  goals.
- Other kinds of applications need a second project type in the coordinator beside the
  Roblox one (its own checks, for example a test run and a build). That is its own plan.
- The factory building and releasing itself means turning today's hand-run release steps
  into coordinator duties: tag and version checks, reading the test logs, the scan for
  secrets, GitHub's runs, the signatures. Also its own plan, and the riskiest step, because
  a mistake there can break the factory.

### Depending less on subscriptions

The seat no longer is a Claude product: it is the factory's own agent, and the model behind
it is a route the owner picks. That removes the dependency on Claude Code as a program. It
does not by itself remove the dependency on a strong model. A local model as Owner will
handle status and simple commands; judgement-heavy work (reading a release, finding a root
cause) is likely to be weaker. This is measured before any switch: a small Owner benchmark
built from real past situations, run in Labs on the candidate models, several runs each.

## Phases

1. **Owner tools, Owner agent, Owner memory.** The tool server address, the agent definition
   for OpenCode and Kilo written by the Foundry Client, the memory seed. Result: the Owner in
   Kilo's panel in Visual Studio Code and in OpenCode's terminal, web screen and desktop app.
   Questions are read from the inbox at each turn. Tests in this phase: a posted message
   showing live in an attached screen; the desktop and phone apps against a server on the
   home network.
2. **Push and follow-through.** The owner server, the coordinator posting into it, goals and
   the timed check, the daily brief in the session, phone alerts with buttons.
3. **Open WebUI door.** "Foundry-Owner" as a model on the router's address with the router
   running the tools, and the channel app with buttons. Tests: pictures, tool call display.
4. **Other project types.** Separate plan.
5. **The factory builds itself.** Separate plan.

Every new setting gets a control on the page and an entry in the POST allow-list. All of it
ships switched off.

## Risks

- The owner tool server is admin power over the factory. It must refuse anything but the
  admin token and the local network, and every change must be recorded.
- Two doors answering the same question. The inbox is the single record; the second answer is
  refused with "already answered".
- A pushed message arriving while the owner is typing in that session. To test in phase 1.
- Kilo and OpenCode change every few weeks; the slots run older versions than the current
  ones. Agent files and tool server settings are checked against the versions in use.
- A weaker model as Owner approving or reporting wrongly. Reads are safe; changes still need
  the human's approval; the benchmark comes before any switch.

## Decisions for the owner

1. Which screen to build for first. Recommended: Kilo's panel in Visual Studio Code and
   OpenCode stand-alone together, since they share the tools.
2. Which model runs the Owner. Recommended: Sonnet, then GPT, then local, as the web chat
   does today, until the benchmark shows a local model is good enough.
3. May the Owner change code when asked in Visual Studio Code. Recommended: yes, asking each
   time.
4. When Open WebUI gets its door. Recommended: phase 3, after push works.
5. Phone alerts with buttons through self-hosted ntfy. Recommended: yes, in phase 2.
6. When to build. Recommended: phase 1 after v0.181.381 is out.

## Answers (2026-12-22)

- First screens: both. Kilo's panel in Visual Studio Code and OpenCode stand-alone.
- Owner model: Sonnet, then GPT, then local.
- Code changes in Visual Studio Code: yes, asking each time.
- When: phase 1 after v0.181.381.
- Still open: decisions 4 and 5 (Open WebUI timing, phone alerts through ntfy). They belong
  to phases 2 and 3.
