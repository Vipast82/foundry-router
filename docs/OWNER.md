# The Owner door

*Since v0.181.382. Plan: [plans/OWNER_SEAT_PLAN.md](plans/OWNER_SEAT_PLAN.md), phase 1, router side.*

The operator chat on the router's Automation page can read the sprints, the settings, the usage
and the stack, and change them through typed tools the router checks. The Owner door offers the
same tools as a tool server (MCP), so an "Owner" agent in Kilo's chat panel in Visual Studio Code,
or in OpenCode, can run the factory from the owner's own machine.

One catalog stands behind both. A tool, its checks and its class are the same at the door and in
the chat on the page.

It ships switched off. Nothing changes for an installation that does not switch it on.

The chat with a project's *watching* Owner is another thing, without tools; it can also be joined from other
programs: [OWNER_WATCH.md](OWNER_WATCH.md).

## What it is

- **Address:** `<the router>/mcp/owner/` (Foundry-MCP's base path plus `/owner`; with or without
  the last slash). Streamable HTTP, one JSON answer per call. Nothing of a caller is kept between
  requests.
- **Tools:** every tool of the operator chat except `ask_operator` (the agent asks you itself) and
  `admin_call`, plus six of its own: `owner_brief`, `owner_inbox`, `owner_memory`,
  `owner_memory_add`, `owner_memory_edit`, `owner_card`. While standing goals are switched on
  (below) there are three more: `owner_goals`, `owner_goal_add`, `owner_goal_close`.
- **Full admin is not there.** Users, client keys, secrets, sign-in, machines and MCP connections
  stay in the chat on the router's own page, with Full admin on. A call that needs Full admin is
  refused at the door.

## Who may come in

All of these must hold, and each is read anew at every request:

1. The switch is on (`owner_tools.enabled`). Off: the address answers "not found" to everybody.
2. The request comes from the home network: a loopback or private address (10.x, 172.16-31.x,
   192.168.x, link-local, the private IPv6 ranges). Behind a trusted reverse proxy the address the
   proxy reports counts; a proxy that does not say for whom is refused. The router container's
   Docker gateway address is refused: Docker can show every caller as that address (the drawer
   says so when the page itself arrives from it). This check does not depend on the users setting.
3. The request was sent to the router itself, or through one trusted proxy. One that carries a
   proxy's headers (`X-Forwarded-For`, `Forwarded`, `Via`, `X-Real-IP`) and did not come through
   one of the router's trusted proxies (Access -> Secrets) is refused, because its address would
   be the proxy's own. So is one that came through a trusted proxy with a second proxy in front
   of it.
4. It carries an **Owner key**, as `Authorization: Bearer <key>`: a Foundry client key that
   - has the scope **owner** (v0.181.399), and beside it at most `inference` and `media`. A key
     with another scope, `admin` included, is refused with a sentence that says how to make one,
   - is **not limited to projects**,
   - is not a user's key: a key given to a user who is not an admin never opens the door, with
     users on or off, and neither does the key of a user who is switched off,
   - is switched on.

A refused request is in the router's log (one line a minute for an address), not in the audit.

The shared Foundry-MCP token (`mcp_aggregator.token`) does **not** open the Owner door. That token
is handed to other programs (Claude apps, AnythingLLM, Open WebUI). It still opens `/mcp` as before.

**An Owner key can ask, and nothing else.** With it the agent reads what the door shows, makes
drafts and previews, uses the model, and puts changes in front of you as cards. The router takes it
for no sign-in (the Automation page, the main page), for no admin address and not at the ordinary
Foundry-MCP address (when that has a token, or while users are on), so it confirms no card and sends no order. That is about the key: on a router whose pages ask for
no key, a program on your network needs none to change settings. So switch on "Protect the web UI"
(CLIENTS.md) or users before you give an agent the Owner tools. A confirmed change runs with the
rights of the admin who confirmed it. Make one key for the Owner agent alone, keep it in an
environment variable on your own machine, never in a file, and revoke it on Access -> Clients & Keys
when in doubt. A revoked key stops working at the next request.

## Switching it on

1. **Foundry-MCP must be on** (the router's main page, Tools, Foundry-MCP). It mounts the address
   when the router starts. If you switch Foundry-MCP on now, restart the router once.
2. **Make the key.** Access -> Clients & Keys -> Add a client, for: **owner**. That fills in the
   scopes `owner` and `inference` and the persona `Foundry-Owner`. Copy the key once. (`owner`
   opens the Owner tools; `inference` lets the same key call the model.)
3. **Sign in on the router's page as an admin**: with a key that has the admin scope and is not
   limited to projects (the Owner agent's own key cannot sign in),
   or (while users are on) as a user who is an admin. An operator's sign-in
   can look at the Owner drawer and change nothing.
4. **Automation -> Chat -> Owner...**: tick "Let an Owner agent use the chat's tools at this
   address", Save. It holds from the next request; no restart.
5. **Switch the persona on**: Personas -> `Foundry-Owner` (see below).
6. On your machine, put the key into the environment variable `FOUNDRY_OWNER_KEY` and let the
   Foundry Client write the Owner agent into Kilo and OpenCode: see "The Owner agent in Kilo and
   OpenCode" below.

The users setting changes none of these steps. With users off, steps 2 and 3 use keys; with users
on, step 3 can also be your own sign-in, and the key of step 2 must belong to an admin (a key with
no owner is the first admin's).

## The Owner agent in Kilo and OpenCode

From v0.181.383 the Foundry Client writes an agent called **owner** into your own Kilo config and
your own OpenCode config. Nothing is written until you ask for it.

**What is written.** Three entries, into `kilo.jsonc` and `opencode.jsonc` of your own config
folder (`~/.config/kilo` and `~/.config/opencode`; on Windows `C:\Users\<you>\.config\...`;
`XDG_CONFIG_HOME` moves both). Not into a game's folder: the Owner is not tied to one game, and
Kilo refuses a key reference in a project's config.

| Entry | What it is |
| --- | --- |
| `provider.foundry-owner` | the router as a model provider with one model, the persona `Foundry-Owner` |
| `mcp.foundry-owner` | the Owner tools at `<the router>/mcp/owner`, OAuth off |
| `agent.owner` | the agent: its prompt, that model, and what it may do unasked |

Everything else in the file stays as it is, comments and formatting included. A file that is not
there is made. A file that is not valid, or in which `provider`, `mcp` or `agent` is not an
object, is left alone and the reason is said. Before a file is changed a copy is put beside it
(`kilo.jsonc.foundry-owner-<date>-<time>.bak`), with the file's own rights; the last five are
kept. After the write the file is read again; if it differs, it is put back as it was. A file
that is a link stays a link: what it points to is edited.

**What the agent may do unasked:** read files, search, keep its to-do list, and call the Owner
tools that only read: the 34 the router marks read-only. Opening a `.env` file asks; a search can
still show lines of one, as in both programs' own defaults. **Everything else
asks you first:** every file edit, every command, fetching a web page, every other tool, and
every Owner tool that changes something, the drafts too. That is the screen's own question. The
router's rule stands behind it: a change at the Owner door still waits for a card on the router's
page. Do not start the agent with a switch that approves
everything by itself (OpenCode's `--auto`): then only the router's cards stand between the agent
and a change, and your files and commands have no question at all.

**The key is never written into a file.** Both entries that need it say
`{env:FOUNDRY_OWNER_KEY}`, and Kilo and OpenCode put the variable's value in when they read the
file. Foundry's code looks only at whether the variable is set, and says so; it does not use,
show or store what it holds. Set it yourself, with the key of step 2: Windows Start, "Edit
environment variables for your account", New, name `FOUNDRY_OWNER_KEY`, the key as its value.
(`setx FOUNDRY_OWNER_KEY "<the key>"` in PowerShell does the same, but the line with the key
then stands in PowerShell's history file.) Windows keeps the variable for your user, readable by
the programs you start, as every user variable is. The Foundry Client does not pass it on: its own
Kilo and OpenCode servers, where the coordinator's sessions run, start without it, and those
sessions may not call the Owner tools. Use the Owner agent in the Kilo panel of Visual Studio
Code or from a terminal. Programs that are already open do not see the variable:
close and open Visual Studio Code and your terminals once. While the variable is not set both programs send an empty key and the
router answers 401; Kilo shows the tool server as failed with "401".

**The router's address.** The client's own (`client.backend_url`), or another one you give
("Use another address…", `--router`). With an `http://` address the key travels unencrypted: fine
on the home network, and the Owner tools answer only there. An `https://` address works when the
machine trusts the router's certificate.

**Write, preview, remove.**

- The Foundry Client's page, Status, "Owner agent": tick Kilo, OpenCode or both, then **Preview**
  (shows what would change, writes nothing), **Write**, or **Remove**.
- Or, with or without a running client: `foundry-client owner-agent --dry-run`,
  `foundry-client owner-agent`, `foundry-client owner-agent --remove`; `--kilo` or `--opencode`
  for one of them, `--router http://host:port` for another address, `--path /x/owner` when the
  router's Foundry-MCP base path is not `/mcp`.

A preview shows lines of your own file beside Foundry's. Of your own lines only the names are
shown: every value of yours, and the text of a comment, appears as `***`, because any of them
can hold a key. When one of Foundry's three names is already in the file with other content, the
result says that it is replaced.

Kilo and OpenCode each read a `.jsonc` and a `.json` in their folder. Foundry works on the
`.jsonc`, or on the `.json` when only that is there or when that one already holds Foundry's
entries.

**Remove** takes Foundry's three entries out again. If nothing else in the file has changed since
Foundry wrote into it, the file is given back byte for byte as it was before (from Foundry's own
copy). If you or the program changed the file in between, or another version wrote the entries,
only the three entries are taken out: everything else keeps its content, an empty `provider`,
`mcp` or `agent` block goes with them, and the white space around them can differ. A file that
Foundry made itself is left with its `$schema` line. The result says which of these it was.

The page shows for each program "not written", "written", "partly written", "written for another
router" (the address in the file is not the one shown: Write would change it, and the question
before a Write names the address) or "written, differs from this version" (after a release that
changes the agent, or after a hand edit: press Write again). Kilo reads its own config again by itself. OpenCode reads it when its server
starts, and its server keeps running in the background: see `opencode service --help` to restart it.

**Using it.**

- Visual Studio Code: open Kilo's chat panel and choose the agent **owner**.
- OpenCode: start it and choose the agent **owner** (`opencode run --agent owner "..."` for one
  message).
- It calls `owner_brief` at the start of a conversation and `owner_inbox` at the start of each
  later turn. When a change waits it gives you the link to the router's page.

**Checking it without a model call.**

```powershell
kilo config check
kilo debug agent owner
kilo mcp list
opencode debug agents
opencode mcp list
```

`kilo mcp list` and `opencode mcp list` connect to the Owner tools with your key and say
"connected". OpenCode says "No MCP servers configured" for the first seconds after its server
has started; ask again.

**Versions.** The form written is the one Kilo 7.8 and OpenCode 2.3 to 2.6 both read (Kilo
refuses OpenCode 2's own rule lists, and OpenCode 2 still reads this form). Tried with the
programs themselves: Kilo 7.8.32 and OpenCode 2.3.2 parse the files, show the rules in the order
written, and connect to the Owner tools. Kilo 7.8.40 and OpenCode 2.5.1 (the versions on the
slots) were checked against their source and documentation only, not run.

### Trying OpenCode's desktop and phone apps on the home network

Not tried by Foundry's build (no phone there, and no app was installed). To try it yourself:

1. On the PC, in a terminal where `FOUNDRY_OWNER_KEY` is set, start OpenCode's server so the
   home network can reach it: `opencode serve --hostname 0.0.0.0 --port 4096`. It prints a
   password for the server (user name `opencode`). Windows asks once whether the program may
   accept connections: allow it for private networks only.
2. On the PC, open `http://localhost:4096` in a browser, sign in with that password, choose the
   agent **owner** and ask "What waits for me?". That is the web screen.
3. In OpenCode's desktop app, and in its phone app on the same Wi-Fi, connect to the server at
   `http://<the PC's address>:4096` with that password (where the app asks for a server is
   the app's own matter and may differ by version). Choose **owner** and ask the same question.
4. What to look at: does the app connect at all; does the agent's question before a change
   arrive in the app; does a message typed in one screen show in the other.
5. Stop the server with Ctrl+C when you are done. While it runs, anyone on the home network who
   has the password can use the Owner agent, and with it your key.

A message posted to a session from outside did show live on a second attached connection of
OpenCode 2.3.2 (`POST /api/session/{id}/prompt`, read on `GET /api/event`). The screen itself
was not watched.

## What runs at once, and what waits

Every tool has the class it has in the chat. Its description at the door starts with it.

- **read, draft, preview:** run at once. The reads include the router's own pages of status and
  settings, with secrets taken out. A project has one settings draft, shared with the Automation
  page: the agent's draft calls change that one.
- **Every other class** (deploy, cutoffs, persona, sprint, decision, restart, tracks, memory,
  backend, router settings, admin) changes something. The call makes a **card** and the reply says
  so: nothing has changed yet, with the card's id and the link `<the router>/ui/automation#owner`. That link
  opens the Owner drawer, where an admin confirms or declines. The call is checked again when it
  runs. The card shows the whole call, every changed setting of a deploy with its full value, and
every step of a sprint plan. A deploy runs only the draft its card showed: when the draft changed
since, nothing is deployed and the agent asks again. A card waits 24 hours. The agent reads what became of it with `owner_card`. At most 50
  changes wait at once; the next one is refused until some are decided. The drawer shows every
  card that waits, and says so when one arrives while it is open.

Before v0.181.399 kinds of change could be ticked to run at once here
(`owner_tools.direct_classes`). That list is gone: the Owner key only asks. A value left in
`config.yaml` has no effect.

A card of the door is decided only in the Owner drawer, by an admin. No chat can decide it, and
the drawer decides no chat's card. The Owner key cannot sign in to the page, so the yes always
comes from another sign-in: an admin key, or your own user sign-in while users are on. A card that
was asked for under an admin key before v0.181.399 is still confirmed by a different sign-in than
that key.

The "auto-run" classes of the chat on the page (Chat -> Settings) do not apply at the door.

## The audit

Every call, refusal, card and decision of the door is in the chat's audit log under the name of
the key that called (or of the admin who decided), in the thread `owner-door`: Owner drawer ->
Audit. Actions sent to the coordinator or the Foundry Client are also in the control center's
action log, as from the chat. Switching the door or the standing goals on or off is
in the router's event log too.

## The owner's memory

A short list the Owner agent reads at the start of a conversation (`owner_brief`): what you said
should hold from now on. Four kinds:

| kind | for |
| --- | --- |
| `preference` | how you want things done |
| `approval` | a standing approval ("push each tagged release without asking") |
| `never` | something never to do |
| `decision` | a decision taken, with its date |

- It is the whole router's, stored in the router's database (table `owner_memory`). It is not the
  project memory of a game (that stays in the game's repository).
- Edit it in the Owner drawer: add, change the text, switch an entry off or on. Nothing is deleted.
- The agent adds or changes an entry with `owner_memory_add` / `owner_memory_edit` (class
  `memory`: a card).
- At most 500 characters per entry and 300 entries switched on.

### The import box

Owner drawer -> "Import many entries". One entry per line:

```
kind: text
```

- `kind` is `preference`, `approval`, `never` or `decision` (upper or lower case). Everything after
  the first colon is the text; runs of spaces become one.
- Empty lines and lines that start with `#` are skipped.
- **All or nothing.** One line with no `kind:`, an unknown kind, no text, or more than 500
  characters refuses the whole import and names the line numbers.
- An entry that is there already (same kind and text, switched on or off) is left alone and
  counted as "already there", and so is a line that stands twice in the paste. So a list can be
  pasted again, and it does not bring back what you switched off.
- At most 60,000 characters at a time.

```
# how I work
preference: Plain, short sentences in everything written for me.
approval: Push each gated, tagged release without asking.
never: Never restart the live stack while a sprint runs.
decision: 2026-12-22: sprints that need me run after all the others.
```

## The inbox

`owner_inbox` lists what waits for you, read anew at every call (the agent is told to call it at
the start of each turn; `owner_brief` carries it at the start of a conversation). It reads the same
tables the Inbox of the control center is built from, so what you answered at one screen is gone at
the other:

- changes of the Owner door that wait for your OK,
- open decisions, with options, the recommended one, and why a Lead escalation reached you,
- open questions and permission requests of a coding session,
- approvals,
- sprints stopped on a person,
- slots waiting for a Roblox sign-in, Studio hand edits, games that get no agents,
- new alerts (an alert about a sprint that is listed already is not listed twice; notices and
  acknowledged alerts are left out).

Each item names the tool that answers it (`answer_decision`, `answer_question`, `task_action`), or
says that it is answered on the router's page: an approval, a permission request, a sign-in, a
Studio hand edit and a card of the door are. At most 25 items of one kind are listed, and the
answer says how many are not. Approvals and stopped sprints are those of sprints that reported in
the last week, as on the page; of the new alerts the newest 40 are looked at. A part that cannot
be read is named, and the rest is still listed.

A goal that was reached is listed too, until you close it (see "Standing goals").

This is pull only: nothing is pushed into an open screen yet (phase 2 of the plan).

## Standing goals

Switched off by default (`owner_tools.goals`; the Owner drawer, "Standing goals"). A goal is
your own words plus a "done when" that the router can read from its own records. Your words
are a label. Only the "done when" is checked, and no model judges anything.

| done when | what the router looks at |
| --- | --- |
| `sprints_complete` | the sprints you name, in one project, are all COMPLETE. A cancelled sprint never counts, and the goal says so: it cannot be reached as written. A sprint the router has not seen yet is named as such. |
| `queue_empty` | every sprint the router knows for the project is COMPLETE or CANCELLED, and there is at least one. The router knows a sprint once the coordinator has reported it, and never forgets one: an old sprint left blocked or failed keeps this goal open until it is cancelled, and planned sprints the coordinator has not reported yet do not count. |
| `by_hand` | nothing. The goal is a note that stands until you close it. |

- **The check** runs on the router's own timer, about once a minute, and only looks when a
  sprint changed since its last look. It reads the control center's sprint table, which the
  coordinator fills. It asks no model and sends nothing anywhere. With the coordinator off,
  nothing changes and nothing is reached.
- **Reached** goals are marked, written to the router's event log, and listed in `owner_inbox`
  and in the drawer until you close them. A goal that holds already when it is added is
  reached at once. A sprint that goes back afterwards does not reopen
  the goal: you were told. Since v0.181.413 the control center shows an alert for it, within a
  minute, until you close the goal or switch goals off; to have it on your phone too, tick "goal" for that place (Alerts & digest,
  Which alerts).
- **The tools:** `owner_goals` reads them (and is part of `owner_brief`). `owner_goal_add` and
  `owner_goal_close` are changes of the class "memory": each waits for your OK as a card.
  A reached goal stays in the event log, and the closed goal stays listed with who closed it.
  The same three things are in the drawer.
- A goal that stands already, or one too many, is refused when it is asked for; no card is made.
- At most 40 goals stand at once; a goal names at most 40 sprints and holds 300 characters.
  Nothing is deleted: a goal is closed, and the last ten closed ones stay listed.
- Goals are the whole router's, like the owner's memory: one list, not one per project.
- The goals switch is its own: with goals on and the door off, the check still runs and the
  drawer still adds and closes goals; only the agent's tools need the door.
- After the upgrade to v0.181.386, press **Write** again in the Foundry Client: the Owner
  agent's list of tools that only read has one more name, `owner_goals`, and the client shows
  the written entry as differing until you do. Until then the agent asks before reading goals.

## The persona `Foundry-Owner`

The model behind the Owner agent. Added once, **switched off**: Claude Sonnet, then GPT. That
pinned route is its model list: when neither of the two can answer (not reachable, not allowed
right now), the request fails and says so; no other model answers in their place. To have a
local model behind them, add it to the route on the Personas page. It is an
ordinary persona: change its routes on the Personas page. A persona of that name that exists is
left as it is, and one you delete is not made again. The client key your Kilo or OpenCode sends for
model calls must be allowed to use it.

## Settings

| setting | default | where |
| --- | --- | --- |
| `owner_tools.enabled` | off | Automation -> Chat -> Owner... |
| `owner_tools.goals` | off | the same drawer, "Standing goals" |

All are saved by an admin only and apply at the next request. No chat changes them without
Full admin, and the door, which never has Full admin, cannot change them at all.

## Limits of this release

- No model has called the Owner tools through Kilo or OpenCode in Foundry's own tests: both
  programs were connected to a router with no model behind it. The first real conversation is
  yours.
- The agent's list of tools that only read is the router's list of the same release. With a
  newer router and an older client a new reading tool asks first; press Write after an upgrade.
- Kilo keeps its own settings in the same file and may write to it; Foundry finds its entries by
  their names (`foundry-owner`, `owner`). An agent of your own called `owner` would be replaced:
  the preview shows it.
- A bare OpenCode with no provider answers with OpenCode's own hosted model. The agent `owner`
  is tied to the router's model, but another agent you pick in OpenCode is not.
- The chat on the router's own page does not have the `owner_*` tools.
- The tool list is long (about 75 tools); it costs context in every Owner conversation.
- No push: a new decision appears at the next `owner_inbox`.
- The router knows a proxy by the headers it adds. A forwarder on the router's own machine that
  adds none (an SSH port forward, a plain TCP tunnel) looks like the machine itself, and a proxy
  that replaces `X-Forwarded-For` instead of adding to it hides a proxy in front of it. Do not
  publish the router's port that way while the door is on; the key is then the only check.
- A config restore or import leaves `owner_tools` as it is.
