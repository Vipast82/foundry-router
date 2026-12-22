# Installing the Foundry router: one command, then the setup wizard

Since v0.161.0. The router is the one place Foundry is configured: backends, personas, budgets,
games, client keys, machines and secrets. This guide installs it on a new machine, or moves an
existing router there with one backup file.

## What you need

- A Linux machine on your LAN that stays on: a Proxmox LXC or VM, a NAS app host, a mini PC.
  Debian 13 or Ubuntu 24.04 is easiest, because the installer adds Docker itself. Any other Linux
  works once Docker (with compose v2) and git are installed.
- 2 CPU cores, 2 GB of memory and 10 GB of disk are enough. The models run on their own servers,
  not on the router.
- A Proxmox LXC needs `features: nesting=1,keyctl=1` for Docker.

## 1. Run the installer

As root on the new machine:

    curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/v0.181.270/install/router.sh
    bash router.sh

Use a release tag in the address (the newest is on the project's Releases page), not `main`: the
tag is the installer that release was tested with.

It asks the following; Enter accepts the default shown:

| Question | Default | Notes |
|---|---|---|
| install folder | `/opt/foundry-router` | `app/` (the release), `config/`, `data/` |
| web UI port | `11435` | |
| HTTPS listener for secrets | no | port 11436, a self-signed certificate. Turn it on later on Access → Secrets → Transport if you like |
| a backup to restore | none | a `.fbak` file, when you are moving a router (section 4) |

It then:
1. installs Docker and git if they are missing;
2. downloads the newest Foundry release (`--version X.Y.Z` picks another);
3. builds the image and starts the router;
4. prints the address, for example `http://192.168.0.112:11435/ui`.

## 2. The setup wizard

Open the address. A new router opens the **setup wizard** (`/ui/setup`); the full UI is one
click away, and every step can be skipped and done later in the full UI.

| Step | What you do | Also in the full UI |
|---|---|---|
| Start | **Set up a new router**, or **Restore from a backup** | Logs → Data |
| Protect the web UI (optional) | make your admin key (shown once: save it), then turn protection on | Access → Clients & Keys |
| Secret store | choose its passphrase (12+ characters). Write it down: after every router restart the store is locked until you enter it | Access → Secrets |
| Backends | remove the example servers; add yours (Meridian, CLIProxyAPI, llama.cpp, Ollama, any OpenAI-compatible server) with their address and key; each is tested when added | Backends → Backend pool |
| Personas | install the default persona set, then **Validate**: a few real round trips per persona | Routing → Personas |
| Budgets | switch budgets and their rules on or off | Routing → Guardrails |
| Game | the game's id, name, work branch and implementer persona | Automation |
| Machines | add Studio slots (docs/INSTALL_SLOTS.md) and see the workstation steps | Access → Machines |
| Finish | lists what is left; **Finish setup** stops the wizard opening by itself | the **Setup** button reopens it |

**Provider keys.** Keys the router itself uses for its backends (Meridian, CLIProxyAPI,
OpenRouter, LiteLLM) are typed in the Backends step or on Access → Secrets → Provider keys.
They are kept in `config/provider-keys.env` (mode 600), never shown again, and config.yaml only
refers to them as `${NAME}`. A key set in the host's `app/.env` wins over that file and can only
be changed there.

## 3. Backups

**Logs → Data → Backup & restore → Make a backup** downloads one file
(`foundry-router-<host>-<date>.fbak`) holding:
- config.yaml and provider-keys.env;
- the main database (personas, clients and their key hashes, machines, automation settings,
  history and logs);
- the secret store, whose values stay encrypted under the secret store passphrase;
- the HTTPS certificate, so slots that pinned it keep trusting the router.

Tick "also media and training files" to include those too (they can be large).

The file is encrypted (AES-256-GCM) with the **backup passphrase** you type when you make it.
Foundry never stores that passphrase, so keep it with the file, in your password manager. A
backup made by a newer router than the one restoring it is refused; upgrade first.

From the router host's shell (the passphrase is asked for, never put on the command line):

    cd /opt/foundry-router/app
    docker compose exec foundry-router python -m foundry_router.backup create /data/backups/manual.fbak

## 4. Moving the router to another machine

1. On the old router: **Logs → Data → Make a backup**. Copy the `.fbak` file to the new machine.
2. On the new machine: run the installer and give the backup's path at the "backup to restore"
   question (or `bash router.sh --restore /root/foundry-router-old.fbak`), then its backup
   passphrase. Or install a new router and choose **Restore from a backup** in its wizard.
3. Open the new router: everything is back. Unlock the secret store on Access → Secrets with the
   **old router's secret store passphrase**.
4. Point the machines at the new address if it changed:
   - the Foundry Client: Settings → router address;
   - Studio slots: `FOUNDRY_URL` in `/srv/studio-slot/slot.env`, then
     `docker compose up -d` in `/srv/studio-slot`;
   - chat clients (AnythingLLM, Open WebUI, Cline): their base URL.

   The easiest way to avoid this step is to give the new machine the old router's IP.
5. Stop the old router (`docker compose down` in its folder) once the new one works.

A restore keeps the files it replaced in `data/restore/previous/`, until the next restore. A restore that a power cut or a kill ended is undone at the next start and tried again (three times in all); the router then goes on with its own files. When the replaced files cannot be put back (a full disk, say), the router does not start and says so: free the space and start it again.

## 5. Upgrades

    bash /opt/foundry-router/app/install/router.sh --upgrade

It fetches the newest release (or `--version X.Y.Z`), rebuilds and restarts; config and data are
kept. Make a backup first (Logs -> Data -> Backup).

From v0.181.376 on it also protects you from a release that does not start:

- Before the new version starts, it copies the databases and settings to
  `/opt/foundry-router/before-upgrade`. The router is stopped while it copies. There must be room for
  the copy; without room nothing is upgraded.
- When the new version does not start, it puts that copy and the version before back by itself, and
  says why in `/opt/foundry-router/upgrade-failed.log`. A version that is still busy converting its
  databases is waited for, up to half an hour.
- **Not in the copy:** the training records in `data/training`. They can be very large.
- One copy is kept until the next upgrade has made its own, so that upgrade needs room for a second
  one. Delete the folder first when the router has run well and room is short.
- `--no-backup` leaves the copy out. The run then does not go back by itself.

If going back fails too, or the run was broken off before the new version answered, the next upgrade
stops and names the folder, because it may hold the only good copy. (When the new version answers by
then, the upgrade simply goes on, unless the run ended while the databases were being put back.) To put it back by hand, stop the router (`docker compose down` in
`/opt/foundry-router/app`), delete the `*.sqlite*` files that lie directly in
`/opt/foundry-router/data`, copy the files from `before-upgrade/data` there and those from
`before-upgrade/config` to `/opt/foundry-router/config`, and run
`chown -R 1000:1000 /opt/foundry-router/data /opt/foundry-router/config`. Then delete
`before-upgrade/needed` and run the installer with `--upgrade --version <the version before>`.

From v0.181.372 on it takes a release only when its `SHA256SUMS` is signed by the release key
(RELEASE_SIGNING.md) and the tag is the commit that file names. When it stops there, nothing has
changed. A release's files appear a few minutes after its tag: "could not be read" right after a
release means try again shortly. It needs `ssh-keygen` (OpenSSH 8.1 or newer; on Debian or Ubuntu it
installs `openssh-client`).

After every upgrade:

1. Check that `/health` reports the new version.
2. **Unlock the secret store** (Access -> Secrets). Every restart locks it, and until it is
   unlocked secret pulls answer 503: a workstation repair, a new slot enrolment or a repo-key
   fetch fails with "store locked".

**Which to upgrade first.** The router first, then the workstation (Foundry Client -> Update
now). A release often ships coordinator code that uses router changes from the same release,
so keep the workstation at or below the router's version. The client's automatic update
follows GitHub releases and does not compare with the router: with `client.auto_update` on,
upgrade the router as soon as a release is out, or leave auto update off.

### Rolling back

    bash /opt/foundry-router/app/install/router.sh --upgrade --version <previous X.Y.Z>

`--version` takes any release tag, older ones included. A release before v0.181.365 is not signed:
put `FOUNDRY_ALLOW_UNVERIFIED=1 ` in front of the command to go back to one. Things to know before
going back:

- **config.yaml** stays as the newer router left it. A migration may have changed values and
  stamped a newer `config_version` (see OPERATIONS.md, "Config migrations"); an older router
  leaves a newer file untouched and reads the keys it knows. The pre-migration file is kept as
  `config.yaml.v<N>.bak` next to config.yaml if you need it.
- **The database** keeps the newer router's added tables and columns; older code ignores them.
- **Backups:** restore the `.fbak` made *before* the upgrade if the newer release changed data
  you need back. A backup made after the upgrade is refused by the older router as "newer than
  this router".
- Then unlock the secret store again, and roll the workstation back too if it was upgraded
  (CLIENT_MANAGER.md, "Rolling back an update"). Going back to a release before v0.181.365, the first
  signed one: RELEASE_SIGNING.md, "Going back", says what each machine needs.

## Troubleshooting

| Message | Fix |
|---|---|
| "Docker does not start" | in a Proxmox LXC, set `features: nesting=1,keyctl=1` and restart the LXC |
| "the router did not answer within 3 minutes" | `docker logs foundry-router` |
| "wrong passphrase for this backup" | the BACKUP passphrase (typed when the backup was made), not the secret store's |
| "this backup is from router vX, newer than this router" | `router.sh --upgrade --version X`, then restore |
| the wizard does not open | it opens only on a new router; the **Setup** button in the full UI opens it any time |
| a restore went wrong | the replaced files are in `data/restore/previous/`: stop the router, copy them back, start it |
