# Prompt cache and connections

Since v0.181.406. Code: `foundry_router/pool/caching.py` (what is sent), `foundry_router/connections.py` (which connection takes a call), `foundry_router/usage_guard.py` (the watch).

## Always on

A call that goes on with a conversation should pay for its new part only. The router sees to it for every kind of server, on every call. There is no switch: no setting, no option of a persona and no field of a client's request takes it away. What is needed is put on last.

| kind of server | what the router sends | how the cache is kept |
| --- | --- | --- |
| Meridian | `x-session-affinity`; for its `passthrough` adapter `x-litellm-session-id` too | Meridian goes on with the same Claude session |
| Anthropic API | marks in the request; at an address that is not Anthropic's own the conversation's name too | Anthropic keeps what is marked for `cache_ttl` |
| CLIProxyAPI | `prompt_cache_key` and `X-Session-ID` | the conversation stays with one account |
| OpenRouter | `session_id`; for Claude models marks on the instructions and on the newest message | the conversation stays with one provider |
| OpenAI's own address | `prompt_cache_key` | OpenAI keeps prompts by itself |
| another server of the OpenAI kind | nothing: it may refuse a field it does not know | up to that server |
| llama.cpp | `cache_prompt: true` | the slot keeps its last prompt |
| Unsloth, Ollama | nothing | they keep the last prompt by themselves |
| vLLM | nothing | a start option of vLLM (prefix caching) |

A kind of server without a line in that table does not work at all, so none is added without the question being answered.

**The name of a conversation** is the client's own session id when it sends one (Kilo, OpenCode, Claude Code), with a mark of how the conversation begins, because one id can stand for several: a sub-agent, the call that finds a title. Otherwise the router makes one: it keeps fingerprints (hashes, no text) of the last calls, and a call that carries on a known conversation gets that one's name. Two conversations that begin with the same words get two names, and so do two branches of one. In doubt a call gets a new name: that costs one reading of its history. So does the first call after a restart of the router, for clients without an id. To CLIProxyAPI, OpenRouter and OpenAI only a hash goes out, never an id of the client.

`meridian_session_affinity` of a backend and `usage_guard.cache_alarm` are gone. A configuration that still holds them is read as always; they mean nothing and leave the file at the next save.

**`semantic_cache` is something else** (it answers a similar question with an old answer) and stays off until you switch it on.

## Learned rules and past work

Both stand at the beginning of the prompt, behind the persona's own instructions, so the whole conversation comes after them. Since v0.181.420 the choice is made once for a conversation and stays: the same words in the same place on every call, also after a restart of the router and after the index was built again (`foundry_router/precedent.py`, `prompt_kept.py`).

- **What is searched for** is the question that a person or a brief wrote. Turns that a program adds under the user's name are none: the header of a picture that a tool opened, a reminder, "continue" after a compaction, the summary a compaction leaves, the request for a title, the router's own list of trimmed tool calls. Lines about attachments are no part of a question either.
- **Past work is chosen before the first answer.** It never goes in front of a conversation that is under way, because the server would read all of it again. So *past work* that you turn on, or a search that failed, counts from the next conversation.
- **A program that brings its own tools** (Kilo, OpenCode, Cline) works on one task: its first question counts, and later ones are not searched for.
- **In a chat** a later question is searched for too. What is found and not yet there goes in front of that question, inside its own turn, for the model only, at most three times in a conversation. What is stored, exported, indexed or compared is the turn as the person wrote it.
- **Checked on every call:** what was deleted, rated down, or is not for this caller is left out at once, and so is everything when the switch is turned off, for the router or for the persona. When the check cannot be made, the block stays out and the request goes on. Work that was checked when it was chosen and is not any more says so; work that is checked later keeps its words until the next conversation.
- **A new rule** begins with the next conversation; a withdrawn one goes at once.
- **After a compaction** the choice goes on when the client names its conversation (a session header, or `prompt_cache_key` or Claude Code's `metadata.user_id` in the body). Without a name a compacted conversation is a new one, and it goes on without past work.
- **What is kept** (table `prompt_kept`): the names of the rules and of the pieces of past work, their similarity and grade, and hashes of the conversation and the question. No text. A row goes 14 days after its last use, and there are at most 5,000. Nothing is kept for a key that cannot be read, or for the calls of the player walk.

How similar a match is stands in the note of the request (Requests, the opened request), not in the prompt. The note names only what is in the prompt.

## One-time calls

A review, a judged picture and every other single question of the coordinator is asked once. Nobody goes on with it, so its prompt is kept for five minutes (for a repeat) and not for an hour, which costs more to write: `x-meridian-cache-ttl: 5m` to Meridian, the `ttl` of the mark to Anthropic. The coordinator says so with the header `x-foundry-one-time: 1`. A session that goes on never sends it.

## How big a conversation is

A server can make several calls inside one and answer with their sum. That sum is what was used, and stays the figure for usage and cost. As the size of the conversation it is wrong, so the router keeps a second figure:

- the last inner call, when the server lists them (`usage.iterations`);
- otherwise, when the conversation cannot have grown to the figure (the turn before, its answer and a whole token for every character that came since, times 1.6), the turn before and what came since. Real growth is never hidden by this. It applies to Meridian, CLIProxyAPI and Anthropic's kind only; the others make no calls inside one.

The client gets the size in its usage, so its own overflow count is right. With each call the router stores `context_tokens` (empty when it is the same as `prompt_tokens`) and `streamed`.

The coordinator does not stop a session for one reading that is more than 1.5 times the turn before it: the next turn decides. The hard stop, the router's context guard and a model that refuses a prompt as too long work as before.

**Review packets** are counted in the reviewer's own tokens: characters sent per token reported, the low end of its last 8 reviews. Without one: Claude 2.0, GPT 3.0, others 2.5. The packet names the figure. What does not fit is named under Coverage; code is never cut.

## Seeing it

- **Backends, Add or edit:** the share of the tokens of follow-up calls that came from the cache in the last 24 hours, green from 50% on, red below. *Not told* means that it names no cached tokens.
- **A subscription** whose conversations are read again is stopped (USAGE_GUARD.md). This check goes by the client's own session id, or by how the conversation begins, and not by the name that is sent: so it also sees a prompt whose start or history changes on every call. When a client sends no id and even the beginning changes every time, the router knows the conversation again by its own longer answers in the history (fingerprints, no text). Answers under 120 characters are not used: many conversations hold a "Done."
- **A local model** is never stopped. A warning comes from `local_fresh_tokens` (300,000) read again on, with the same window and share.
- **Once a day and connection** a warning, when less than half of the last day's follow-up tokens came from the cache.

## Paid connections stay out

A connection paid by the token does not serve a model that a subscription serves too: not when the subscription is full, stopped, down or switched off. The call fails with a message that says so. It is the model's name that counts, without the date at its end.

**A Claude model is known by what it is, not by its spelling.** While you have a Claude subscription, no connection paid by the token serves a Claude model, under any name and also when the subscription is well: `anthropic/claude-opus-5.6` at OpenRouter with all its variants (`:beta`, `~anthropic/claude-opus-latest`), an older Claude at Anthropic's own API, `us.anthropic.claude-...` at a gateway. It stays out where a persona lists it, too: the persona goes on with the next model of its own list, or stops with a message that says why. The same holds for helpers, judges, reviews, benchmarks and the router's own model.

- At OpenRouter the maker in the name decides (`anthropic/`). Its own routers (`openrouter/auto`, `auto-code`, `fusion`, `pareto-code`, `bodybuilder` and presets) stay out as well, because they can pick a Claude model. Every other model there works as always, `openrouter/free` too.
- Everything at `anthropic.com`, `openrouter.ai` and the other known services that are paid by the token (Amazon Bedrock, Google Vertex, Azure, Vercel's gateway, GitHub Models, OpenAI) counts as that, whatever kind the connection was saved as. A server of your own with *no subscription behind it* ticked counts as paid for Claude's real models.
- A local model that is only named after Claude (`Qwen3-14B-Claude-Distill`) is none.
- A subscription counts as one for Claude once it has listed a Claude model, also after its sign-in ran out, and while it has not yet listed anything. A plan of another maker does not.
- What the router cannot see: a proxy such as CLIProxyAPI that has a paid Claude key beside or instead of its sign-in. It counts as the subscription, so keep such a key out of it.
- LiteLLM as the pool instead of the router's own counts as paid: Claude is blocked there once you had a subscription. If your subscription is behind it, switch on the setting below.
- The page says **blocked**, with the reason: in the list of connections, on OpenRouter, in the registry and where a persona's models are picked.

**It stays so when the subscription goes.** The router remembers that there was a Claude subscription, also over a restart, an update and a restore of an older backup. If you remove it from the list, switch it off, rename it or save it as another kind, Claude stays blocked at the paid connections, and the message and the Backends page say what to do: if you pay for Claude by use now, switch on the setting below. If it was never one, tick *no subscription behind it* on that connection before you remove it. A router that never had a Claude subscription is not held back by any of this, and the example servers of a new router do not count.

Any other model that only a paid connection has works as always.

*Paid connections may take over* (Backends, Add or edit; `backend_pool.paid_may_take_over`) allows both. It is off, and only the owner can switch it on, by the same proof as for a stop of the usage safeguards.

Saving the list says when a paid connection would come before a subscription, and when an address is in the list twice.

**Every added, changed or removed connection is an alert**, whoever did it and also when the file itself was edited: who, and which settings by name. Never a key.
