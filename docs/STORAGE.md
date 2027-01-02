# Storage: every machine's disk on one page (Logs → Storage)

Since v0.181.411. The page says for the router, the workstation, each slot and the training archive: how much is free, what takes the room, how fast it grows and when it is full. It warns before that. It looks and warns. What the machines may remove (since v0.181.414, "Clean-ups" below) is off until you switch it on. Below the machines is what the page had before: the router's databases, and giving their free space back.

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

The script opens no file in the router's data folder: the figures go in through `docker exec`, as the router's own user. Meridian's `/tmp` is measured inside its container, by that container's own `du` and user. When the script of a later release does more, the page asks for `setup` once more.

## Clean-ups

The card **Clean-ups** on the same page lists what could go: name, size, age, and why it may go or stays. **The lists are there while the switches are off, and every switch is off as delivered.** Each removal is an event: on the router's page for the pictures, in the project's events for a sprint folder, in the Foundry Client's events for a copy.

| What | What goes | Who does it | Switch |
|---|---|---|---|
| Old copies of the coordinator's database | copies the client made before an update, beyond the newest 2 | the Foundry Client, once a day | `client.clean_update_backups`, `client.keep_update_backups` (at least 1): the client's Settings, Updates |
| Folders of finished sprints | folders in the game's `.tracks` that stayed after their sprint | the coordinator, one at a time | `clean_sprint_folders`: Automation → Settings |
| Old pictures of Meridian's sessions | `/tmp/claude-1000/-app/<session>/images` in its container, files older than 2 days | the script on the router's machine, once a day | on this page: `storage.clean_meridian_images`, `storage.meridian_images_days` (at least 1) |

**Copies of the database.** The newest copy is opened and has to pass SQLite's quick check; if it does not, none goes. Nothing goes while an update runs or may still go back. The copy of an update that failed and could not be put back stays, as long as the client lists that update. A folder that holds anything else, that has another name, or that is a link stays.

**Folders of finished sprints.** A merged sprint loses its folder at once, as before. This is for one that was stopped after its work was on the main branch, or whose folder could not be removed then. It goes only when all of this holds, and all of it is asked again right before:

- its track was merged or stopped. A failed one stays, because its merge can be asked for again. One whose merge landed and whose Studio batch was red ends by itself when its sprints were put right on main ([COORDINATOR.md](COORDINATOR.md), "tracks"); the list says which sprint it waits for, or what releases a track that failed for another reason;
- its sprints are complete, and the main branch holds its last commit;
- it is on its own branch, and git finds no changed and no untracked file in it. An ignored file keeps it too, except what Foundry writes there itself: `__pycache__`, `tmp/`, `.plan/tmp/`, `kilo.jsonc` or `opencode.json` and their dated copies, `.kilo/.gitignore`. The list names what goes along. A repository that somebody made in one of these keeps the folder;
- no link in it leads outside, everything in it can be read, and no program uses it;
- no merge runs.

The branch stays, and so does every commit. When a program holds a file at that moment, git may leave some files behind: the list and an event say so, and you delete the rest by hand. Empty folders in `.tracks` that git does not know go too. Checkouts that Foundry did not make only show in the machine's list, and nothing is thinned out in a folder that stays.

**Meridian's pictures.** The script asks the router whether they may go and after how many days. It works inside Meridian's container as that container's own user, follows no link and removes plain files only. Run `setup` again once after the update to v0.181.414. The list and the switch take effect at the next daily run, or now with `bash install/router-storage.sh now`.

**Never removed by any of these, only shown with their size:** files saved from slots, copies made by hand, the training store, loose dataset files.

**Dataset versions on the archive.** With **packed (.gz)** (Logs → Training → Archive; `archive_datasets_gzip`, off) a new version's large `.jsonl` files go there as `train.jsonl.gz`. The router reads the packed file back, unpacks it, and compares both checksums before the version counts as archived. What is on the archive already stays as it is. Packing needs as much free room on the router as the largest file, and 2 GB more; without it the file goes as it is, and the page says so. A trainer that does not read `.gz` needs the file unpacked first.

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

## What does Kilo's own delete free? (v0.181.434)

Kilo keeps all its sessions in one database, which only grows. Foundry does not delete any of them. This command finds out what it would bring. It copies the database, starts a second Kilo on the copy, lets it delete the oldest sessions there and counts before and after:

```
python -m foundry_coordinator kilo-delete-try
```

It first says how much room it needs (the size of the database, twice, and 1 GB) and stops when there is too little. `--folder` names another place for the copy, `--sessions` how many of the oldest sessions are deleted in it (20), `--db` and `--kilo` another database or program. It then says which Kilo it was, for each table how many rows of these sessions were left, and whether the file got smaller or only has free room inside.

The real database is only read, and the second Kilo never opens it. Before the first start the command reads Kilo's program file: it must hold the lines by which Kilo takes its database from `KILO_DB` (they are in 7.8.32). Then it asks that Kilo, in an empty folder, `kilo db path` and `kilo debug paths`. If the lines are not there, or an answer is missing or names another folder, nothing is copied and it says what is missing. The copy holds no sign-in and no share, and of the PC's variables Kilo is given only what a program needs to start: no key, no password, no proxy (the try needs no network). The copy is removed at the end, also after Ctrl+C. After a hard kill the next start of the coordinator, or of this command, ends that Kilo, removes the copy and says so. Start it when few sessions run: a copy during which Kilo folds its log in is begun again, three times at most.
