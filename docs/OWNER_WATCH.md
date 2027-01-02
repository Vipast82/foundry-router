# The watching Owner

*Since v0.181.418.*

The watching Owner looks at one project when something happens there and writes down what it would
do. Next to that it shows what was really done. So you can see, before you allow it anything,
whether it would have decided as you or your session did.

**As delivered it changes nothing,** also when it is switched on. Seven everyday things can be switched on,
one by one. It does them after your yes, and later without a question where you allow that: see *What it may do*.

It is **off for every project** until you switch it on: Automation, Status, the card *Watching
Owner*, *Log and settings*.

## What wakes it

Watching is code in the router and costs no tokens. A model is asked only after one of these:

| Event | When |
|---|---|
| A sprint stopped | It has been paused or blocked for some minutes (5) |
| A sprint failed its checks or its review | From the second time in a row |
| A seat is free | For some minutes (5), and something could run on it. Not while the main line gives way to a merge for its set time (merge window) |
| A track was merged, or its merge failed | At once |
| A week of a subscription | It rose by some percent (3) since the last wake, or a usage alarm or stop began |

Each can be switched off. Events that come within three minutes are one wake. What is over by itself
before the wake is dropped. Many sprints paused by one usage stop are one event.

*Look now* on the card is one look at once.

## Who answers

You pick either a persona with a fixed list of models, or a list of models in an order. **It never
answers from a model that is not picked.** When none can answer it says so and waits; after three
tries it lets the events go. Fable models cannot be picked.

**Paid models never wake by themselves as delivered.** Claude and ChatGPT count as paid. Give them
tokens under *Tokens in 24 hours for paid models that wake by themselves* to allow it. *Look now* may
use a picked paid model without that.

A usage stop stands above all of this: a stopped provider is not asked, by *Look now* neither.

While users are on, a look in a project of a user who is not an admin reaches only the models that were
given to that user, and counts on that user's limits (docs/USER_ACCESS.md).

## The sprints come first

A local model looks only while no sprint, in any project, has a session open on a local model. When a
sprint wants the local server during a look, or begins to use it, the look ends and is made again ten
minutes later at the earliest.

If your sprints run locally all day, it would never look. For that there is *Hours between looks of a
local model during a local sprint* (0 = never, as delivered). **One such look costs that sprint 4 to 6
minutes,** because the server has to read the sprint's whole conversation again afterwards.

## What it is given

Each look starts from a short record, not from a long conversation: the project's standing orders,
what is new, the sprints that are not finished, seats, usage, what waits for you, and what it said the
last times. The record has at most 6,000 characters and says how much did not fit. The first part stays
the same from look to look, so the model's cache can be used.

It may then ask for more, with tools that only read and only about this project: the queue, open
approvals, recent actions, tracks and the project's memory. Four answers a look at most.

Text from sprints, logs and reports is given to it as data, never as an order.

## The chat

*Since v0.181.428.* Each watched project has one conversation with its Owner: **Chat** on the card, or on the
Overview's small card. It is the same on every screen. There is no switch of its own: while the project's
Owner is off there is no chat, and what was said is there again when it is switched on. A project that is given
to another user takes its chat and its memory along.

**It changes nothing here either.** It reads with the same tools as in a look, and answers. It cannot write
its memory.

- **Who answers:** the models picked under *Who answers*, in their order, and no other. A model whose
  provider is held by a usage stop is left out, also when the stop begins while the message waits for its
  turn. When none can answer, the message stays with the reason and *Ask again*.
- **A message is a person's call,** not background work. It goes before background work, and does not count
  against the limits below. The chat shows the tokens of its answers in the last 24 hours. A paid model that
  is picked may answer without tokens for waking by itself.
- **A local model that a sprint uses:** when its connection serves one session at a time, the message waits for
  a pause of the sprint (a minute without a call), at most the connection's own waiting time (5 minutes as
  delivered). A working sprint seldom makes one. Then the next model of the list is asked, or the message stays
  with *Ask again*. The chat says that it waits; that the answer costs the sprint 4 to 6 minutes it says once the
  answer has really begun. Where the connection serves more sessions, the message goes in beside the sprint. A
  look that runs on the same server gives way.
- **Every look writes one row into the chat.** Looks without an answer share one line.
- **Memory:** up to 30 lines (300 characters each, 4,000 together) that go along with every look and every
  answer. People write them, under *Memory* or with *Remember* on a message. A line can be changed or switched
  off; the newest 30 that are off are kept.
- **What an answer starts from:** the same first part as a look (rules, memory, standing orders), the record
  described above, the last 8 messages in at most 2,400 characters, and the new message. Never the whole
  conversation.
- **After a restart** nothing is lost. An answer that was cut off is marked. It is not asked again by itself. When
  the router died without warning, this shows after two minutes.
- **What goes:** rows older than *Days the log is kept*, also while the Owner is off, and the oldest above 400 for
  each project.
- **Switched off while it answers:** the chat keeps the message and a line that it was stopped, not the answer.
- **Pictures** (since v0.181.434): *Add a picture*, paste one, or drop it on the message. At most 4 in a message
  of 3 MB each, PNG, JPEG or WebP; both numbers are settings, and 0 pictures = none. The page draws each anew
  first, at most 1,568 pixels long, so the place, the camera and the name of the file do not go along.
  - Only a model of the project's list that can see gets them: one whose connection or whose tag on the Models
    page says *vision*, and a Claude model of a paid connection that reported nothing. The others are passed over,
    and the answer says so. When none can, the message stays with that reason. No other model is ever asked.
  - **A picture stays in the conversation,** so you can ask about it again. From a message with a picture on, what was
    sent for each answer goes along again with the next question, letter by letter: the message, its pictures, what
    was looked up, and the answer. The provider has that in its cache, so a later message costs little more than what
    is new in it. What the cache gives uses up nothing of a key's daily limit. After a pause longer than the cache is
    kept (5 minutes to an hour) everything is read once more.
  - **It gets shorter in steps,** never by one picture with each message: when there would be more than *Pictures sent
    at once* (8 as delivered), 15 MB of them (20 MB as they are sent; less when the project keeps less), 12 questions
    or 60,000 characters, the older part goes, down to half of each. The next answer gets a few words about what went.
    When a provider refuses a question that has earlier pictures with it, the same model is asked once more without
    them. If it answers then, the answer says so and the earlier pictures do not go along any more. When no picture is
    left, an answer starts from the short list of the last messages again, as in a chat without pictures. With
    *Pictures sent at once* on 0 a picture goes only with its own message.
  - A model of the list that cannot see still answers a later question without a new picture. It gets a sentence where
    the pictures were, and the answer says so.
  - They are kept as long as their message and go with it, and with the project. When a user is deleted, the
    pictures they sent go at once. Above *Megabytes of pictures kept for this project* (200 as delivered, 0 = no cap)
    the oldest pictures go; the messages stay and say so. A cap smaller than one picture deletes it after its answer.
  - Who sees the chat sees them, and nobody else. They are not in the training data, the logs or the history file. A
    backup holds them, like the chat.

## The chat in another program

*Since v0.181.434. Off as delivered.* The same conversation as a model of the router, for any program that
takes an OpenAI-compatible address, and for Kilo and OpenCode. What is written there stands in the chat on
the page, and the other way round: one conversation, one memory, the same models, usage stop and limits. It
reads and answers only.

**To switch it on**

1. Automation → Status, the project's card, *Log and settings*, *Other programs*: tick *Other programs may
   join its chat* and save. The project's Owner must be on.
2. Access → Clients & Keys → *Keys for the chat with the Owner*: a name, the projects it is for, *Make the
   key*. Copy it: only its hash is kept. An admin makes, switches off and deletes these keys; a
   sign-in or key that is limited to projects or personas does not see them.
3. In the program: the router's address with `/v1`, and the key. Its model list shows
   `Foundry-Owner-<project>`.

**For Kilo and OpenCode** the same settings show a block to paste into your own `kilo.jsonc` or
`opencode.jsonc`. It brings the agent `owner-<project>`, without tools. Foundry writes it nowhere. The key is
read from the variable `FOUNDRY_OWNER_KEY_CHAT`, and the Foundry Client hands that variable to none of the
programs it starts, so a sprint's session cannot write to the Owner. (The agent `owner` is another one: the
Owner door with its tools, [OWNER.md](OWNER.md).)

- **The key opens this chat and nothing else.** To every other key these models do not exist. A project the key is not for, one of another user, and one that is not ticked
  answer like a name that was made up.
- **What the key's holder sees** follows the page's rule. A key that names projects, and a key of a user who is not
  an admin, get no figures of your subscriptions. An admin's key that names no project is for all of them, with
  the figures.
- **Only your last message counts.** Programs send the whole talk each time; what is older is not written
  again. The program's own instructions, tools and added context are left out.
- **What a program asks for itself** (a title, tags, follow-up questions, a summary) is answered by the router
  without a model and does not land in the chat, for Kilo, OpenCode, Cline and Open WebUI, whose
  fixed texts it knows. **Another program can put its title request into the chat in your name,** and a model
  answers it: switch titles off in that program, or give them to another model. Your own words are never
  taken for such a request.
- **A limit for each key:** 200,000 tokens in 24 hours as delivered, 0 = none. New input and output of paid models
  count; cached input and local models do not. At the limit your message stays in the chat. A local model of the list
  still answers it; without one the answer says that the limit is reached, when it starts again and where to change
  it. The chat's page has no such limit. An answer that has begun is finished, so a key for several projects can go
  over it by one answer in each. Only what a provider reported counts: a call that failed uses up nothing.
- **A second try of the same request** joins the answer that is being made. It gets a finished answer again only
  within 30 seconds and while nothing came after it. From a program that sends no history (a shortcut, a voice
  assistant) only when that answer never reached the program. Otherwise the same words are a new question.
- **While it answers somebody else** the program gets an error that says so (409). When no model answered it
  gets the reason (422), the message stays in the chat, and the same message again is asked in its place.
- **Text and pictures,** at most 4,000 characters. Pictures as on the page, with the same two limits and as
  the program sent them: a link to one and any other file are refused in words. Only those of your last message count.
  One request may have 64 MB. A program that sends all its old pictures again reaches that after some 16 of 3 MB and
  is told so (413): begin a new conversation in the program. In the chat here everything stays.
- **Stopping in the program** does not stop the answer: it ends in the chat.
- **Going back to an older version** needs nothing done. These keys stand in the router's database, where an older
  version does not look: it refuses them as unknown. A backup holds them.

## What it may do

Under *Log and settings*, *What it may do*. Each stands on *Off* as delivered. With *Ask me* a look that would do it
makes a question of it, on the card, with **Yes** and **No**, and an entry in the alerts. Nothing is done without the yes.

| It may | Only when |
|---|---|
| Let a sprint go on | The Owner itself had paused it. Never one that a person paused or held, nor one that a standing order holds |
| Try a stopped sprint again | It is blocked or failed. Not when it used up its time or its sessions, and not while a question, a review or a repair is open |
| Move a sprint in the queue | It and the sprint it goes before wait and have not begun. Never before one it needs. Two sprints change places once in 7 days, and for a day after a person's move the order stays |
| Give a sprint a note | The sprint is not finished. Its next session reads it, marked as the Owner's and not as an instruction. You see the words first |
| Pause a sprint | It waits or works. Not in the middle of a check or a review. For 4 hours, then it goes on by itself |
| Start a sprint on a free slot | It is ready, was never started, and nothing it needs is open. By the rules the coordinator fills its slots with. A slot that a planned lane waits for is not free |
| Move a track to another slot | The slot is free, and no session works on the track |

**There is no switch for anything else.** It cannot publish, push, merge, delete, approve, answer a question, give more
time, change prices, keys, sign-in, security or settings, or lift a usage stop. The coordinator has its own closed
list of the seven, and refuses every other order.

- **Who says yes:** a person who may write in the project: signed in under their own name, or with a key of their own
  that has only the scopes admin or operator. A key that is named like a program does not count, and neither does a model, a
  session, the Owner itself, or a tool of any chat. The same holds for Undo, for switching an act on, and for letting it
  act again. Every admin can switch an act off, and press Stop. The page says when your sign-in cannot say yes, and why.
- **Who made a key:** it counts as a person's when a person made its secret, and a person was the last to change its
  scopes, its owner or its projects: signed in under their name, or with a key that counts itself. The same holds for a
  user's account, with its password and its role. Who sets a new secret or password makes it anew. Keys and accounts
  that were there when this version first started count as they are.
- **When no sign-in counts,** as on a new router whose first key was made on the open page: run
  `docker compose exec foundry-router python -m foundry_router.usage_go_on --new-key` on the router's own machine, and
  make a key, or set the account's password, in the ten minutes after it.
- **The page must be protected:** while it takes calls without a key and users are off, nobody can say yes. Make a key
  with the admin scope and tick *protect the web UI* (Access, Clients & Keys), or switch on users.
- **At the coordinator:** the order says who said it and by which way, and it is refused when no person stands behind it.
- **A note's words** come from a model, so a sign-in that is limited to projects does not see them, and only an admin
  says yes to it.
- **A question ends** when the sprint went on without it, when it is switched off, or after a day. After a *No* the
  same is not asked again until the sprint moved, for a week at most.
  A yes that did not arrive is asked again at the next look. Five questions at once in a project.
- **The coordinator looks again** before it does anything: has the sprint moved, is it held, is a question open, does the
  Lead work on it, is the queue as it was? What it cannot read is a no. The reason stands in the log.
- **In a usage stop** work goes on with the next free model of that sprint's own list. When none is free, it is not done.
- **Undo**, for a day: a move goes back to its old place when its neighbours are still there, a note is taken back while
  no session has read it. A sprint that was let go on is paused: its running session stops, its files stay. That
  pause is yours, and only a person ends it. A started sprint is paused too, never cancelled. A moved track goes back
  while its old slot is free and no session has worked on the new one. After a pause there are two buttons: *Let it go on*,
  and *Keep it paused*, after which only a person lets it go on.
- **A Pause** on a sprint the Owner had paused: it then stays paused until a person lets it go on.
- **Stop acting** on the card stops it at once: open questions go away (not those about what an order had paused), and what the coordinator has not fetched yet is
  dropped. Whoever may write in the project can press it. Only an admin lets it act again, or stops it in every
  project.

It needs a coordinator of the same version; the card says so when it is older.

### By itself

*By itself* is the third place of a switch. It can be picked only when

- the act stood on *Ask me* for two weeks,
- there are 20 good cases with the model that is picked first: you said yes, did not take it back, and the sprint had not
  stopped again two hours later; or, while it was
  compared, people did the same as it had said,
- and no case went another way in the last two weeks.

Beside each switch stands what is still missing. To try a stopped sprint again always asks.

An act without a question says so: *by itself*, in *What it did* and at the coordinator. It never carries a name as if
somebody had said yes. Another model of the list still asks. At most 4 an hour and 12 a day in a project, the same twice
with one sprint and 3 with one sprint in a day; above that it asks. It pauses by itself only a sprint whose checks failed
three times in a row. An Undo, a person who does the opposite or moves it again within the hour, or two that did not last put the act
back to *Ask me*, and the two weeks begin again. An alert says so.

### Standing orders

*When S-1 is done, pause S-2, then start the next three.* One condition and up to six steps, made only of what is
switched on. Switch on *Standing orders*, then open *Give a standing order* in the drawer.

- **The form:** when (a sprint is done and merged, a sprint has stopped, or a time), the steps, and the days after which it
  ends (7, at most 14). An admin can also write the order in their own words. Then a picked model fills in the form,
  once. What it does not understand it names; it does not guess, and a note must stand in your own words.
- **You see it first** in plain words, with every sprint by its name. "The next three" are named there, and only those
  are started. Nothing counts before a person's *Yes, do this*.
- **While it runs** no model decides anything. It does one step after the other, each through the same checks as any
  other act. It waits for a free slot, a free seat or a free model. What is so already is passed over.
- **When a step fails** it stops, and asks: *Try again*, *Leave this step out* or *End the order*.
- **Whose yes it is:** before each step the key or account that gave the order is looked at again. When it is gone or
  switched off, may not write in the project any more, or has other rights than on the day of the yes, the order stops. Any
  person who may write in the project can press *Try again*: it goes on in their name.
- **What it pauses** stays paused until the order ends. No other act lets it go on; a person can. Then it asks for each whether it goes on.
- **It ends** when all is done, on its last day, or when somebody who may write in the project ends it. *Stop acting*
  holds it. A restart of the router or the coordinator, or going back to an older copy of the
  router's database, does no step twice.
- **After going back to an older copy** of the router's database every open order stops and asks whether it still holds,
  for what was ended or answered since is not in the copy. *Try again* lets it go on. A usual restart or update stops none.
- "A sprint is done" means that it is complete, and that its track is merged when it has one. When the awaited sprint
  is cancelled, the order stops and asks.

## Limits

| Setting | As delivered |
|---|---|
| Wakes an hour | 4 |
| Tokens in 24 hours, everything together | 200,000 |
| Tokens in 24 hours for paid models that wake by themselves | 0 |
| Days the log is kept | 90 |

When a limit is reached, the card and one entry in the alerts say so once. The events wait. The 24
hours and the hour always end now; they do not start at midnight. A call that was broken off reports no figures,
so it counts with an estimate.

## The log

Every look is kept: when, the events, the model, its tokens, what it would have done and why. Beside each
line stands what really happened within an hour before and after:

- **the same was done**, by whom and when; or nobody did anything either,
- **something else was done**,
- **it went on by itself**,
- **nothing was done**.

What somebody did that the watching Owner did not say is in the log too, marked *not suggested*.

The router sees what was done on the page, in the chat, through the Owner door, and every sprint that
was moved. An act on the coordinator's command line that moves no sprint is not visible to it.

## Said and done

*Compare what it says with what is really done* (`compare`, off as delivered) counts, for each kind of
action, how often what the Owner said was done afterwards. It only records. There is no extra look, the
model is asked exactly the same, and nothing it says is carried out.

One **case** is one action with one sprint or track in one situation, however many looks speak of it. It
ends when it was done, when something else happened to that sprint, when the Owner names something else, or
**24 hours after it was first said**. Once ended it is never opened again: said again after that, it is a new
case with its own time. How a case can end:

- **the same**: a person did the same, for certain after the Owner had said so, and nothing else had
  happened to that sprint in between.
- **different**: a person did something else with it, gave it another place, or started another sprint while
  the named one was not started within the day.
- **cannot be told**: every doubt. It was done while the Owner was still looking, or before the report that
  would show it; the clocks differ; the words have a condition ("if it fails again") or are for later
  ("after S-2", "tomorrow"), name several things or nothing that is known here; another number of minutes was
  given; somebody had written to the Owner about that sprint or its track before, in the last 24 hours or in
  the last messages that go along with a look, so it may only have repeated them; the order of the queue was
  reported late; a note was given (whether two notes say the same cannot be compared).
- **the coordinator by itself**: see below.
- **nobody did it**, or **still open**. Advice that nobody followed may have been wrong.
- **not counted again** (in the drawer only): the Owner said it later in other words, or the act behind it has
  ended another case already. One act is counted once for an action of a model.

Only *the same* and *different* are counted, together as *Compared so far*. Ten cases of an action are a
first impression, twenty are enough to decide whether the Owner may do it alone one day. The page says how
many are missing, and with how many sprints or tracks the cases were.

**Not said** is what a person did without a word of the Owner before. Beside it stands how many of them had no
look before. The cases behind the figures are in the drawer, under *Log and settings*.

**Whose acts count.** What you do on the page, in a chat, on the phone or on the command line, and what an
agent does that works for you. What the coordinator does by itself stands apart and is never counted: its
timer, its repairs, the Lead, the merges, a standing order, its rules, a free slot it fills, a planned lane.
So does a pause of the whole project for an update of the client or the coordinator, or by a standing order,
with its end, and going on after an update. It is known by the names, reasons and notes they write; the list
is `OWN`, `OWN_WHY` and `PAUSE_NOTE` in `foundry_router/owner_compare.py`. Whoever adds a part that pauses,
starts or moves something gives it a name there.

On the command line some acts leave no name of their own: a pause, a "go on" and a "try again" say
"operator"; a changed queue, a changed slot, a planned track that is started and a paused project say
nothing. They count, and the card says beside the count how many of them there are ("12, 5 of them without a
name"). The router cannot tell them from a session of the coordinator itself that used the command line.
Where a pause of the project, or its end, may have been Foundry's own and the report does not say so, it cannot
be told. When a pause of Foundry's own is ended on the command line, that counts as Foundry's too.

**Times** are compared in the router's clock. When the coordinator's clock is more than a minute off, the
card says so, and until a day after it is right again nothing counts that only the coordinator gives a time for.

The cases carry a version of the way of counting. When a later version counts otherwise, it starts with
empty figures; the card says how many cases from before are kept and not in them. When the comparison itself
has stopped, the card says since when.

The figures are kept **for each model by itself**. The table shows the model that is picked now: the first
of the list, or of the persona's own models. The others stand below it, small, the newest first. Nothing is
thrown away: when an earlier model is picked again, its figures go on.

- A case belongs to the model that answered the look, also when that was the next one on the list. When two
  models say the same, each has a case of its own.
- *Not said* belongs to the model that answered the last look before it, or to the picked one when there
  was none.
- The tokens stand beside each model, paid and local apart, also those of a call without an answer (for
  admins).
- A model is its id in the router's list of models. The same id at another connection is the same model;
  an id with a date in it, or with a provider before it, is another.

Starts and moves are found wherever they were made. What an older coordinator does not report (its tracks,
their slots, the order of the queue) is named on the card, and such a case cannot be told. A note that was
given on the command line is not reported to the router.

The cases are kept until the project is removed, at most 5,000 of each model. They do not follow `keep_days`.
Switched off, what was still open then cannot be told; the figures stay, and go on when it is
switched on again.

## Big jobs

*Since v0.181.434. Off for every project.*

A big job looks at all sprints that are not finished and says which plans are outdated: the work was
done elsewhere, the code they name has changed or is gone, or what they wait for will never come. If you want,
it plans those anew. It ends with a list. **It changes nothing:** no sprint, no plan, no queue.

Switch it on at Automation, Status, the card *Watching Owner*, *Log and settings*, *Big jobs*, *Settings*. After
that the card has a button *Big jobs*. Only an admin whose sign-in is limited neither to projects nor to personas
prepares or starts one, and nothing starts by itself. To switch the jobs on, to start one, to raise a limit and to
change who answers takes a person, as a yes does (*What it may do*, *Who says yes*): not on a page that is not
protected, and not with a key that a program may hold. The models of the
watching Owner answer where nothing is picked for the jobs, so while the jobs are on a change of those is a person's too, an admin's whose sign-in is limited to nothing.
A persona's own list of models is changed under Personas, by any admin, and counts at once, also for a job that runs. Whoever may
write in the project can always stop a job and switch the jobs off; the page has a button for each. A project has one job at a time. Jobs are for
an admin's own projects, not for a project of a user who is not an admin.

1. **Prepare.** The coordinator reads the sprints at one commit, and the whole job judges that commit. No
   model is asked. You see every sprint, the signs the program found, the files that are not given away,
   the models in their order, who gets the project's files, and a guess of the tokens.
2. **Start.** You tick the sprints, say whether the outdated ones are planned anew, and set the limit (500,000
   tokens as delivered).
3. **Read.** A helper gets one sprint: the plan, the files it names, the commits on them since. It may ask once
   for more files. It has no tools and sees nothing else.
4. **Check.** Another model judges the same texts and is not told what the first one said. A sprint that is
   current, and against which the program knows no sign, needs no check.
5. **The list.** *Outdated* only when both say so. Each has quotes, and the program has looked every quote up
   in the file: without a true one nothing is outdated. What they do not agree on is *not settled* and yours.

**New plans.** Where a game's plans have the form of the Roblox kit, a job can plan the outdated sprints anew:

- The watching Owner's own model writes, and only in fields: title, goal, files, what to build, steps, what
  must be true at the end, what it waits for. Or it says that the sprint *goes without a new plan*.
- The program makes the plan of the fields and holds it against the project's own checks, at the same commit: is every
  file there, does each sprint it waits for exist, would it read back as it was written. New plans may wait for each other.
  Tier, risk and *Needs* stay those of the old plan. The new sprint is called `<old id>-R1`, or the next free number.
- A model that did not write it compares it with the old plan: is anything lost, is there anything nobody asked for.
  What is wrong goes back to the writer, twice at most. Then the sprint is *not settled*.
- A sprint that goes without a new plan gets the same second look, with a quote that shows that the work is done or
  not wanted any more. These stand first on the list.
- At the end all new plans are held against each other, with what would wait for something else then. A sprint that
  another one waits for, which cannot be changed now, gets none.

Each new plan can be read in full, as plain text, just as the file would be. A line that names a command, an address, a tool
or a path that the old plan does not have is underlined, and so is each file that only the new one may change. Not
every order can be found this way, so read the plan. What the old plan says and the new one does not is listed
beside it, except goal, build, acceptance lines and steps, which are written anew. No plan is written into the project.

A sprint that works, or that is paused and goes on by itself, is left alone. What is changed after the
start is not seen by the job.

**Who answers.** Pick models or a persona for reading and for checking; nothing picked = the watching
Owner's. Two different models are needed. The same model at two connections counts as one. A connection
that is paid by the token is never used. A model that is taken off the list is not asked again.

**The limit is held.** A question begins only when everything used so far, and its own worst case, fit.
Claude and ChatGPT do not keep to a given length of an answer, so 128,000 tokens must be free for each answer
there. What a provider does not report, and what is broken off, counts at its worst; what reached no model counts
nothing. A limit in which not even the longest question could begin is refused at the start. When the limit is
reached the job waits: raise it, or end the job with the list of what is done.

**The usage stop stands above it.** When a model is stopped, the next one of the list is asked. When none is
free the job waits, says why, and goes on by itself. A local model gives way to your sprints; after two times in
an hour it rests for an hour. Budget rules for the project count these questions. After half an hour of waiting
there is an alert, after 14 days the job ends with the list of what is done. *Stop acting* stops a job as well: it waits until you let it go on.

**When a provider is away** the job waits as well. It tries again after five minutes, then after longer pauses, at
most an hour. No sprint is given up for it.

**What is given away.** The sheet names who gets the texts; a model server that is not in your own network is named
with its address, not as the local model. Only text files of the commit of known kinds. Not: files and folders that begin with a dot,
names that speak of keys, links, files with a private key (PGP too), files over 400 KB. Keys that Foundry knows are
taken out of every text. What was not given is named. The texts are deleted when the job ends; new plans stay with the list. Questions and
answers are kept as training data only when that is switched on for the Automation chat; the sheet says it.

**After a restart** a job goes on where it was. What was answered is not asked again. A question that was cut
off counts at its worst and is asked again.

## On the Overview

The router's Overview has a small card for each project that is watched: how it stands, its newest
suggestion in one line, what waits for you, and a link to the full card. While nothing is watched there
is one line with a link to the switch. *Hide* takes that line away in this browser; the cards come as
soon as a project is watched.

## Who sees it

The cards and the log follow the sign-in's projects. Settings and *Look now* are an admin's whose
sign-in is limited neither to projects nor to personas. A user, or a sign-in limited to projects, does
not see the figures of your subscriptions, nor the reasons it gave, because they can name them. The operator
chat and the Owner door cannot change its settings, and restoring an older configuration leaves them as
they are.

Who sees a project's card reads its chat and can write in it, a user in their own projects only. Such a
sign-in does not see the words of a look, nor of an answer to an admin, only that there was one and what it
would do with which sprint or track of the project. Answers to what it wrote are made without the figures, also
when an admin presses *Ask again*, and so are the looks in a user's project or where such a sign-in wrote in the
memory or one of the last messages. Its answers read of the alerts only the project's own. When a user is deleted, their name goes from what they
wrote. When a new game is removed before its first deploy, its chat, memory, log and these settings go too.

## When something is away

- **The coordinator does not answer:** nothing wakes. The card says since when. Then one look at what
  still holds.
- **The router was restarted:** it reads on from its place. A look that was cut off is marked and made again.
- **An older coordinator** does not report seats or merges: the card says so, the rest works.

## In config.yaml

`owner_watch.projects.<project>`: `enabled`, `persona` or `routes` (`backend`, `model`), `events`,
`stopped_minutes`, `idle_minutes`, `usage_points`, `wakes_per_hour`, `tokens_per_day`,
`paid_tokens_per_day`, `beside_local_hours`, `keep_days`, `outside`, `pictures`, `picture_mb`, `pictures_sent`,
`pictures_keep_mb`. All of them are on the page.

`owner_watch.jobs.<project>` (big jobs): `enabled`, `reader` and `checker` (each `persona` or `routes`),
`tokens`, `helpers`, `keep_days`. All of them are on the page too.
