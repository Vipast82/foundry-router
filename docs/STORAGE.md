# Storage: every machine's disk on one page (Logs → Storage)

Since v0.181.411. The page says for the router, the workstation, each slot and the training archive: how much is free, what takes the room, how fast it grows and when it is full. It warns before that. **It looks and warns; it deletes nothing.** Below the machines is what the page had before: the router's databases, and giving their free space back.

## Where the figures come from

| Machine | Who measures | How often |
|---|---|---|
| Router, its data folder | the router | at most every ten minutes, in the background |
| Router, Docker's part | `install/router-storage.sh` on the router's machine | once a day, at about 04:40 |
| Workstation | the Foundry Client: free room, and the folders in small steps with a rest after each | free room every minute, folders once a day |
| Slots | the coordinator, as before | with its look at the slots |
| Training archive | the router, over the archive's own connection | free room once an hour |

No machine gets a new port or a new key for this. No page waits for a measurement: it shows the last one.

What could not be measured says so, with the reason. It is never shown as 0. Of the archive only the free room and what Foundry wrote are known, not its disks' health. Of a slot only the free room is known.

A workstation with an older Foundry Client, and a slot of an older coordinator, show their free room alone: no date and no alert. A machine that stopped reporting keeps its last figures with their age for two weeks, and says that there is no date.

## Set up Docker's part (once)

The router runs in a container and sees neither Docker nor the other containers; it does not get Docker's socket. A small script measures on the machine itself: the images, the build cache, the volumes, what each container wrote inside itself, and Meridian's folders and its `/tmp`. As root, in the router's folder, after the update to v0.181.411:

```bash
bash install/router-storage.sh setup
```

It first checks that systemd, Docker and a router that is new enough are there, and says all that is missing at once. Run it again as often as you like; what is already right stays as it is. Until then the page says "not set up yet", and nothing is alerted.

| Command | What it does |
|---|---|
| `setup` | checks, installs the daily look (a systemd timer and a copy of the script), measures once |
| `now` | measures now |
| `status` | is it installed, when did it run, what did it say |
| `remove` | takes all of it away; the page says "not set up yet" again |

`--container NAME` names the router's container (default `foundry-router`), `--meridian NAME` Meridian's (default `meridian`), `--no-meridian` leaves it out. The names given to `setup` stay for the daily look, for `status` and `remove`, and for the next `setup`.

The script changes and deletes nothing, and it opens no file in the router's data folder: the figures go in through `docker exec`, as the router's own user. Meridian's `/tmp` is measured inside its container, by that container's own `du` and user. When the script of a later release does more, the page asks for `setup` once more.

## When a disk is full

One reading a day is kept for each disk, for 90 days: the lowest use of that day. So a file that comes and goes within a day is no growth.

- **A date needs readings of 14 days.** Before that the page says "not enough readings yet".
- What was given back again does not count, so a dataset that is built and removed again gives no date.
- One odd day counts as an ordinary one: a large folder that appears, or a large clean-up.
- A disk has to grow in both halves of the last three weeks, and yesterday's readings have to agree with today's.
- After a clean-up of a disk that grows fast there can be no date for up to about two weeks. The limit for free room still holds in that time.
- It is an estimate. Something that grows for a week or more before it is given back can look like growth for some days.

## Alerts

They go where your other alerts go, as the class **storage** (Monitor → Alerts & digest). It is on for a phone, and off for e-mail until you switch it on there.

| Alert | When |
|---|---|
| A disk is under its limit | less free room than its limit; critical below half of it |
| A disk is full soon | full in fewer than 14 days at its present pace; critical below 3 |
| Something is over its limit | only for a thing you gave a limit |
| The router's machine is no longer measured | the script has reported before and says nothing for two days |

Only a fresh reading that says when it was taken raises or ends an alert. A machine that says nothing changes nothing for two weeks; then its alerts end. An alert ends a little above its limit, so a disk at its limit does not alert again and again.

Settings (`storage`), all on the page:

| Setting | Default | |
|---|---|---|
| `alerts` | on | all alerts about disks |
| `forecast_alert_days` | 14 | 0 = no alert by date |
| `free_limit_default_gb` | 20 | for a machine without a limit of its own; 0 = none |
| `free_limit_gb` | none | a machine's own limit; 0 = no alert for it |
| `item_limits_gb` | none | a limit for one thing in a machine's list |

The router's own limit stays `data_retention.warn_free_gb` and `warn_used_pct`, below on the same page.

## What the page advises for the training datasets

Each build of the dataset writes several gigabytes, on the router and again on the archive. With one build a week and one version kept (Logs → Training: every 168 hours, keep 1) it takes a fraction of the room. The page changes neither by itself.
