# The Owner door

*Since v0.181.382. Plan: [plans/OWNER_SEAT_PLAN.md](plans/OWNER_SEAT_PLAN.md), phase 1, router side.*

The operator chat on the router's Automation page can read the sprints, the settings, the usage
and the stack, and change them through typed tools the router checks. The Owner door offers the
same tools as a tool server (MCP), so an "Owner" agent in Kilo's chat panel in Visual Studio Code,
or in OpenCode, can run the factory from the owner's own machine.

One catalog stands behind both. A tool, its checks and its class are the same at the door and in
the chat on the page.

It ships switched off. Nothing changes for an installation that does not switch it on.

## What it is

- **Address:** `<the router>/mcp/owner/` (Foundry-MCP's base path plus `/owner`; with or without
  the last slash). Streamable HTTP, one JSON answer per call. Nothing of a caller is kept between
  requests.
- **Tools:** every tool of the operator chat except `ask_operator` (the agent asks you itself) and
  `admin_call`, plus six of its own: `owner_brief`, `owner_inbox`, `owner_memory`,
  `owner_memory_add`, `owner_memory_edit`, `owner_card`.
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
4. It carries a Foundry client key, as `Authorization: Bearer <key>`, that
   - has the **admin** scope,
   - is **not limited to projects or personas**,
   - is not a user's key: a key given to a user who is not an admin never opens the door, with
     users on or off, and neither does the key of a user who is switched off,
   - is switched on.

A refused request is in the router's log (one line a minute for an address), not in the audit.

The shared Foundry-MCP token (`mcp_aggregator.token`) does **not** open the Owner door. That token
is handed to other programs (Claude apps, AnythingLLM, Open WebUI). It still opens `/mcp` as before.

Whoever holds such a key can do what the operator chat can do. Treat it like the admin key it is:
make one key for the Owner agent alone, keep it in an environment variable on your own machine,
never in a file, and revoke it on Access -> Clients & Keys when in doubt. A revoked key stops
working at the next request.

## Switching it on

1. **Foundry-MCP must be on** (the router's main page, Tools, Foundry-MCP). It mounts the address
   when the router starts. If you switch Foundry-MCP on now, restart the router once.
2. **Make the key.** Access -> Clients & Keys -> new key, for example `owner-agent`: scope `admin`,
   no projects, no personas. Copy it once.
3. **Sign in on the router's page as an admin**: with a key that has the admin scope and is not
   limited to projects, or (while users are on) as a user who is an admin. An operator's sign-in
   can look at the Owner drawer and change nothing.
4. **Automation -> Chat -> Owner...**: tick "Let an Owner agent use the chat's tools at this
   address", Save. It holds from the next request; no restart.
5. **Switch the persona on**: Personas -> `Foundry-Owner` (see below).
6. On your machine, put the key into the environment variable the Owner agent reads. The agent
   files for Kilo and OpenCode are written by the Foundry Client from v0.181.383 on.

The users setting changes none of these steps. With users off, steps 2 and 3 use keys; with users
on, step 3 can also be your own sign-in, and the key of step 2 must belong to an admin (a key with
no owner is the first admin's).

## What runs at once, and what waits

Every tool has the class it has in the chat. Its description at the door starts with it.

- **read, draft, preview:** run at once.
- **Every other class** (deploy, cutoffs, persona, sprint, decision, restart, tracks, memory,
  backend, router settings, admin) changes something. The call makes a **card** and the reply says
  so: nothing has changed yet, with the card's id and the link `<the router>/ui/automation#owner`. That link
  opens the Owner drawer, where an admin confirms or declines. The call is checked again when it
  runs. A card waits 24 hours. The agent reads what became of it with `owner_card`. At most 50
  changes wait at once; the next one is refused until some are decided. The drawer shows every
  card that waits, and says so when one arrives while it is open.
- **Run at once, without a card** (`owner_tools.direct_classes`, empty by default): a class you
  tick in the Owner drawer runs at the door at once. The idea: the Owner agent is set to *ask
  before each changing tool*, so the screen in front of you has asked already. Tick a class only
  when your agent really asks. `admin` and router settings can never be ticked. A call a tool
  marks as "always a card" stays a card.

A card of the door is decided only in the Owner drawer, by an admin. No chat can decide it, and
the drawer decides no chat's card.

The "auto-run" classes of the chat on the page (Chat -> Settings) do not apply at the door.

## The audit

Every call, refusal, card and decision of the door is in the chat's audit log under the name of
the key that called (or of the admin who decided), in the thread `owner-door`: Owner drawer ->
Audit. Actions sent to the coordinator or the Foundry Client are also in the control center's
action log, as from the chat. Switching the door on or off, and a change of the ticked classes, is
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
  `memory`: a card, unless ticked).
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
decision: 2026-12-22: the Owner's models are Sonnet, then GPT, then local.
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

This is pull only: nothing is pushed into an open screen yet (phase 2 of the plan).

## The persona `Foundry-Owner`

The model behind the Owner agent. Added once, **switched off**: Claude Sonnet, then GPT, then the
local model (no allow-list, so a call both paid models are denied goes to the local one). It is an
ordinary persona: change its routes on the Personas page. A persona of that name that exists is
left as it is, and one you delete is not made again. The client key your Kilo or OpenCode sends for
model calls must be allowed to use it.

## Settings

| setting | default | where |
| --- | --- | --- |
| `owner_tools.enabled` | off | Automation -> Chat -> Owner... |
| `owner_tools.direct_classes` | none | the same drawer, "Run at once, without a card here" |

Both are saved by an admin only and apply at the next request. No chat changes them without
Full admin, and the door, which never has Full admin, cannot change them at all.

## Limits of this release

- The router side only. The agent definition for Kilo and OpenCode (prompt, model, reading tools
  allowed, changing tools and file edits set to ask, the key as an environment variable reference)
  comes with v0.181.383.
- The chat on the router's own page does not have the six `owner_*` tools.
- The tool list is long (about 75 tools); it costs context in every Owner conversation.
- No push: a new decision appears at the next `owner_inbox`.
- The router knows a proxy by the headers it adds. A forwarder on the router's own machine that
  adds none (an SSH port forward, a plain TCP tunnel) looks like the machine itself, and a proxy
  that replaces `X-Forwarded-For` instead of adding to it hides a proxy in front of it. Do not
  publish the router's port that way while the door is on; the key is then the only check.
- A config restore or import leaves `owner_tools` as it is.
