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

Only an admin can see the page, and there is no way to the file for anybody else. Reading it on a page of its own comes with a later release.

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
