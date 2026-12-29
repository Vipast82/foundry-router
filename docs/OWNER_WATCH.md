# The watching Owner

*Since v0.181.418.*

The watching Owner looks at one project when something happens there and writes down what it would
do. Next to that it shows what was really done. So you can see, before it is ever allowed to act,
whether it would have decided as you or your session did.

**It changes nothing.** It starts, pauses, approves and notes nothing, also when it is switched on.
There is no switch for that in this release.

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

## On the Overview

The router's Overview has a small card for each project that is watched: how it stands, its newest
suggestion in one line, what waits for you, and a link to the full card. While nothing is watched there
is one line with a link to the switch. *Hide* takes that line away in this browser; the cards come as
soon as a project is watched.

## Who sees it

The cards and the log follow the sign-in's projects. Settings and *Look now* are an admin's. A user, or a
sign-in limited to projects, does not see the figures of your subscriptions, nor the reasons it gave,
because they can name them. The operator chat and the Owner door cannot change its settings, and
restoring an older configuration leaves them as they are.

## When something is away

- **The coordinator does not answer:** nothing wakes. The card says since when. Then one look at what
  still holds.
- **The router was restarted:** it reads on from its place. A look that was cut off is marked and made again.
- **An older coordinator** does not report seats or merges: the card says so, the rest works.

## In config.yaml

`owner_watch.projects.<project>`: `enabled`, `persona` or `routes` (`backend`, `model`), `events`,
`stopped_minutes`, `idle_minutes`, `usage_points`, `wakes_per_hour`, `tokens_per_day`,
`paid_tokens_per_day`, `beside_local_hours`, `keep_days`. All of them are on the page.
