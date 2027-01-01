# What each user may use

While users are on (Access → Users), a user who is not an admin reaches only the connections and models an
admin gave them. With users off, nothing on this page acts.

## Who a call counts as

| The call | It reaches |
|---|---|
| with a key of a user who is not an admin | what that user was given |
| of a session of a project that belongs to such a user, whatever key it has (a coordinator's too) | what that user was given |
| of the watching Owner, when it looks by itself at a project of such a user | what that user was given |
| without a key | local models only, and only for the personas named under "Without a key" (Access → Clients & Keys). None of a group made by hand under Agent assignments |
| anything else, the router's own work included | everything except connections that belong to one person |

- The owner is looked up at every call. A project that changes hands counts for its new owner from its running sessions' next call.
- A helper, a judge, a retry and the next model of a persona's list are the same caller.
- When the owner cannot be read, the call reaches nothing.
- A key that belongs to nobody may use everything the admins may. The card lists such keys. While users are on, a new key needs an owner.

## Give something (Access → Users → What each user may use)

One row for each connection:

- **May use:** press *Give*. *Take away* ends it with the next call.
- **Agents at once:** how many this person may have there at the same time, chats and sprints together. A sprint is one agent, whatever roles work in it, its review included. Which work belongs to one sprint is what the coordinator says, a user's own coordinator too; calls, tokens and dollars are counted either way. Every other call that runs is one agent, whatever session it names. A call without a place waits up to a minute; a new sprint does not start until there is one. It holds by itself. When a group made by hand (Agent assignments) also has a row for them, the lower number holds, and the page says so.
- **Models:** empty means every model of the connection, also ones it gets later. A new connection is not given to anybody.
- **Limits:** calls and tokens in 24 hours, dollars in 24 hours and in 30 days. Each looks back from now; none starts over at midnight.
- **Used:** what counts against each limit now.

Giving more, a new admin, and taking a key or project from a user to an admin need an admin who signed in with a name and password. Taking away does not. The operator chat can read this page and take away.

**Try it** shows which connection and model would answer that person for a persona, and why the others would not. It sends nothing to a model.

## Limits

- A call is counted before it is sent: the prompt with a fifth more, and the longest answer it may have. Calls beside each other cannot run past a limit together. When it ends, the real numbers take the place of the reserved ones.
- The router shortens the longest answer so that it fits into what is left.
- A call that breaks off keeps what was reserved.
- At a limit, the next model of the persona's list that was given answers. When there is none, the refusal says when there is room again.
- A connection that is paid per call can be given only with a dollar limit. A model without a known price cannot be used there, and is closed when its price goes away (Models).
- The limits do not need Budgets to be on.
- You get an alert at 80 and at 100 percent, once a day for each limit.

## Subscriptions

This router gives a subscription only to the person it belongs to. To share, use a local model, or a pay-per-call connection with a dollar limit.

- **Whose subscription it is:** choose a person, and the connection is closed to everybody else, the admins, their sprints and the router's own work included. It stays theirs after a rename, a second connection to the same account and a removal.
- Only a subscription can be one person's own. A connection with an API key is given with limits.
- **A limit of dollars or tokens and pictures:** a picture on a connection that is paid per call has no price that could be counted, so it is not sent. Calls are counted.
- **The router's own model** (the brain) is not on the ledger. A user with a limit on its connection does not get it.
- **What is given on a connection** goes with it under a new name. When the connection is removed it is gone, also when another one has the same address.
- Subscriptions that belong to nobody are shared by the admins.
- When its user is deleted, the connection is closed to everybody until an admin says whose it is.
- **The person signs in on My account** (*What I may use*), sees the week and until when the sign-in holds. A stop is shown there with its reason; only an admin lets it go on.

## Before you switch users on

The card shows what closes: the connections each user's keys and projects lose, and each program that called without a key in the last seven days with what it would get. Give each program a key of its own first.

## Restore, update, going back

- **A backup that is restored:** the stricter of both holds. A user has what both have, with the lower numbers. A personal connection stays personal. What was used in the last 35 days stays used. What could not be read is not given, and the Inbox says it.
- **An older version** (before v0.181.426) knows none of this. So config.yaml has the personal connections and, while users are on, the users' keys as switched off, with `on_since_426` beside them. This version reads them as on. An older one leaves them off.
- **Going back to the copy from before the update:** everything is as it was then. A connection that became personal since is switched off there. The update page names those connections before you confirm.
- **Who was an admin when the backup was made and is none now** comes back as an ordinary user. The page (Logs → Data) and `router.sh --restore` name them before the backup is put in place. An admin who signed in can tick who stays an admin. When nobody else could sign in as an admin, they are admins again, and the page and the Inbox say so.
- **Who can sign in with the backup and is switched off or no user now** comes back switched off, and is named the same way. Switch them on under Access → Users if they should be back.
- All of this holds with users off too: they can be on in the backup.
- **A project that changed hands since the backup** stays with its owner of now. The page and the script name each one, and an admin who signed in can tick to give it back to the owner in the backup. A project that is only in the backup keeps its owner of then if that user still exists, else it is the first admin's. The same holds for an owner who is not in the backup.
