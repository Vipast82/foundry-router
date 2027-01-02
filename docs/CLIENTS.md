# Client keys, scopes and correlation

Give every client its own Foundry key so requests, budgets and the logs know
**who** asked, and so each client only reaches what it should.

## Managing clients in the web UI (recommended)

**Access → Clients & keys** does all of this without editing files:

- **Add a client.** Pick a preset (Cline, Kilo, coordinator, Open WebUI,
  training pipeline, admin) or custom, then set its name, scopes, an optional
  persona restriction and a note. Foundry generates a key (`fnd_…`) and shows
  it **once**, with the exact steps to connect that program. Only a SHA-256
  hash is stored in config.yaml, so the key never appears in config history
  or export bundles.
- **Secrets scope** (v0.159.0): a Studio slot or another machine pulling its
  keys from the central store (preset **slot**; docs/SECRETS_STORE.md). It is
  limited by `projects` (empty = the `shared` group only), `slots` and
  `secret_names`, all of which are on the Add and Edit forms.
- **Edit** scopes, personas, projects, note or enabled; **New key** rotates (the old key
  stops working at once); **Delete**. The name is the client's identifier in
  logs, budget rules (`match: {client: …}`) and the Work view, so it isn't
  renamed. A deleted key's name is never given out again on this page or on
  My account (v0.181.339): its usage and records stay with that name. Rotate a
  key (**New key**) to keep its name.
- **An admin key limited to projects** (v0.181.429: scope admin alone and a `projects` list) can
  change only what belongs to those projects, also when it signed in on a page, and a list set later
  holds for a sign-in that is open. Of the admin pages it reads the router's state, without the
  logins in it. In its projects it changes the settings as far as the project's owner may (what
  only an admin changes there, commands and slots among it, stays an admin's, and so does a project's first
  deploy), their repo changes except scripts and `run:` steps, and the grading of their sprints.
  On the coordinator's addresses it reads and changes only its projects' tasks, sessions and
  events, and the training addresses there refuse it.
  Of the captured conversations, the training datasets, the episodes, the requests, interventions, tool
  calls and events, and on the Work page, it gets its projects' only. The prepared dataset, the app log,
  the lessons, the insights, the daily digests and the diagnostic bundle are one for all projects, and
  media jobs name no project: they need an admin key without a list. Where a page lists the calls of
  all projects, their error lines are empty for it.
  Every other change, a look at keys, users, secrets and backups, and the questions to the history file
  (Monitor, History) need an admin's sign-in or an admin key without that list. While the web UI is protected, the last admin key without one cannot be limited, turned off or deleted here. When a
  router without users has only a limited one left, take `projects` off that key in config.yaml on
  the router's machine and restart it; `usage_go_on --new-key` does not help there.
- **A coordinator's key made by hand with a `projects` list** (scope orchestration, with or without
  admin) registers its PC's ssh key for the slot hosts of those projects; every other host refuses the
  PC, and a slot that is new in a project lets it in within 5 minutes (the coordinator waits for that and
  tries again by itself). An admin and coordinator key with a list reads and posts
  only its projects' work and training data, and the training mirror needs a key without one. So the list must name every
  project that PC runs. A PC with a key for each project: its ssh key counts for the projects of the key
  that registered it, and for those it asked to run with its other keys in the last week; one key that
  names them all is simpler. What a PC ran with such a key in the week before the update to this rule goes on until
  an admin answers the note beside the key: **Add to the list**, or **Keep to the list**. The keys an
  enrolled workstation got, and a coordinator's key without a list, work with every slot host as before.
- **The Foundry Client with a key made by hand that has a list** gets no phone-service token (an old one
  stays): give the client a key of its own with the operator scope and without a list as
  `FOUNDRY_CLIENT_KEY`, or enroll the PC.
- **Access** settings:
  - requests without a key: allowed or refused (`mode`);
  - keys that match no client: refuse or let through (`unknown_keys`);
  - protect the web UI (`protect_admin`, refused until this browser holds an
    admin key, so you can't lock yourself out).
- **Keys that matched no client.** Programs sending a key Foundry doesn't
  know, by fingerprint (never the key), with what it looks like
  (placeholder, OpenAI-style, old Foundry key…), path, address and user
  agent.

**Access → Helpers & limits** sets each backend's `helpers_allowed`,
`max_concurrent` and `queue_timeout_seconds` from a form, with the sessions
holding slots right now.

### "unknown Foundry client key"

In `optional` mode a program that sends **no** key still works (as
`anonymous`). A program that sends a key matching no client is refused once
any client exists. Cline's OpenAI-compatible provider always sends whatever
is in its API Key field, so after you add your first client (e.g. for Kilo),
Cline's placeholder key starts being refused. Fix it by making a client for
Cline and pasting its key into Cline. The refusal says what kind of key arrived
("this program sent a short placeholder (7 characters)", "a Foundry key
(deleted, rotated or mistyped)"), and **Access → Clients & Keys** lists each
refused key by fingerprint with the sending address and program. While you roll keys out, you can
instead set "keys that match no client" to *let through as anonymous*.

Keys written in config.yaml by hand (below) keep working alongside managed
ones; "New key" on such a client converts it to a managed key.

```yaml
clients:
  - name: kilo
    key: "${FOUNDRY_KEY_KILO}"
    scopes: [inference, media]        # chat/completions + image jobs
    personas: [Foundry-Kilo-Local, Foundry-Kilo-Review]   # optional limit (exact ids)
  - name: coordinator
    key: "${FOUNDRY_KEY_COORDINATOR}"
    scopes: [inference, orchestration]
    personas: [Foundry-Kilo-Review, Foundry-Kilo-Deep-Review]   # reviewer roles only
  - name: cline
    key: "${FOUNDRY_KEY_CLINE}"
  - name: openwebui
    key: "${FOUNDRY_KEY_OPENWEBUI}"
  - name: admin
    key: "${FOUNDRY_KEY_ADMIN}"
    scopes: [inference, media, admin]

client_auth:
  mode: optional        # optional | required
  protect_admin: false  # true: the web UI/API needs an admin-scoped key
```

| Scope | Reaches |
|---|---|
| `inference` | Ollama `/api/*` and OpenAI `/v1/*` chat, completions, responses, embeddings, model lists |
| `media` | `/v1/images/*`, `/v1/audio/*`, `/media/*`, `/mcp/media` (image jobs, artifacts, speech; see docs/MEDIA.md, docs/CLIENT_COMPAT.md §6) |
| `admin` | `/admin/*` (the web UI's API; the `/ui` page shell itself is static) |
| `owner` | the Owner tools (`/mcp/owner`, docs/OWNER.md) and nothing else: it reads and asks, an admin confirms on the Automation page. A key with it has at most `inference` and `media` beside it, and opens no other `/mcp` address (v0.181.399) |
| `orchestration` | `/v1/foundry/work/*`: a development coordinator's session bindings, task state and events (docs/COORDINATOR.md) |

Beside the clients there is a second list, *Keys for the chat with the Owner* (v0.181.434): keys that open
the chat with a project's watching Owner as the model `Foundry-Owner-<project>` and nothing else
(docs/OWNER_WATCH.md). They are kept in the router's database, not in config.yaml.

- **Sending the key:** `Authorization: Bearer <key>` (OpenAI clients: Kilo,
  Cline's OpenAI Compatible provider, OpenWebUI, AnythingLLM), `x-api-key`, or
  `x-foundry-key`.
- **`mode: optional`** (default): keyless requests still work as client
  `anonymous`, so existing clients keep running while you hand out keys. A key
  that matches no client (a typo, a disabled client) is always refused.
- **While users are on** (Access → Users), a call without a key is a caller of
  its own with only the rights set there (v0.181.371): the personas in "Without a
  key" (none by default: it is refused), over local models only (v0.181.426),
  never a backend in an agent assignment group, and pictures, speech and video only when
  "and media" is ticked. Its session headers name no other session. The page lists
  the programs that called without a key in the last week: give each one its own
  key before you turn users on.
- **`mode: required`**: inference and media need a valid key. Switch once every
  client has one. The liveness endpoints (`/`, `/api/version`, `/health`) and
  `GET /v1/foundry/release-source` (which source Foundry-Router's code comes
  from, v0.181.357) stay open. The last one gives the LAN copy's read-only account
  only to a caller with an enabled key that may do more than use models (not
  `inference` and `media` alone), over the router's own https
  (v0.181.363, [INSTALL_GIT_SERVER.md](INSTALL_GIT_SERVER.md) 7b).
- **`personas:`** limits a client to those personas: `/v1/models` and
  `/api/tags` list only them, and any other persona or raw backend model name
  is refused with `model_not_allowed`.
- **`protect_admin: true`**: the web UI asks once for an admin key and keeps it
  in the browser.
- Hermes agent caller tokens keep working (client `agent:<name>`).

### Keys given to users (Access → Users, v0.181.338)

While users are on, a key an admin gives to a user who is not an admin has extra limits:

- **Connections and models (v0.181.426).** It reaches only what an admin gave that user, with
  limits of its own: [USER_ACCESS.md](USER_ACCESS.md).
- **Personas.** The Users card has a personas field per user (empty = every persona). The
  user's keys reach only those personas; a key's own persona list still applies inside it
  (a key and user list with nothing in common reach nothing).
- **Foundry-MCP (`/mcp`).** The key is accepted there, but sees only tools its allowed
  personas grant (every persona's when not limited) and never the servers listed under
  "hidden from users" on the aggregator card (default SQLite and memory).
- **Agent numbers.** With agent assignments enforced, the calls the user's keys make with no
  bound coordinator session count against the user's own row, like their projects'
  implementer sessions: each of the user's sessions (its session header, else one per key and
  persona) counts as one agent while a call of it is in flight.
- **Training records.** `capture/records?include_users=1` (the users' left-out rows too)
  needs a key with the admin scope.

Two more settings on the Users card, both for while users are on:

- **Host name check** (off by default): the router answers only requests that name it by an
  address, `localhost`, its own names (the machine's names and the HTTPS certificate's) or the
  extra names listed (a leading `*.` matches any sub-name, e.g. `*.ts.net`). Other names get
  421. This stops a web page from trying passwords through DNS rebinding. Saving it is refused
  when it would refuse the page doing the save, and the card lists the names clients used in
  the last day that it would refuse: add them first (a router in Docker knows itself only by
  its container id, so add its LAN name). A wildcard needs two labels after `*.`. The name in the
  router's public address (Access → Secrets → Transport) is answered while a trusted proxy is set.
- **Foundry-MCP token:** users cannot be turned on while the aggregator is on with no token.

Behind a reverse proxy the address allow-list and the sign-in limits use the client's own address, once
the proxy is named as trusted: [INSTALL_ROUTER.md](INSTALL_ROUTER.md), section 6. Clients and machines
can use the DNS name with no fingerprint when its certificate is one they trust by themselves.

## Correlation ids

A client can tag requests so a coding session and its helper runs can be
followed end to end; Foundry records them with the client id in the request
log. They are never guessed from prompt text.

| Header | Meaning |
|---|---|
| `x-foundry-session` | the coding session (e.g. one Kilo task) |
| `x-foundry-task` | this helper run / sub-task |
| `x-foundry-parent-task` | the task that started it |

Without `x-foundry-session`, the client's own session header is used:
**Kilo and OpenCode send `x-session-id`** (their session id) on every model
call, so Kilo traffic is grouped per session with no client change.

### Work bindings (development coordinator)

A coordinator that starts coding sessions registers each one with
`POST /v1/foundry/work/sessions {session_id, project_id, task_id, run_id,
role, parent_session_id, persona}` (client scope **`orchestration`**). From
then on every call carrying that session id is recorded, budgeted and traced
with its project, coordinator task (sprint), run (attempt) and role, and its
parent session as `parent_task_id`. A session id stays bound to one project
(re-binding it to another is refused, 409). See docs/COORDINATOR.md.

### Refusal categories

Foundry's own refusals carry a machine-readable category, so an automated
client can decide without parsing the message: `category` in Ollama-style
bodies, `error.foundry_category` in OpenAI-style ones.

| Category | Codes | What to do |
|---|---|---|
| `budget` | `budget_denied` | wait for `reset_seconds` / `Retry-After` |
| `pause` | `paused` | wait for an operator to resume the pause switch |
| `route` | `route_unavailable`, `queue_timeout`, `list_unavailable` (none of the persona's own models can answer) | retry later, or report a blocker |
| `config` | `persona_disabled`, `image_persona`, `model_not_allowed` | needs a person |
| `auth` | `invalid_api_key`, `missing_api_key`, `insufficient_scope` | fix the key |

A strict persona whose only route is paused now answers `paused`, not
`budget_denied`.

## What every response tells the client

`x-request-id`, `x-foundry-client`, `x-foundry-persona`,
`x-foundry-served-model`, `x-foundry-served-backend`, `x-foundry-route-mode`,
`x-foundry-routing` (`strict` / `flexible`).

Refusals use standard error objects with a machine-readable `code`:
`invalid_api_key`, `missing_api_key`, `insufficient_scope`,
`admin_key_required`, `model_not_allowed`, `route_unavailable`,
`list_unavailable`, `budget_denied` (HTTP 429).
