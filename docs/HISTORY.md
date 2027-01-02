# The history file (Logs → Data)

Since v0.181.428. The router's own database forgets: single calls after two weeks, the ledger after three months. The history file keeps the facts for good, so that a later question about last month still has an answer. It is `history.sqlite` in the router's data folder. Every backup of the router holds it, like the other databases there.

## What is in it

| Table | One row for | Holds |
|---|---|---|
| `calls` | each model call, also one that failed or was refused | when it began and ended, connection, model, persona, program, project, sprint, run, role, tokens (read, from the cache, new in the cache, written, thinking), waiting time and duration, how it ended, whether it was paid for |
| `usage` | each reading of a subscription | its share of the week and of the five hours, and when each starts again |
| `marks` | each thing that may explain a change | a new version, a changed setting (which part, not its value), a usage stop and its end, a sprint's new state |
| `days` | each day and group | the sums of `calls`; they stay when single calls are deleted |

**Never in it:** a prompt, an answer, the arguments of a tool, an error text, a key, an e-mail address, a network address, a user's name. A person is a number there, also in the names that Foundry makes for a user's own keys and machines. Only the router's own database knows whose it is, and forgets it when you delete the user. Other names that you gave yourself are kept as they are: of connections, personas, projects, and the ids of your programs' keys.

Only an admin can see the page, and there is no way to the file for anybody else.

## Asking it: Monitor → History

Since v0.181.432. Five ready questions, each for a period (the last days, or from one day to another) and per connection, model, persona, program, project, sprint or role:

| Question | Shows |
|---|---|
| Does the cache work? | the part of the tokens read that came from the cache, per day; days more than 20 points under a group's middle day are listed |
| What used up the week? | new tokens (read and not from the cache, and written), and beside them the week's percent of each subscription |
| What did a sprint cost? | sessions, calls, tokens, model hours, and what the tokens would cost at list prices |
| Is a model getting slower? | the wait for the first token and the writing speed: the middle value and the slowest tenth |
| What fails? | failed and refused calls |

**Before and after:** put a second period beside any of them, or click "7 days before and after" at a change in the list. The dashed lines in the charts are these changes. A click on a name shows only that one. A day you type counts when you press Enter or leave the field. The page's address holds the question, so it can be a bookmark. Two downloads: the table, and its lines for each single day.

**What is not known is never a 0.** It is a gap in a chart, "not known" in the table, an empty field in the download, and a line under "What to know about these figures":

- the time before the first day of the history, and days without any call (the router, or the history, may have been off);
- calls without token figures: they count as calls, and their tokens are missing in the sums;
- a connection that never reported a token from a cache: it has none, or does not say so. From the first day on that it reports one, a 0 is a 0;
- single calls that were deleted ("Keep single calls"): their sums stay, middle values do not. How many sessions a sprint had is not known when its first calls are among them, and of its first call only the day;
- prices are an estimate from today's price list (Monitor → Cost), and wherever a price stands it says for what part of the tokens there is one. When that part differs by more than 5 points between two periods, the change column says "other tokens priced".

These lines are about both periods when two stand side by side. A group that made no call in a period that is known has a 0 there for calls, tokens and failures. Of a sprint that made calls before the period too, the page says that only a part is counted.

The sums are always of all calls. Middle values come from the single calls; above 80,000 calls in a period a sample of them is read, and the page says so. A group with fewer than 30 calls in the sample is marked "few calls".

Days are whole days on the router's clock. A question may take 15 seconds and reads on a connection that cannot write, one question at a time, so requests do not wait for it. With three million calls each question took under three seconds on a desktop PC once the file was in memory; the first one after a start can take longer. After three seconds the page says that it is still working. Another question, or leaving the page, ends the one that runs, on the router too. When the 15 seconds are over, the page says so and offers shorter periods.

**On the dashboard** the panel *Cached share, 30 days* shows the first question (docs/DASHBOARD.md). You add it under Customize.

**In the admin chat** the tool `history` answers the same questions, shortened to the first lines; it says how many lines and changes were left out. It answers an admin's sign-in only. An operator's chat, a user who is no admin, a sign-in or key limited to projects, a coordinator's key and the Owner agent get nothing.

For programs: `GET /admin/api/history/ask?q=cache|tokens|sprint|speed|errors&days=30` (or `from=`, `to=`), `by=`, `compare=before` (or `before_from=`, `before_to=`), `bench=1`, and one name per filter (`conn`, `model`, `persona`, `client`, `project`, `sprint`, `role`). `GET /admin/api/history/ask.csv` with `what=table` or `what=days` is the download.

## How it is filled

- Every four minutes, in small steps beside the router's work. A finished call is there within five minutes.
- At the first start it takes over all that is still in the database. Where the request records go back further than the calls, they are used for the time before. Those rows know the model and the tokens, but no times.
- Each call is taken once, also after a break in the middle, a restart, or the way back after an update.
- **Nothing is deleted before it is copied.** This holds for the hourly clean-up, for *Delete* on this page, for clearing the speed figures, and for deleting a benchmark. By hand, the copy is made first; what could not be copied stays, and the page says so.

When nothing was copied for an hour, you get an alert (group "Disks"), and the calls and the ledger in the database grow until it works again: only what was copied before is still deleted. When the router's disk is under its limit, copying goes on. Under 2 GB free it stops.

## Settings

| Setting | Meaning | As delivered |
|---|---|---|
| `history.enabled` | keep a history | on |
| `history.keep_days` | delete single calls older than this; 0 keeps all, otherwise at least 30. The sums per day stay | 0 |

The card shows the size of the file, the first and the last day, and when it was last filled. Switched off, the file stays as it is, and old calls are deleted without a copy.

**Restoring a backup** puts all of the router's files back to that day, this one too. What was written since is then in `restore/previous` in the data folder, until the next restore. A backup from before v0.181.428 holds no history file: it begins again with what the restored database has.

**When the file is damaged** the card and the alert say that it cannot be read. Stop the router, move `history.sqlite` and, where they are there, `history.sqlite-wal` and `history.sqlite-shm` to another folder, and start it again. A new file begins with what the database still has. Or take the file out of a backup.

**Going back to an older version:** it does not know the file and leaves it alone. After the next update the history goes on; what the older version deleted in between is missing.
