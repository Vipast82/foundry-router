# Coordinator control center

Foundry v0.115.0. One page for a coordinator's work: live transcripts of the worker
and its helpers, published reasoning, tools, to-dos, MCP and routes; an action-required
inbox with visual and audio alerts; detailed replies to questions; permission and visual
approvals; operator instructions; and coordinator commands.

Open it from **Monitor → Coordinator work**: the **Open control center** button, a task's
**live view ↗**, or a session's **open ↗**. You can also go to `/ui/control` directly.

Looking is always read-only. Every change is a typed **operator action**. The
coordinator process that owns the engine re-checks it and applies it with its own
methods. Foundry never edits coordinator state, never talks to Kilo, and the page
never runs model calls.

```text
 Windows workstation                                         Foundry (192.168.0.112:11435)
 ┌──────────────────────────────────────────────┐            ┌──────────────────────────────┐
 │ kilo serve :4096 ◄──GET + /event (read-only)─ telemetry   │ POST /v1/foundry/telemetry/* │
 │        ▲                                    bridge ──────►│  redact → store → alerts     │
 │        │ prompt / reply / abort             (bridge cmd)  │  watchdog (own timer)        │
 │ coordinator engine (run --control) ◄─claim/report──────── │ /v1/foundry/control/*        │
 │   SQLite store (single owner)                             │                              │
 └──────────────────────────────────────────────┘            │ /control/api/* + SSE ◄──── browser(s)
                                                              └──────────────────────────────┘
```

## Setup

1. **Foundry** (after this version is deployed): Access → Clients & keys.
   - Make a person key with the **operator** preset (scope `operator`). Optional:
     restrict it to projects (`projects: [animaluprising]`).
   - Optional: make a **bridge** key (scope `telemetry`) for the bridge. If you skip it,
     the bridge uses the coordinator key (`orchestration` is accepted for telemetry).
     The coordinator key does **not** get admin, and its persona allowlist is untouched.
2. **Workstation bridge** (read-only; safe next to a running coordinator). In a terminal
   that has `KILO_SERVER_PASSWORD` and `FOUNDRY_COORDINATOR_KEY` loaded (see the runbook):

   ```powershell
   .\.venv\Scripts\python.exe -m foundry_coordinator --profiles .\foundry_coordinator\projects bridge
   ```

   `--once` makes one pass and exits. `--replay N` sets how many existing sessions to
   re-read from Kilo at start (default 40). `--no-events` polls only. To use a separate
   telemetry key, add `[telemetry] key_env = "FOUNDRY_TELEMETRY_KEY"` to the profile.
3. **Operator actions** need the engine owner to run the control channel. This means
   restarting the coordinator loop with `--control` (and optionally `--telemetry`,
   which runs the bridge in the same process):

   ```powershell
   .\.venv\Scripts\python.exe -m foundry_coordinator --profiles .\foundry_coordinator\projects run --poll 3 --control
   ```

   Until then, actions wait as **accepted** and expire unclaimed. Nothing is sent.
4. Sign in at `/ui/control` with the operator key. Foundry sets an HttpOnly,
   SameSite=Strict cookie (path `/control`, 12 h by default). The page doesn't keep the
   key.

Optional profile settings:

```toml
[telemetry]
context_checkpoints = [140000, 190000]   # markers on the context bar (operational, not limits)
key_env = "FOUNDRY_TELEMETRY_KEY"        # bridge key; default: [foundry] key_env
```

## Sprint progress header (v0.128.0)

A band above the panes answers "where is this task, and does it need me?":

- **Phase line** `PLAN → BUILD → VERIFY → REVIEW → CLOSE`, from the task
  state (QUEUED/READY = PLAN, IMPLEMENTING/CHANGES_REQUIRED = BUILD,
  VERIFYING, REVIEWING, APPROVED/CLOSING = CLOSE). A waiting, paused or
  blocked task keeps the phase its session was in and colours it (amber
  waiting, red stopped). Hover a phase for what happens in it.
- **BUILD steps**: ticked out of the plan's total, as a bar and in the BUILD
  chevron itself. Both numbers are the engine's own record from the last
  committed partial BUILD (`open_steps`, `total_steps` from
  `engine._build_total`); never read from model text. The engine keeps at
  most 12 open rows, so with more open the count says "≤ N" and "12+ open".
  A coordinator older than v0.128 reports no total: the header shows the
  open count only and says so.
- **Next step**: the first open row of the committed checklist.
- **Session to-do**: Kilo's own list for the current session (done/total and
  the item in progress). It is the model's bookkeeping, not acceptance.
- **Required work**: the obligations count, with the reminder that they close
  together at the final gate, so "22 open of 24" mid-BUILD is expected.
- **Coordinator**: what it is doing in plain words, the blocker text when
  blocked or failed, attempt and session counts.
- **Needs you**: pending questions/permissions for this task, unanswered
  decisions, a Lead case that needs Victor, a blocker to clear. Each button
  opens the right place (answer composer, inbox, coordinator command).

- **Background work** (v0.130.0), while the task is VERIFYING: the studio
  gate (phase, stories done of total, elapsed of the limit, log path) or the
  vision review (batches done of total, CHANGES so far, findings), and helper
  units still in progress with their last report. None of these is a Kilo
  session, so without this block the panes look idle. Elapsed time is
  counted in the page from the start time; a record not updated for 10
  minutes says so.

Fold it to one line with ▾ (remembered); on a phone it starts folded.
Settings → Follow & history → *Sprint progress header* hides it.

## What it shows, and where it comes from

| Area | Source | Notes |
|---|---|---|
| Task state, phase, attempt, active session, transitions, findings, checks, reviews, approval card | coordinator SQLite store, opened read-only by the bridge | The coordinator's verdict is shown as is. The page never marks anything done. |
| Sessions tree (worker, repairs, closeout, helpers) | coordinator `sessions` + Kilo `/session/{id}`, `/children` | Finished sessions stay in history. "missing" means Kilo returned 404. |
| Session status | Kilo `/session/status`; absent means idle | Each status shows where it came from. A Foundry binding alone shows as "bound (no Kilo data)". |
| Messages, text, published reasoning, tools, retries, compaction | Kilo `/session/{id}/message` plus `/event` (`message.part.updated`, `message.part.delta`, …) | Only the reasoning text Kilo publishes. Provider metadata, including encrypted reasoning, is dropped. If there's no reasoning part, the page says "Not provided". |
| To-do | Kilo `/session/{id}/todo` | If the endpoint is unsupported, this shows as unavailable. Nothing is inferred from prose. |
| MCP | Kilo `/mcp` (live) + `/config/effective` (configured) | Covers the whole workspace. Disabled servers are listed. History shows the snapshot in force at the time, or "unknown". |
| LSP / indexing / memory | `/lsp`, `/indexing/status`, `/memory/status` | Kept separate from MCP. Endpoints that are missing show as "unsupported". |
| Context limits | Kilo model metadata (config projection) and the Foundry persona declaration | Disagreements between the two are shown. The bar uses Kilo's value because Kilo compacts at it. |
| Calls, served route, fallback, speeds, in-flight calls, media jobs | Foundry `request_log`, `perf_samples`, `usage_events`, `media_jobs`, joined by `x-session-id` / `request_id` | Read at query time and never copied, so nothing is counted twice. |

### Capability map (verified against this code; Kilo server 7.8.8, extension SDK 7.8.12)

- **Real data**
  - Session tree, status, messages and parts, published reasoning, tool input, output,
    timing and status.
  - Pending questions and permissions. To-do. Workspace MCP status. Effective config
    (allowlisted).
  - Coordinator lifecycle, checks, reviews and approvals. Foundry's measured calls,
    timings and fallbacks.
- **Probed at runtime**
  - Every Kilo endpoint is checked as the bridge runs. A 404 is recorded as unsupported
    (shown in the bridge heartbeat's `capabilities`).
  - Event names come from the 7.8.12 SDK. Because the server is 7.8.8, the bridge also
    re-reads busy sessions in full every 30 s (every poll without `/event`) and once
    after they settle.
- **Not available**
  - Raw provider reasoning that Kilo doesn't publish, and per-call prefill/decode for
    backends that don't report them (shown as N/A).
  - Past MCP states before capture began, and content deleted from Kilo.
  - Exact current context when providers count cached tokens differently. The formula is
    shown, along with Foundry's measured prompt tokens.
- **Per-helper MCP permission**: shown only from the agent's boolean `tools` switches in
  Kilo config. Session permission rules can still deny a tool. The page says so.

### Honest metrics

- **Current context** = the latest assistant call's prompt (input + cache read + cache
  write, as Kilo reported). It is never a sum over the session.
- **Decode speed** = output tokens ÷ decode time (Foundry `perf_samples`, `timing_src`
  shown). **End-to-end** is labelled separately.
- **Session decode average** = Σ output ÷ Σ decode time. It is not a mean of rates.
- **Cache hit** always names its denominator.
- **Two ledgers**: Kilo's per-message tokens and Foundry's measured calls are shown
  separately ("do not add").
- **Cost**: $0 is labelled "reported $0 / unpriced". It doesn't prove the service is free.
- **Quiet streams**: a long stretch with no new output on a busy session is labelled as
  such. It is not reported as a crash.
- **Verification panel** (v0.121.7): each task carries a derived `verification_view`
  (control_center.py). Checks and the latest review show the SHA and time they ran
  against. They are labelled "previous run" while a new round is in progress
  (READY/IMPLEMENTING/CHANGES_REQUIRED, and VERIFYING/REVIEWING for results not yet
  replaced). When the workspace HEAD, or the task head if HEAD is not reported, differs
  from the checked or reviewed SHA, the panel says "checks are for an older revision".
  The attempts line shows any recovery authorized after the budget ran out, for example
  "3/3 attempts used · operator recovery authorized (fresh budget)". Recovery comes from
  a live or applied `unblock` action, a recorded BLOCKED/FAILED→READY operator
  transition, or a retry-guidance extra attempt (only if the bridge forwards
  `retry_guidance`). Without one, the line reads "final attempt in progress" or
  "budget exhausted, stopped". The panel only reports these facts; it decides nothing.

## Alerts

Each alert has a stable dedupe key, so the same event never alerts twice.

| Alert | Raised when | Severity |
|---|---|---|
| question / permission | Kilo has a pending request on a task session or helper | critical |
| approval | task is AWAITING_HUMAN with a human approval kind | critical |
| blocker / failure | task BLOCKED / FAILED | high |
| coordinator error | engine `error` event | high |
| heartbeat lost | coordinator or bridge stops heart-beating (**Foundry watchdog**, every 15 s); Kilo unreachable from the bridge; engine's own store beat stale (seen by the bridge) | high |
| completion / queue exhausted / budget wait | COMPLETE, nothing left to run, paused until a reset | info |

Statuses are new → acknowledged → resolved / answered / expired. **Acknowledging marks
an alert as seen and nothing more.** It doesn't answer, approve or unblock anything.
Alerts resolve themselves when their cause goes away; a request answered here shows as
"answered".

### Delivery: what really happens

| Channel | Works when | Doesn't work when |
|---|---|---|
| Visual (toast, bell, inbox, tab title) | any control-center page is open | — alerts stay stored and appear when a page opens |
| Sound (Web Audio, distinct tone per class) | a page is open **and** you pressed Enable sound / Test sound (browser autoplay rule) | page closed, browser closed, workstation asleep, host offline. The page shows "Enable sound" if the browser blocked audio |
| Browser notification | a page is open and you allowed notifications | page closed. No background push service is installed |

- **One tab plays sound.** Web Locks (with a localStorage lease as fallback) picks the
  tab, and played alert ids are shared through BroadcastChannel.
- **Controls**: mute, volume, snooze, quiet hours (in your time zone, default
  America/Chicago), and repeat-until-acknowledged for critical alerts (bounded). Silent
  mode keeps visual alerts and counts.
- **History**: every delivery (shown / played / blocked / suppressed / notification) is
  logged per alert. The inbox shows it.

### The watchdog and its limits

Foundry checks source heartbeats on its own timer, so a crashed coordinator can't hide
its own crash. The page tells apart:

- a dropped browser stream ("Reconnecting" / "Foundry unreachable")
- a stale bridge
- Kilo unreachable (as reported by the bridge)
- a stopped engine loop (its store beat is stale)
- a missing control channel ("control: off")

**Not covered:**

- If Foundry itself is down, it can't alert. The page shows "Foundry unreachable". No
  separate supervision is configured for the Foundry service (see OPERATIONS.md for how
  it is deployed).
- Sleep and quiet execution can't be told apart from outside. A quiet busy session is
  labelled, not called a crash.

### Coordinator down, pushed alerts and the daily digest (`alerts.py`)

Settings: dashboard → Monitor → **Alerts & digest** (stored under `alerts:` in config.yaml).

- **Coordinator down.** When the freshest coordinator heartbeat is older than
  `coordinator_down_minutes` (10), one critical `stack_down` alert is raised, and one
  `stack_recovered` alert when heartbeats return. The state is in the database: a router
  restart neither repeats it nor raises a false one (the coordinator gets the full window
  after a router start).
- **Push policy.** Every alert stays on this page. Only these classes are pushed to the
  webhook, each switchable: `product_decision` (decisions of class product, approvals,
  Kilo questions), `user_action` (user_action blockers and decisions, Kilo permissions),
  `image_ask` (the 2D-asset decision), `stack_down`, `self_repair_exhausted`,
  `prep_failed`, `pause_forgotten`. The decision class is read from `class` (then
  `alert_class`, `decision_class`); a coordinator without classes falls back to the kind
  (recovery/no-progress/review-access/lead escalations are automation: digest only).
  Coordinator events raise the last three when their kind, or `detail.alert_class`, names
  the class (or a `self_heal` event has `exhausted: true`). `storage` (since v0.181.411):
  a disk that is nearly full or will be soon, or a thing over its limit (docs/STORAGE.md).
  `goal` (since v0.181.413): a standing goal is reached (docs/OWNER.md); not sent until ticked.
- **Places** (`alerts.ways`, since v0.181.407). Any number of them: a phone through ntfy
  (`Title`, `Priority`, `Tags` and a link to this page as headers), a JSON address (`{title,
  text, class, severity, ts, source, link}`) or an e-mail. Each has its own classes, "only
  critical ones" and "the daily digest too". The one address of earlier versions becomes the
  first place, `phone`. Without a place the page says so on top: "No alert leaves this page".
  A token is kept in `provider-keys.env`, a mail password in the secret store; both are
  write-only here and belong to the server they were typed for: another server or user needs
  them typed again. While the Owner seat is on, only the owner changes the places, switches
  alerts off or changes the link in them.
- **Sending.** Through an outbox per place: retries after 30 s, 1, 2, 4, 8 min, then every
  15 min for a day (a critical alert for a week); a 4xx other than 408/429 is final, but a
  critical alert is tried again after `repeat_minutes`. Log lines name the host only, never the URL or token. A critical
  alert nobody has read comes again (`repeat_minutes` 30, `repeat_times` 3). In the quiet hours
  (off at first) all but critical ones wait and come as one message.
- **E-mail** leaves your network, so it says less: the kind of alert, the provider or
  connection, figures, the time, what to do and the link. Never the alert's own text. Always
  encrypted (TLS or STARTTLS) with the certificate checked, at most `max_per_hour` (6) mails.
  Use an app password of your mail provider, not your account's own. At many providers an app
  password can also read the mailbox (Gmail is one): a mailbox used for nothing else is safest.
- **Your own ntfy.** On the router's machine, as root: `bash <router>/app/install/ntfy.sh`. It
  starts one small container (version pinned in `install/pins.env`) that answers on the
  machine's home address only and is closed to everybody without a sign-in, shows the phone's
  password once, and leaves the rest for "Connect it" on this page. `--again` makes new
  passwords, `--remove` takes it away. Messages wait three days for a phone that is away. An
  iPhone shows them late: only a server on the internet can wake an app there.
- **The phone away from home** (`alerts.ways[].outside_url`, since v0.181.409; optional). With a
  name and a proxy with a certificate of your own, run the script once more with `--outside
  https://ntfy.example.com`, then "Take it over" on this page. Topic, user and password stay, and
  so do the tokens: the router and the Client go on using the home address. The QR code and the
  steps for the phone then name the outside address. `--no-outside` forgets it.
  - *Proxy* (Nginx Proxy Manager): forward to the machine's home address and port over http,
    "Websockets Support" and "Force SSL" on, "Cache Assets" off, no access list (ntfy asks for
    the sign-in itself, and the app cannot answer a second one), and the text that the script and
    the page show under Advanced. After `--no-outside` delete the proxy host too. Do not forward ntfy's own port in the internet router.
  - *What that text is for.* ntfy counts wrong passwords per address and refuses an address that
    had too many, whatever it sends next. Behind a proxy all callers have the proxy's address, so
    the proxy has to name the real one in a header (`behind-proxy`). ntfy believes that header
    from any caller; `proxy-trusted-hosts` only leaves addresses out of a list of several. So the
    script gives the header a long random name (`proxy-forwarded-header`), and the proxy sets it
    anew on every call. It writes `$realip_remote_addr` into it, the address that really called:
    in Nginx Proxy Manager `$remote_addr` can be one that a caller from a private network or a
    listed CDN names itself. So nobody can count under somebody else's address. Behind a CDN or a
    tunnel in front of the proxy, callers share the address of that one. The address is used for nothing but these limits: who may read and write is
    decided by user and topic alone.
  - *`base-url`* is the outside address when there is one: ntfy's documentation defines it as the
    address seen from outside, and builds links to attachments, in e-mails and for Matrix from
    it. Foundry uses none of them, so nothing changes for the router and the Client.
- **"WebSocket not supported" in the ntfy app** usually means that ntfy refused the sign-in: the
  server's address under "Manage users" is not exactly the one shown (no slash at the end), the
  user or password is wrong, or the app follows another topic of this server, which this user
  may not read.
- **Answer from the phone** (`alerts.ways[].buttons`, since v0.181.413; off at first; ntfy only).
  A message about an open question then has a button for each of its answers.
  - *Which questions.* One to three fixed answers, none of which wants words or work by hand with
    it, and all of it fits in the message: the question, and every answer in full under its number.
    The button has the number and the answer's first words. A picture request, a permission, an approval with evidence,
    an Owner card, a usage stop or anything about money has no button: a tap opens this page.
    Messages that waited through the quiet hours and come as one have none either.
  - *What a press is.* Your answer, without a sign-in, so whoever holds the phone can give it. It
    goes the way the page's own answer goes: a question that changed, was answered or is no longer
    open is refused, and there is never a second answer. The history names "phone button" and the
    place.
  - *What a button holds.* A random code for this one answer to this one question. It opens
    nothing else, works once and ends after `button_hours` (24, at most 72) or with the question's
    own deadline. The router keeps only its hash. Whoever may read the topic can use it, so the
    topic needs its access token (another token or topic ends the buttons already sent), and
    ntfy.sh is not accepted: use your own ntfy.
  - *What it needs.* "This page's address" below: the phone answers there
    (`POST /hooks/alert-answer`). The page says what is missing.
  - *At home only.* The router takes a press from a private address, directly or through a trusted
    proxy, which must say for whom it asks (`X-Forwarded-For`). A VPN counts when it gives the phone a private address. Away from home the message comes,
    the app says that the button failed, and the message stays. Nothing new is reachable from the
    internet.
  - *Answered somewhere else:* the message is taken off the phone (ntfy's `clear`; three tries, then
    it stays, and its buttons answer nothing).
  - *To try it:* "Send a test" brings the button "It reached me". The page then shows the last press,
    and why one was refused.
- **"Send a test"**, then "Did it reach you?": a place counts as connected only after a Yes.
- **When this router is down** it can send nothing. The Foundry Client on a workstation does:
  see [CLIENT_MANAGER.md](CLIENT_MANAGER.md), "When the router is down". Your own ntfy runs on
  the router's machine: when all of that is off, only an e-mail from the Client reaches you.
- **Calls paid per use** (`money`): the first one of a day, and 50, 80 and 100 % of the daily
  and weekly limit; without a daily limit at `money_steps` dollars. A model whose price is not
  known is counted as `claude-opus-5-5` on Anthropic's own API and named on the page.
- **Daily digest** at `digest_hour` (8, router local time; caught up later the same day if
  the router was down): completed sprints, transitions, self-heal actions with reasons,
  parked tasks, decisions by class, stops avoided (automation decisions resolved without
  you), time per state and Foundry-measured tokens per sprint. The **Digest** button here
  shows the last 7 and builds one on demand; a place gets it when
  "the daily digest too" is ticked there. The coordinator forwards the events the digest needs
  (`self_heal`, `operator_notice`, decision outcomes, `prep_*`, and any event whose detail
  has `alert_class` or `digest: true`) as `coord_event` observations.

## Answering and acting

### Operator actions

Each action carries:

- a durable id and an idempotency key
- the authenticated actor and its target project / task / session / request
- the state it expects, and an expiry (default 1 h unclaimed)
- an audit log

The audit summary never contains the answer or instruction text.

| Status | Means |
|---|---|
| accepted | Foundry stored it. Nothing has been sent. Can still be cancelled. |
| claimed | the coordinator took it (the coordinator's own store keys it, so it's never applied twice) |
| queued | waiting for a defined safe point (instructions), or for the engine to record a question Kilo just asked (≤ 2 min) |
| delivered | Kilo accepted the reply or prompt |
| applied | the coordinator recorded the result (task state, approval id, the session that resumed) |
| rejected / failed / expired / cancelled | final; the reason is shown, and the draft is kept |

- **Re-checks**: Foundry checks an action when it accepts it, and the coordinator checks
  again when it applies it (state, session, request id, revision, artifact hashes).
- **One reply per request**: two tabs answering the same request get one reply. The
  second is refused (`duplicate_reply`); a retry with the same key returns the first.
- **Stale requests**: replying to a request that is gone is refused, with a link to the
  current request. Nothing is redirected to a new session.
- **Crashes**: if the coordinator stopped mid-apply, the action is reported as **failed:
  outcome uncertain**. Check the history; it is never repeated automatically.

### Action kinds

- **Answer a question**: per-question choices plus a roomy multi-line Markdown answer.
  Enter adds a line; Ctrl+Enter sends. Drafts are kept on the server, for you only. The
  answer goes through the engine's `answer()` (helper questions through the same Kilo
  reply path) and keeps the question-array structure.
- **Permission**: **Allow once** or **Reject** (with an optional message). A persistent
  "always" rule is never created from here.
- **Visual / human approval**: **Approve**, **Request changes** or **Reject**. It's bound
  to the exact revision and artifact sha256 shown on the card. If either changed, the
  approval is refused, both in Foundry and in the coordinator. Reject and Request changes
  both use the engine's single rejection path (back to repair with your findings).
  Cancel is separate.
- **Instruction** (a written message to the controlled agent, inside its scope):
  - *Queue for the next session prompt* (default): the coordinator stores it and appends
    it to the next prompt it sends for that task (repair, closeout or continue). A busy
    worker is never interrupted, and no second prompt is injected. You can withdraw it
    until then.
  - *Pause and steer now* (explicit, with a confirmation): the engine's own pause aborts
    the current step, including a running tool. Resume then continues **the same
    session** with the instruction.
  - *Only this session*: delivered only by steering to that exact session. If the session
    is gone, it is rejected, never moved.
  - Instructions can't widen scope, change paid routing or waive a gate. The page never
    executes text.
- **Commands**: pause, resume, unblock (optionally reset attempts), and cancel (you must
  type `cancel TASK`). Each shows its effect before you submit. "Inspect status" is
  read-only. All of them are the engine's own transitions.
- **Queue approval for new sprints** is not offered here. It lives on the Automation
  page's Queue tab (board or table), which issues the typed queue actions —
  `queue_approve`, `queue_reorder`, `queue_deps`, `queue_requeue` — applied by the
  coordinator like every other action; the CLI's `queue approve` still works too.
- The bell drawer is the **"Your decisions" inbox** (`GET /control/api/inbox`): every
  open decision across projects with its recommended default and the time until the
  default applies, the one-line reason a Lead escalation reached you ("why you"), and
  how many decisions the Lead resolved itself in the last 7 days.

## Helper capacity

The **Helper capacity & quota** inspector section and ⚙ → **Helper policy & capacity**
cover optional coding helpers: per-account windows with how old each observation is,
admission state, helper units and per-backend ceilings. See docs/HELPER_POLICY.md.


## Proactive lanes (v0.118.0)

The **Proactive lanes** inspector section shows each lane unit. It covers the
assignment, parent, model and backend, the artifact (thumbnail, sha256,
generation and revision), any quota-deferral reason, findings (observed and
hypothesis), the proposed diff, and whether the feedback is waiting,
delivered, integrated, rejected, superseded or expired.

The route graph adds artifact → observer → proposer → primary → recapture
edges. An edge animates only while Foundry holds an in-flight ledger row for
that unit's session.

**Pause proactive lanes** (action kind `lanes`) stops new lane work for the
project. Enabling lanes stays a profile change. See docs/PROACTIVE_LANES.md.


## Route graph, pop-outs and floating cards (v0.121.0)

All of these are presentation only. They change nothing the coordinator does,
and they are saved in your browser's display preferences.

- **Fit that stays readable.** The graph is laid out for the box it is in. A
  wide, short strip gets more, shorter columns: long columns split into
  sub-columns across the width instead of being shrunk. Labels never render
  below about 10.5 px. What doesn't fit scrolls.
  - **−**, **+** and **Fit** zoom the graph; Ctrl/⌘+wheel zooms too.
  - Dragging the background scrolls.
  - The header shows the current scale.
  - The graph re-fits whenever its box changes size.
- **Active only.** This header switch shows only agents working right now
  (busy session, in-flight call, running tool or job, running helper unit) and
  the path they use: coordinator → session → persona → backend → model, tools
  and helpers. Untick it for the history view (the time window selector).
- **Placement per layout preset.** The header's *place* selector puts the graph
  at the **bottom**, at the **side** (a resizable column) or **floating**, and
  saves the choice for the current preset (portrait, landscape and so on). The
  default is side in landscape and bottom elsewhere.
- **Pop-out.** ⧉ opens the graph in its own window, just as ⧉ already does for
  sections and panes.
  - Transcript panes popped out with ⧉ leave the main page too (v0.121.1). The other panels take the space, and the pane returns when its window closes.
  - While a section or the graph is popped out, the main page leaves it out so
    the space can hold other sections. A "Popped out: … ↩" note lets you show
    it here too.
  - When the pop-out window closes, or stops answering for about 7 s, the
    section returns. Pop-out windows announce themselves on a
    BroadcastChannel, so this survives reloading either page.
- **Floating cards.** ⇱ on any Inspector section, or *place → floating* for the
  graph, detaches it into a card inside the page.
  - Drag a card by its title bar and resize it from the corner.
  - Keyboard: focus the title bar, then use the arrow keys to move it
    (Shift = bigger steps) and Alt+arrows to resize it. Home resets it; Escape
    returns focus to the transcript.
  - **Dock** puts the card back.
  - Positions are saved per layout preset and kept inside the window.
  - On narrow screens floating cards are hidden: sections return to the
    Inspector and the graph to its tab.
  - No animations are involved, so reduced-motion settings are respected.

## Settings

Display settings are stored per browser and per layout preset (localStorage
`fr.cc.prefs`, versioned and migrated), with **Reset display defaults**. They cover:

- theme (Dark+, Light, High contrast), font size and spacing, compact density, code
  wrapping, time zone and format
- thinking shown / collapsed / expanded, and whether thinking is included in copy/export
- tool arguments and results, assistant text, approvals, diagnostics, collapsing, and
  event filters
- sidebar section order, visibility and collapse, and disabled MCP servers
- token and timing details, to-do, capabilities and helpers
- follow coordinator, follow-scroll and history page size
- layout presets and panel sizes, graph orientation, route animation and reduced motion
- graph refresh (never below the server floor) and the stale-stream threshold
- notifications and every sound setting

Browser storage holds only preferences and played alert ids. It holds no keys,
transcripts, answers or drafts.

**Capture & retention** is a separate, authenticated section stored in Foundry and shared
by everyone:

- retention in days for observations, and for actions and alerts
- whether reasoning and tool output are stored, and their size caps
- watchdog expiries, action TTL, rate limit, sign-in lifetime and polling floor

Hiding something on screen never deletes it. Turning a capture switch off stops **new**
data of that kind being stored; existing data ages out with retention.

## Security

- **Credentials**: Kilo's password and the coordinator key stay in the workstation
  process. Browsers never receive them.
- **Operator sign-in**: an HttpOnly session made from an `operator`/`admin` key.
  Mutations need the session's CSRF token, a same-origin `Origin`, and
  `Sec-Fetch-Site: same-origin`. There's a per-actor rate limit.
- **Project isolation**: client `projects` lists restrict reads, ingest and actions.
- **No anonymous access**: transcripts are never served without a session, even when
  `protect_admin` is off.
- **Redaction** happens before storage, broadcast, search and the audit log, at both ends:
  - `foundry_training.redact` patterns plus every secret Foundry and the bridge know
  - headers, bearer tokens, API keys and passwords
  - Kilo config is an allowlisted projection (no commands, env, URLs, headers or provider
    options)
- **Size limits**: parts are capped (60k chars text, 20k tool), pages are paginated,
  search is bounded and LIKE-escaped, and batches are limited to 2000 observations.
  Unknown future observation types are counted and dropped.
- **Untrusted content**: model and tool output is escaped before any formatting. Links
  are http(s)/mailto only, and the page sends a strict CSP. Evidence pointers are shown
  as paths; the page never reads workstation files.
- **No SSRF surface**: the bridge talks only to the configured Kilo URL and Foundry.
  Foundry makes no outbound calls for this feature.

## Telemetry contract `foundry.cc.v1`

`POST /v1/foundry/telemetry/batch`:

```json
{"contract": "foundry.cc.v1", "source": {"id": "bridge:HOST", "kind": "bridge"},
 "sent_ts": 0, "observations": []}
```

Each observation has a `type` (types below), a `project_id`, stable ids, source
timestamps (`created_ts` / `time.start` / `time.end` / `observed_ts`) and a `source`
label. Foundry stamps `received_ts` and a feed `seq`.

| type | layer | key fields |
|---|---|---|
| `task`, `transition`, `coord_event` | coordinator facts | state, phase, attempt, session_id, shas, verification, reviews, approval {kinds, stage, revision, artifacts{kind:{path:sha256}}}, limits |
| `session`, `message`, `part`, `todo`, `pending`, `mcp`, `capabilities`, `config` | Kilo facts | parent_id, status {value, source, observed_ts}, tokens {input, output, reasoning, cache_read, cache_write}, part kind/text/tool {name, call_id, status, input, output, mcp_server, child_session} |

Snapshots (`mcp`, `todo`, `capabilities`, `config`) are stored only when their content
changes. Each keeps `source_ts` and `confirmed_ts`, so history is dated.

Other layers of the contract:

- **Foundry facts** are read live from Foundry's own tables (see above).
- **Presentation preferences** live in the browser and carry no authority.
- **Operator actions and alert delivery** go through the `cc_actions` / `cc_action_log`
  / `cc_alerts` / `cc_alert_log` tables, separate from observations.
- **Heartbeat**: `POST /v1/foundry/telemetry/heartbeat`
  `{source:{id, kind: bridge|coordinator|client}, kilo, coordinator_owner, event_stream, capabilities}`.
  A Foundry Client (kind `client`, feature `stack_control`) adds `components`, `overall`,
  `config_problems` and `events`; an operator key may heart-beat as a client only.
- **Control channel** (orchestration scope): `POST /v1/foundry/control/claim`
  `{source_id, projects}` and `POST /v1/foundry/control/actions/{id}/status`
  `{source_id, status, detail, result}`. The Foundry Client claims with
  `{source_id, source_kind: "client"}` (operator or orchestration scope) and gets only the
  `client_restart` / `client_reload_kilo_config` actions, which the coordinator never sees.
- **Browser stream**: `GET /control/api/stream?after=SEQ&sessions=…` (SSE). It replays
  from the cursor, coalesced to the latest state per entity, with a heartbeat every 15 s.
  The browser reconnects with bounded backoff using `Last-Event-ID`. One bridge feeds
  every viewer, so opening more panes adds no Kilo connections and no inference.
- **Clocks**: durations come from each source's own start/end pair. Times are displayed
  in the configured time zone.

## Development and tests

Run the full stack on localhost with no real Kilo, Studio or coordinator:

```powershell
.\.venv\Scripts\python.exe -m foundry_coordinator.devtools.control_fixture --port 18766
```

This starts Foundry, a fake `kilo serve`, the real engine with the control channel, the
real bridge, and a scripted UI-01-like scenario (question → answer → repair session →
permission request). The generated operator test key is written to `<dir>/operator-key.txt`.

Tests:

- `tests/test_control_center.py` (Foundry side)
- `tests/coordinator/test_control_bridge.py` (engine + bridge + channel against the fake
  Kilo)
- `tests/test_control_ui.py` (script parses, the Markdown renderer never emits live HTML,
  browser storage audit)

## Retention

| Data | Kept for (default) |
|---|---|
| Observations, parts, snapshots, feed | `retention_days` = 14 |
| Actions, alerts, transitions | `action_retention_days` = 90 |
| Operator sessions | removed when they expire |
| Drafts | `retention_days` |

The latest snapshot of each kind is always kept. Pruning runs hourly in Foundry's
background loop.

## Deployment steps remaining (not performed)

1. **Foundry**: deploy this version on 192.168.0.112 and restart the service. The new
   tables are created automatically and are additive.
2. **Keys**: make the operator key (and optionally a bridge key) in Access → Clients &
   keys. The coordinator key's allowlist is not changed; the documented mismatch stays.
3. **Bridge**: start it on the workstation (read-only; it doesn't disturb a running
   UI-01 session).
4. **Coordinator**: for operator actions, restart the coordinator loop with `--control`
   at a safe point:
   - pause the task (if needed), stop the loop, run it again with `--control`, then
     resume
   - the restarted process also picks up the engine fix in this version: a question no
     longer logs a spurious engine error
5. **Optional**: add `[telemetry] context_checkpoints` to the AnimalUprising profile. It
   changes the profile hash, which the engine records as an event.
