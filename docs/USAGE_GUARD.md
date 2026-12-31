# Usage safeguards

Two watches over the subscriptions (Claude and ChatGPT), and a stop for each of the two that only the owner ends. Code: `foundry_router/usage_guard.py` (measures), `foundry_router/usage_stop.py` (stops), `foundry_router/usage_next.py` (who goes on), `foundry_coordinator/usage_hold.py` (the sprints' side). Settings: Admin → **Alerts & digest** → Usage safeguards (`usage_guard` in config.yaml). Since v0.181.403.

In short: when the usage of Claude or ChatGPT goes wrong, everything that runs by itself gets no more of it, at once, and goes on with the next model on its persona's list. It stays that way until the owner has written down the cause, a short check has passed, and the owner lets it go on. There is one stop per provider: a Claude stop leaves ChatGPT open, and the other way round.

## History read again

A conversation's next call should take what the call before it sent from the prompt cache. When it does not, the whole history is paid for again on every call, and a week's allowance can go in hours without a single error.

The router looks at the finished calls of the last 30 minutes, once a minute, for every backend whose tokens cost something (for a local model there is a warning only, see PROMPT_CACHE.md). A call counts as a **follow-up** when

- the same conversation asked the same model on the same backend before,
- that call was over, not longer ago than the cache keeps (the backend's 5 minutes or 1 hour for the kind Anthropic API, 5 minutes for all others),
- the earlier prompt had at least 8,000 tokens, and the prompt did not shrink.

So a first call, a compaction, a change of model, a long pause and calls side by side are never held against a backend. A follow-up call **read its history again** when less than half of the earlier prompt came from the cache.

| setting | default | meaning |
| --- | --- | --- |
| `enabled` | on | both watches. The one over the cache has no switch of its own |
| `cache_window_minutes` | 30 | how far back it looks |
| `cache_min_calls` | 6 | from this many follow-up calls on |
| `cache_share_pct` | 50 | more than this share of them read their history again |
| `cache_fresh_tokens` | 500000 | and that was at least this many tokens |
| `local_fresh_tokens` | 300000 | the same on a local model: a warning, never a stop |

The alarm names the backend, the share, the tokens and the likely reason. It is over when the newest follow-up calls come from the cache again, or when the backend's settings change: calls from then on are judged anew. The **stop** it set stays all the same.

A backend that serves both Claude and ChatGPT is judged for each of them. A backend of the OpenAI kind is judged, per model, only once its answers have named cached tokens; that is remembered.

Not seen: a program that sends no session id and whose system prompt or first message changes on every call. Each of its calls looks like a new conversation.

What is stored for it with each call: `cache_write_tokens` (tokens written to the cache; they are part of the prompt and not of `cached_tokens`) and `conversation`, a hash of the client's session id or of how the conversation starts. No text. This is not the name that goes to the server (PROMPT_CACHE.md): that one is new when the start of a prompt changed, and the watch has to see just those calls. A one-time call goes by its question, so several questions under one id are no conversation, and only for the five minutes its prompt is kept.

## The week used up too fast

Whatever the reason. The weekly window of every subscription is read every 10 minutes (every 2 in the first hour after a passed check, every minute while one cannot be read) and kept for 8 days (a reading that came late counts only for the part within the 24 hours). An alert is raised when

- more than `daily_share_pct` (20) of the week is used within 24 hours, or
- the pace of the last 24 hours uses the week up at least 6 hours before it starts over; from `runout_from_pct` (30) used on, and with readings over at least 12 hours, and counted over the whole 24 hours, so the first reading after an update raises none of this second kind. The first one does count for the daily share when the week began less than a day ago. A single odd low figure between two others is ignored. `pace_alarm` switches this watch.

**ChatGPT can have limits of its own** (since v0.181.412): `gpt_daily_share_pct` in place of `daily_share_pct`, `gpt_runout_from_pct` in place of `runout_from_pct`. Not set (an empty field on the page), each is the same as Claude's, also when Claude's changes. For more ChatGPT in one day set both: with only the day's limit at 50, a fast day still raises the second alarm from 30% used on. With 50 and 80, ChatGPT is stopped above 50% of the week within a day, or from 80% used on at a pace that does not reach the end of the week. Every ChatGPT account is judged by them. The limits after you let it go on (below) are the same for both.

An alarm is over when the day's use falls to 80% of the limit. When you raise the limit and the day's use is within the new one, it is over at the next look, within a minute. The stop stays until you end it.

A week that started over begins at nothing: the alarm is then over, a stop is not.

An account is known by a hash of its name. Two backends for one Meridian address are one subscription.

The alert also says what went through Foundry on that subscription in the last 24 hours: calls, new and cached tokens, and the sprints or personas that used the most. The weekly window counts everything, also what is used without Foundry, for example a chat in Claude Code.

When one check of the guard itself fails three times in a row, the others go on and an alert says which one does not work.

## The stop

An alarm about Claude stops Claude, an alarm about ChatGPT stops ChatGPT. An alarm about anything else only tells you. Several ChatGPT accounts count as one provider: one account over the limit stops ChatGPT as a whole.

**What is stopped:** every call to a model of that provider, on every backend (the ones paid by the token too), that runs by itself: a session bound to a project's work (also a sub-agent of one), every call with the coordinator's key, evaluation runs, and the router's own timed work. The router answers `Claude is stopped: <reason>` or `ChatGPT is stopped: <reason>` (HTTP 429, code `usage_hold`) before anything is sent.

- It is no fault of the backend. The work goes on with the next model of the persona's own list, see below.
- No attempt of a sprint is used, and no minute.
- **Your own chats go on**, so that you can look into it. They are named in the alert when they are among the largest users. A question to the launch assistant is yours too. A program that uses a person's key without being bound to a project (a Kilo or OpenCode you started yourself) counts as yours.

The stop is a row in the router's database. No better numbers, no new week and no restart end it, and a restored backup does not either. An update of the router does not, nor going back from one: the stops and the stricter of the limits before and after are kept (ROUTER_UPDATE.md). A version before v0.181.412 knows one pace limit for both: going back to one with the copy the update made, it gets the stricter of the two, and after the next update ChatGPT's own limits may have to be set again.

### Several Claude accounts

Two or more Claude subscriptions, each with its own connection, are guarded each by itself. **An account is a connection's address and its *profile (Claude account)***; two connections with both the same are one account.

- **Its own figures.** Each account's week, cutoff, stop and the time its week starts over stand side by side on Alerts & digest and on Backends. With several accounts the usage is read for the profile the connection names (`GET /v1/usage/quota?profile=...` of Meridian). The field *usage read for profile* on the connection reads it under another name, through the auth companion. The router-wide usage profile counts for the one account there is, or for the connection that names the same profile.
- **No account ever shows another one's figures.** Where connections name a profile, the router also asks Meridian's usage address for a profile that cannot exist. When that brings figures too, this Meridian does not look at the name: the connections count as *unguarded*, the page says so, and nothing that runs by itself uses them. It is asked again when Meridian's version or the profiles change. No model is called for it.
- **Its own stop.** An alarm stops the account it is about, the box at the top has one entry for each, and each is let go on by itself, with its own amount up to its own cutoff. An alarm that belongs to no account stops all of Claude.
- **The next account comes before the next model.** Your order is the connections' *priority*, and the page says it in words. When one account is stopped, or at its cutoff for the week or for its 5-hour window (until that starts over), a call goes to the next one that serves the same model, and only when none is left to the next model of the persona's list. A session stays with the account it is on, because the prompt cache is per account; a new session starts with the first. The number of sprints that run side by side follows the account that takes the next one.
- **A persona that is fixed to one connection stays there.** The page names each such persona, and one press by the owner lets it use every Claude account. Its models stay as they are.
- **Name the profile on every connection.** One without a profile uses the account Meridian has active, which can change under it. There is a warning, and a stop of any account at that address holds it too.

**Limits of one connection** (Backends, "Subscription and plan limits"). Empty = as for every other one.

- **stop at this share of the week in a day**, and **a pace that is too fast counts from**: this account's own values. The same work is a larger share of a smaller plan. Raising one needs the owner, like the values for all of Claude.
- **longest prompt**: a longer conversation goes to another connection that takes it, or to the next model. A session never moves to an account that cannot hold it, and nothing is cut.
- **models it must not get**: names, or patterns such as `claude-fable*`, for models that its server lists and its plan does not have. It holds everywhere, also for a persona that is fixed to this connection.

**A model the plan does not have.** When Claude answers that a model needs usage credits, that model is out on this connection for an hour. The call goes to the next account or model, the connection's other models go on, and the page shows it beside the connection. When it refuses only the length of a prompt, just that call goes on elsewhere.

**A signed-out account** takes no work until it is signed in again (MERIDIAN_AUTH.md, "Claude sign-in, per account").

**When in doubt, more is stopped, never less.** An account that is new, renamed, or has another profile is held by every stop that is on until a reading shows that it is another subscription. Two whose weekly figures (within 3 points) and reset time (within 10 minutes) are the same are counted as one, with one stop. They become two again only when both were read in the same round and their reset times differ, or their figures differ twice in a row; a stop that was on then stays on for both. A reading that failed, is old or names no reset time changes nothing. A connection that is taken out and made again finds its stop and its own limits, under any name. A Claude account behind CLIProxyAPI is never compared, so a stop of any other account holds it too; the page says so when you let one go on.

A stop from before v0.181.425 holds every Claude account that exists at the update. A router that goes back to an older version sees all of Claude stopped while any account is.

ChatGPT keeps one stop for all of it.

### Who goes on

You set an order of models for each persona. While a provider is stopped its models are passed over, and the call goes to the **next model of that list, in your order**: Claude stopped, then ChatGPT; both stopped, then the local model. It never goes to a model that is not on the list. This holds for sprints, reviews, close-outs, helpers, the Lead and the router's own work, and also when a provider gets nothing because its usage cannot be read.

- **A session moves once and stays.** Its next call goes to the new model, and so does every later one to its end, also after a restart and when Claude is let go on meanwhile: changing back would send its whole history again. When its new model is stopped, down or too small for the conversation by now, the list decides anew, and the provider it came from is asked last. A new session starts at the top of the list again.
- **It waits only when nobody is left:** every model of the list is stopped or at its cutoff, or the list has only that one provider. A persona without a list of its own waits too.
- **Nothing is cut.** A conversation goes on only with a model that can hold it: that model's own window (page Models) less the answer the persona may write (*max output tokens*, at most a quarter of the window). With 32,768 for the answer, a window of 272,000 takes conversations up to 239,232 tokens and one of 262,144 up to 229,376. A model that is too small, or that cannot see the pictures in it, is passed over like a stopped one. This is looked at before every call, so also when a session that moved grows. When none can take it, it waits, and the reason names the model, its room and the size of the conversation. The alert of the stop counts such sessions. A coordinator is told so for that session, and sends it on again only when the list, a window or a stop changed, or its conversation became shorter.
- **A session is asked to finish in time.** A strict persona reports the smallest window of its whole list, and a coordinator goes by that from the start of a session. For any other persona the coordinator goes by the new model's room once a session has moved.
- **A failure moves nobody.** Only a stop of the model a session works with does. When that model gives an error, the next one on the list answers this one call, and the session's next call goes to its own model again. Such a call takes no place in the line for the local model; it waits for a free stream there, as after any error. A helper's or a judge's call moves no session either.
- **The local model has a line.** It takes as many sprints as it serves at once (its *helpers allowed* plus one). The others wait, with their work kept and no attempt used, and each gets its turn. A sprint, its reviews and its sub-agents share one place. The place is free again some minutes after its last call, and the sprint that had it goes on all the same.
- **A route that was fixed** when a helper was admitted stays fixed. A new helper is admitted on a later route when the first is stopped.
- **A paid connection** (by the token) takes nothing over unless you allowed that, as always.

The alert of the stop says which model takes over for which persona and whose work waits. The event log has one line for each session that moved, and the box at the top counts them. A sprint's own record says which model went on with it. A review by the model that wrote the code is allowed when your list says so, and its record says so.

**When a subscription is stopped** (`when_stopped`, on the page): *goes on with the next model on the persona's list* (as delivered) or *waits until you let it go on*. Only the owner can change *waits* back.

### On trial

A backend with Claude or ChatGPT models that is new, or whose address, kind or settings change, and one that a persona's changed route leads to, is on trial. It is judged before each call: from `trial_calls` (4) follow-up calls on, more than `cache_share_pct` percent of them reading their history again stop Claude, without the 500,000 tokens. ChatGPT's cache may miss now and then, so its trial takes twice as many calls. After an update of the router every such backend is on trial again, once. A trial is over after twice as many calls as it takes to judge, with at most half of that share bad.

### In one step, for 5, 10, 20 or 30 percent more

While Claude or ChatGPT is stopped, the router's page shows a box at the top, on every tab: how much of the week is used, why it was stopped and since when, how many sprints wait and when the week starts over. **Type your password and press *Go on for 5% more*, *10%*, *20%* or *30%*.** That is all. The box then says at how much of the week it stops again.

- **The password every time,** also when you are signed in: with users on, the password of the admin who is signed in; with users off on a protected page, the admin key. It goes with that one request and is kept nowhere. A wrong one counts as a wrong try to sign in. A page that is open to everyone has no buttons: protect it first.
- **Only a stop because of speed:** the week used up too fast, at a pace that will not last, or stopped again at a further share. The long way is needed when the prompt cache had anything to do with it: the stop itself, an alarm about the cache beside it or since, a day on which a backend of this provider hardly used its cache, or a cache stop before it that was let go on without a check. It is needed too when there are no weekly figures. The box then says why and leads there.
- **The amount holds for this one time.** When it is used, the provider stops again. When it is not used after a day and no alarm is on any more, the normal limits hold again. With a new week the count starts anew. The setting `again_after_pct` stays as it is. A new alarm about the cache stops it at once. Until then the week is read every two minutes, so it can go a little over.
- **Your cutoff always holds.** The first amount that goes past it becomes one button, *Go on up to your cutoff*, which says how much is left; larger ones are not shown. At the cutoff there is no button.
- **Pressed twice, or on two screens, it is one step,** not two. When the stop ended or another one began meanwhile, nothing is changed and the box says so.
- It is written down under *Stops that are over* and *What was stopped, checked and let go on*: who, when, how much, without a check.

The router decides all of this, not the page. A session, a chat, a coordinator, the Owner and a button on a phone cannot do it. An alert about a stop has a link to the page when *this page's address* is set, and never a button.

### Letting it go on

The box is the short way for a stop because of speed. The long way is there for every stop, on the page Alerts & digest, by the owner. What counts as the owner:

| the router | proof |
| --- | --- |
| users are on | an admin who signed in on the page with name and password |
| users are off, the page is protected | the admin key, typed again for each step. The page asks for it and keeps it nowhere. A key that a program only sends along does not count |
| users are off, the page is open to everyone | none. The stop works all the same, and the page says *protect the page first*: make a key with the admin scope and tick *protect the web UI* (Access → Clients & Keys), or switch on users |

A coordinator's own key is none, also when it has the admin scope, and a coordinator, a session or a chat can make no key or account that is one. When the router's only admin key is a coordinator's, the same command with `--new-key` lets the page make another one for ten minutes. A session, a chat (Full admin too, also behind a card you confirmed) and the control center cannot do any of it. With users off, whoever knows the admin key counts as the owner.

**When the sign-in is lost**, a command on the router's own machine does it. It needs a terminal, asks for the cause and the sentence, and is written down like every other step:

```
docker compose exec foundry-router python -m foundry_router.usage_go_on
```

The steps on the page:

1. **Look at what the router found** by itself: the backend and its kind, the cached share, the tokens read again, who used the most in the last 24 hours, the settings changed in the 48 hours before, and for a Meridian the reasons in its own log.
2. **Write down the cause.** For the week used up too fast, also what you changed: fewer agents, a fix, a new limit.
3. **Run the check:** four short calls to that provider on that backend (or on another one that serves it, when that one is gone), with a tool's result in the history, about 45,000 tokens. Each of the last three must read at least 70% of the call before it from the cache; ChatGPT may miss once. A backend whose answers never name cached tokens cannot pass. It fits the settings it was made with, and counts for a day.
4. **Let it go on.** For `watch_minutes` (60) the limits are tighter: a further `watch_pct` (2) percent of the week, or `watch_tokens` (100,000) read again by more than half of `cache_share_pct` of the follow-up calls, stop it again.

**Without a check** it goes on when you type the sentence the page shows. That is written down too, and it stops again when a further `again_after_pct` (5) percent of the week is used (without weekly figures, or on a backend that has no plan: when another `cache_fresh_tokens` were read again).

**Stops that are over** stay readable below, with what the router found, the cause, the check and who let it go on (the newest 10; 50 are kept).

After a normal resume a pace that is still too high does not stop it again at once, but at a further `again_after_pct` percent too.

### Who may change the limits

A looser setting of the guard (for ChatGPT's own limits: by what holds for it, so a higher limit of Claude counts for ChatGPT too while its field is empty), a higher or removed cutoff of a subscription, another kind for a subscription's backend that takes it out of the guard, a later start of Meridian's saving steps and purchased credits need the same proof, on every way a configuration can be saved, also when only the value of a provider key that it names is changed. A backend that is taken out and added again has the cutoff it had. A stricter one does not. When a project's saving mode ends, the cutoff goes back to what you had set last, whoever ends it, and not above. Starting an update of the router from its page, letting it install releases by itself, switching users off, another pool mode and, on a protected page or a router with subscriptions, restoring a backup need the owner too. While something is stopped, so do adding, changing and deleting an admin's account; an alert says when the page was protected during a stop. At other times an alert says when a key made or changed an admin's account.

## The cutoff for every Claude backend

A backend in front of a Claude plan has the plan's reading and the Claude cutoff, whatever its kind says: *Meridian*, *Anthropic API* at an address that is not Anthropic's own, and an OpenAI-style subscription backend that serves Claude models.

A backend with ChatGPT accounts (CLIProxyAPI) has the ChatGPT cutoff and needs its management key, or its usage cannot be read. CLIProxyAPI tells the figures of the last answer it got, so they are as old as that answer, and a new sign-in has none: its first 10 calls go through to bring them. A ChatGPT subscription behind another kind of server tells no usage at all: a call budget on that backend is its guard. A provider that CLIProxyAPI calls with an API key has no plan and is paid by the token.

A server of no known kind that serves Claude's or ChatGPT's own models (set up as a local one, or as "any other server") counts as one whose usage cannot be read, and a stop holds for it too. Set the kind that fits, or, for a local model with such a name or an API paid by the token, tick **no subscription behind it** in the backend's settings; that is the owner's to say. Anthropic's, OpenAI's, OpenRouter's, Azure's, Amazon's and Google's own addresses need no tick.

One whose weekly usage cannot be read is **unguarded**. The last figure counts for `reading_gap_minutes` (60); after that there is an alert, the pages say so, and what runs by itself gets nothing from that plan there. This one ends by itself when the usage can be read again, for nothing was used too fast.

## What a sprint does

| what | does |
| --- | --- |
| a sprint, review, close-out, helper or Lead session that would start | starts on the next model of its list. When none can take it, it waits: the queue shows why, and a review and a close-out show as paused |
| a sprint's session that runs | finishes its call and goes on with the next model, in the same session. When none can take it, the next call is refused, and the sprint is paused with its session, its context and its files |
| a helper or Lead session that runs | finishes its call and stays as it is; its program asks again every two minutes |
| a single check (pictures, an asset, advice for a retry) | is asked again later |

**A stopped sprint keeps its checkout**, with the files it was writing, and its place in the line. Sprints that need the same checkout wait behind it, also those of another model; tracks with a checkout of their own go on. It gives back everything else (Blender, the local model, its writer slot) and takes it again before it goes on; when something is in use, it waits for it and still goes on in the same session. A Lead session keeps the checkout it repairs in the same way.

The time spent waiting does not count: not in a sprint's minutes, not in a helper's or Lead session's limit, not in a Lead case's deadline, and a waiting Lead case is not taken for a stuck one. When a sprint has a subagent that is stopped, its session is stopped with it, also when the sprint's own model is of the other provider, and the subagent's part may be done again.

Everything goes on by itself, within a minute or two, once a model of its list can take it or you let the stopped one go on.

**Seats.** A sprint that the local model took over holds a seat of the local model, and one that ChatGPT took over none of Claude's. **The Lead** goes to the local model only with `[lead_manager] allow_local_route`; without it, it waits before it starts. The watch over served models (`served_model_alert`) writes a line in the log for such a session instead of an alert.

The coordinator asks the router (`GET /v1/foundry/usage-hold?persona=`, answers kept for 30 seconds). `hold` is false when a later model of the list can take the work, and `next` names it. When the router does not answer, its last yes stands for a day. A persona whose first model is another one, and which came to Claude because that one was busy, is asked again after five minutes. An older router stops nothing; it is asked again after an hour.

**A coordinator from v0.181.403 on** goes on with the next model without an update. Before v0.181.419 it knows nothing of the seats above: a sprint that ChatGPT took over still counts as one of Claude's, its Lead does not wait when only the local model is left (its work is then thrown away afterwards when `allow_local_route` is off), and each session gives one alert about a lower model.

**A coordinator older than v0.181.403** is stopped too, because the router refuses the calls. It takes the answer for a limit: the sprint is paused, no attempt is used, the session is kept, and it is prompted again every half hour. If something else has taken the sprint's checkout by then, it starts in a fresh session. Update the coordinator together with the router.

## A session id for every address that is not Anthropic's own

A backend of the kind **Anthropic API** can point at a proxy. Every call to an address that is not Anthropic's own now names its conversation in the header `x-session-affinity`: the client's own session id, or else one derived from how the conversation starts. A proxy that keeps sessions then goes on with the same one. Calls to Anthropic's own address are as they were.

When **Meridian** answers at such an address, the kind that fits is *Meridian (Claude subscription)*: then its usage windows are read, and its calls are not counted as paid per token. Save and Test on the Backends page say so, and so do the findings of the Performance advisor (also on Overview) for a backend that is already saved. Nothing is refused or changed by itself.
