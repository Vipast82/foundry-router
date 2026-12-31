# Updating the router from its own page

Overview -> Update says when a newer signed release is out, with its notes, and installs it: one click, or by itself at a time of day. A line under the header says so too, for admins, on the admin page, the control center, Automation, the game wizard and the setup wizard.

The router runs in Docker and cannot replace itself, and it does not get Docker's socket: with that, a program inside the router could do anything on the machine. Instead a small helper runs on the router's machine as a systemd service. The router can ask it for one thing, "update to release X". Everything else the helper decides itself.

## Once: set up the helper

In the folder the router was installed in, on its own machine, as root:

    bash install/router-update.sh setup

It works for an install with `router.sh` (the folder is `/opt/foundry-router/app`) and for a git checkout that is started with `docker compose`. The router has to run v0.181.404 or later: update to that one the way you did before. It needs systemd; on a machine without it the page shows the command below instead of the button. `setup` stops with a reason when something does not fit, and changes nothing then.

What it installs: the service `foundry-router-update`, a copy of itself in `/usr/local/lib/foundry-router-update`, and a folder that only root can read, `/var/lib/foundry-router-update`. After each update it replaces itself with the copy from that signed release.

| command | what it does |
| --- | --- |
| `now` | update from this machine, with or without the service. `now X.Y.Z` takes that release |
| `now --no-copy` | without a copy of the databases, when there is no room for one. Only here, never from the page |
| `status` | what it found, and how the last update went |
| `back` | after "a person has to look": try the way back to the version before again |
| `clear` | the router runs again: allow updates again |
| `remove` | take the service away. The router stays as it is |

All start with `bash install/router-update.sh`, as root. `--container NAME` is for a container that is not called `foundry-router`.

## Who may start one

The owner, by the same proof as for a stop of the usage safeguards (USAGE_GUARD.md, "Letting it go on"): with users on, an admin who signed in on the page; with users off and the page protected, the admin key typed again for that step. On a page that is open to everyone the button is not there, because the router could not tell you from a program; the page says how to protect it and shows the command for the router's machine. No session, no coordinator, no chat and no Full admin chat can start an update, switch "by itself" on or change its time, whichever way they save the configuration.

## What happens

1. **Check.** The helper reads the release's signed list itself and takes the release only when the release key signed it, it is newer than what runs and than the checkout, and its tag is the one commit the list names. It also stops here when the checkout has commits of its own, when a file of the router itself was changed, or when the release changes a file you changed too. Settings in `.env` and `docker-compose.override.yml` stay; an override that you put beside the compose file since the last start counts from now on, as with `docker compose up`.
2. **Build.** The new version is built from exactly that commit, beside the running router. This takes some minutes; the router goes on working. Docker's disk needs 4 GB free.
3. **Try.** The new image has to load, without your data and without network.
4. **Move.** The checkout goes to the release.
5. **Stop and copy.** From here the router does not answer. Its databases and settings are copied.
6. **Make the container** of the new version, with the ports, folders, networks and variables the old one had. If one would be missing, the version before starts again.
7. **Start it and wait** until `/health` says the new version and its port on the machine is open, and a minute more. A version that is busy converting its databases is waited for, up to half an hour, as long as it does not crash.

When 1, 2 or 3 fails, nothing was changed. When a later step fails, the version before starts again; once the new one was started (7), with its databases and settings as they were in the copy. The page shows the step it is at, waits while the router is away, loads itself again when the new version answers, and says how it ended, with the last lines of the log.

An update started with `now` and stopped by hand (Ctrl-C, a lost connection) is undone the same way.

**Afterwards:** unlock the secret store (Access -> Secrets), as after every restart. If you use the Foundry Client on a workstation, update it after the router.

## The copy

The page says before the click what the copy holds, how large it will be and what is free. **Without room there is no update from the page**; it says how much is missing. The main database often holds more empty pages than data: Logs -> Storage shrinks it.

- In it: the databases that lie directly in the data folder, and everything in the settings folder. A database is copied without its empty pages where that changes nothing in it, else as it is.
- **Not in it:** the folders inside the data folder, such as the training records and the media files. The page names them. An update does not copy them, and going back leaves them as they are then.
- One copy is kept, in `/var/lib/foundry-router-update/keep`, until the next one is whole. When there is no room for both, the old one goes first.

It is made and put back by a container without network, as the user the router runs as, with only those folders in it. Root itself never opens a file in the router's data or settings folder.

## A stop of Claude or ChatGPT stays

An update never ends or loosens one, and neither does going back: a stop, a cutoff or a limit that was stricter just before is put back, with an alert that says so. After a change of version every backend with Claude or ChatGPT models is on trial again (USAGE_GUARD.md). While one of the two is stopped, nothing is installed by itself; you can.

## What users were given stays

Going back does not open anything (v0.181.426, [USER_ACCESS.md](USER_ACCESS.md)). A connection that became one person's own after the copy was made is switched off in the copy that comes back; the page names it before you confirm. What users had used is noted, and counts again after the next update.

## What an update interrupts

The page names the sprints and calls that run. **Wait for a gap** installs the release as soon as none does; **Update anyway** interrupts them. Sprints go on by themselves when the router is back.

## By itself

Off until you switch it on, with a time of day. It installs in the two hours after that time, only when nothing runs, there is room for the copy, and neither Claude nor ChatGPT is stopped. Otherwise it tries again the next day. A release that failed is not tried again by itself. The secret store stays locked until you unlock it, so secret pulls answer 503 until then. Switched off again, it needs no proof.

| setting (`updates:`) | | on the page |
| --- | --- | --- |
| `check` | `true` | Look for a newer release |
| `check_hours` | `6` (1 to 168) | every ... hours |
| `auto` | `false` | Install it by itself |
| `auto_at` | `"04:00"`, by the router's clock (in Docker mostly UTC; the page shows it) | in the two hours after |

Looking asks GitHub for the newest release, and names neither the router nor you.

## What the helper refuses

- A checkout, a compose file or an `.env` that lies in a folder the router itself can write, or that everybody on the machine can write (a folder above them counts too). Otherwise a program inside the router could decide what root starts. The page says which one.
- A compose file with `include` or `extends`: the helper cannot tell where the other files lie. Put that part into `docker-compose.override.yml` itself.
- A container that was not started with `docker compose` from a folder on this machine, or that has no folder of its own for `/data` or `/config`.

Whoever can change the compose files or `.env` on the machine already decides what Docker starts there. The helper does not change that.

## A person has to look

When going back failed too, the helper stops, the page says "needs a person", and no further update starts. The reason is on the page (when the router answers) and in `status`. The databases from before are in `/var/lib/foundry-router-update/keep`, and the image of the version before is `foundry-router:previous` (or your image's name with `:previous`).

1. `docker logs foundry-router` and `/var/lib/foundry-router-update/failed.log` say why it does not start. Often it is the disk, Docker itself, or another program that took the router's port meanwhile ("address already in use"): put that right.
2. `bash install/router-update.sh back` does the way back again: the databases and settings from the copy, the checkout, the old image. It can be run as often as needed; the copy is only read.
3. Or you put the router in order yourself. When it answers again: `bash install/router-update.sh clear`. If the copy was never put back, `clear` sets it aside in a folder of its own and names it, so that no later update replaces it.

Do not only run `docker compose up -d` when the databases could not be put back: that starts the new version, on databases that may be partly the old ones.

If the machine is switched off in the middle, the service goes on from there when it is back: it finishes the update, or goes back. Without the service, the next `now` does. A copy that is more than six hours old is not put back by itself then, but only by `back`; and when the router was changed by hand meanwhile, nothing is put back.
