# Foundry Client: installer, tray and stack manager

Status: design and phase 1, 2026-10-21.

The client replaces the hand-written workstation scripts (`foundry-stack.ps1`,
`start_kilo_server.ps1`, `start_media_adapter.ps1`, `start_coordinator.ps1`,
`deploy_release.ps1`, `start_rojo.ps1` and the `FoundryStack` / `FoundryRojo` logon tasks).
They become one cross-platform app that anyone can install. Victor chose (2026-10-21):

| Choice | Decision |
|---|---|
| Packaging | Standalone packages: a Windows setup `.exe` and a Linux AppImage, with Python bundled |
| Settings screen | A local web page on 127.0.0.1, opened from the tray, in the Foundry GUI style |
| Managed components | The Kilo server, the coordinator with its upgrade supervisor, and Rojo. The media adapter is not managed: Kilo starts it itself (stdio MCP); the Doctor checks its entry in `kilo.jsonc` |

## Pieces (package `foundry_client/`)

| Module | Job |
|---|---|
| `config.py` | Client settings in `client.toml`: `%APPDATA%\FoundryClient` on Windows, `~/.config/foundry-client` on Linux. Holds the backend URL, state dir, game workspace and one table per component. No secrets: keys stay in environment variables or the OS keyring. |
| `components.py` | One definition per component: its command, working dir, health check, safe-point rule and restart policy. |
| `manager.py` | A supervisor thread per component. It starts, health-checks and restarts with backoff, writes rotating logs, and records state for the UI. Restarts of the Kilo server and the coordinator wait for a safe point (no live session in the coordinator DB) unless forced. |
| `api.py` | Local HTTP API on `127.0.0.1` with a per-install token. Endpoints: status, start/stop/restart per component, settings get/put, log tail, deploy a coordinator release. It also serves the settings page. |
| `static/client.html` | The settings and status page: one card per component (state, uptime, port, last error, controls), settings forms, a log viewer, and links to the Foundry control center and Automation page. |
| `tray.py` | A tray icon (pystray) coloured green, amber or red for the stack's health. The menu opens settings, shows each component's state, restarts the Kilo server at a safe point, restarts everything, opens the control center and logs, and quits. On Linux it uses AppIndicator, and falls back to headless when no tray is available. |
| `autostart.py` | Start at logon. Windows uses a Startup-folder shortcut; Linux uses an XDG autostart `.desktop` file. A `systemd --user` unit covers headless use. |
| `setup_api.py` | The Setup wizard and Components tab behind the page (v0.181.300): enrolment with a one-time code, the component list, install / repair / remove jobs with JSON progress events, the setup job (release clone, venv, game, profile, stack start) and the doctor. |
| `provision/` | `foundry-client provision`: detect / plan / install / verify / uninstall of the workstation's tools from `install/components.toml` (the standard library and `foundry_platform` only), the elevated helper for machine-wide steps (Windows UAC once; Linux pkexec or the exact sudo line). |
| `mcp_relay.py` | The Studio MCP relay (v0.181.344, D58; off by default, `studio.mcp_relay`): on a Windows slot it runs Studio's MCP servers in the Studio account's session for the coordinator's gate and sessions. See "Studio MCP relay" below. |
| `__main__.py` | Entry point `foundry-client`: `run` (manager, API and tray), `run --headless`, `status`, `restart <component>`, `install-autostart` / `remove-autostart`. The same executable also runs `coordinator ...` and `supervisor ...`, so the bundle needs no separate Python. |

## Components

| Component | Command | Health | Restart rule |
|---|---|---|---|
| Kilo server | `kilo serve --port 4096` (path detected or set), cwd = game workspace | `GET /config` on its port, with the Kilo password (tells a closed port, a wrong password and a wedged server apart) | safe point |
| Coordinator | `foundry-client coordinator run --control ...` (bundled) | heartbeat file age | safe point (tick boundary) |
| Upgrade supervisor | `foundry-client supervisor --loop ...` (bundled) | the loop file `<state>/supervisor.loop.json` names a live process | any time |
| Rojo | `rojo serve <project> --port 34872` (path detected or set) | `GET /api/rojo` (session id) | any time. Studio's plugin must be reconnected by hand after a restart; the client notices the new session id and says so. |

Kilo and Rojo are external programs. They are detected or configured, not
bundled.

## Watchdog, requests and checks (workstream W5)

A safe point is a moment when nothing of the coordinator's is working: no session of an active
sprint, no gate runner, and no Lead or repair call in flight. A Lead call counts only while it
can still be a session: its case is open, and the session it names, when it names one, is not
recorded as over (a session with no record counts: it may be at work). A case that closes,
by being resolved, cancelled or superseded, settles its own calls, so none is left "started".

**Which keys a component gets.** A component starts with the environment of the client, less the
Foundry, Kilo and OpenCode keys set there (a name with KEY, TOKEN, PASSWORD or SECRET in it), and
with the secrets it declares under `components.<name>.secrets`. Of the keys set as variables of
the user it also gets:

- Kilo and OpenCode: their own (`KILO_...`, `OPENCODE_...`), those their config files name as
  `{env:NAME}` (the project's, its `.kilo` or `.opencode` folder, the user's, and what `KILO_CONFIG`, `KILO_CONFIG_DIR` and `KILO_CONFIG_CONTENT`, or the same with `OPENCODE_`, point to or hold), and `FOUNDRY_KEY`
  when one of these files has the media adapter;
- the coordinator and the upgrade supervisor: those the coordinator declares, those the project
  profiles name (`key_env`, `password_env` and the like), and `FOUNDRY_COORDINATOR_KEY`,
  `FOUNDRY_TRAINING_KEY`, `KILO_SERVER_PASSWORD` and `OPENCODE_SERVER_PASSWORD`.

No component gets the Owner agent's key. The start line in the component's log is followed by the
names that were not passed on, and the Doctor lists the ones no component gets. When a component
needs one of them: add the name to the component's keys under Settings
and store the value on the Secrets tab. A declared key with no stored value keeps the component from
starting. A config file that names another key counts from the component's next start.

**A coordinator on another release than its checkout.** "Restart client" takes up the
components that run already, so after the checkout moved, the coordinator can still be the
code of before. The coordinator's card says so ("It runs v…; the checkout it starts from
holds v…") with a button that restarts it: at a safe point when the coordinator's safe
restart is on, at once when it is off, and the button says which. The versions come from the
coordinator's heartbeat (one of the last ten minutes, from a process that is alive) and from
the files of the tree a coordinator started now would run: the deploy checkout for an
installed client with its venv; for a source install the deploy checkout when it holds the
packages, else the client's own tree. An installed client with no such venv runs the code it
was built with, and its card says nothing. Nothing
is shown while a restart is pending or the client updates itself. While the heartbeat is
fresh, the coordinator's command line refuses to write from a checkout of another release
unless it is forced.

**Settings.** `client.unhealthy_restart_seconds` (default 300, 0 = never): a component that
stays unhealthy this long is restarted (at a safe point for Kilo and the coordinator).
`client.safe_restart_max_wait_minutes` (default 60): a safe-point restart that has waited this
long raises a warning on the status page; it is never forced. `client.update_check`,
`client.update_repo` (default `Vipast82/foundry-router`), `client.relay_enabled` (take stack
requests from the router, `relay.py`; a save starts or stops the relay at once; the old
`client.relay` key never controlled it and is dropped on load), `workspace.kilo_config` and `workspace.project` for the role-rules
button, `workspace.new_projects` for where projects made in the operator chat go (docs/OTHER_PROJECTS.md).
`PUT /api/settings` merges onto the current settings, so a partial document changes only
what it names.

**Processes started outside the client** are adopted. They can be stopped and restarted by the
pid that owns their port (Kilo, Rojo) or the pid in the coordinator heartbeat. A restart that
could not stop the old process reports `failed: ...` and is not counted.

**One upgrade supervisor.** The supervisor loop writes `<state>/supervisor.loop.json` (pid and
process identity) and removes it when it ends. A client that starts while a loop runs (after
**Restart client**) adopts that loop. A second `--loop` for the same state folder exits at once.
Before v0.181.255 nothing could find a running loop, so every Restart client added one. While
the client's own supervisor runs, it stops any other loop for the same `--state` about once a
minute. A loop is found by its command line and needs psutil. A loop that holds
`supervisor.lock` is in the middle of an upgrade and is left until that upgrade ends. Each stop
is a `supervisor` event on the status page.

**Coordinator safe point.** The coordinator heartbeat carries `checks` (the background check runs:
verify, closeout, track merge gate) and `checks_running` (true while any runs). `checks: []` with
`checks_running: false` is a safe point: a restart then loses no check run. Check processes die
with the coordinator anyway (job object) and finished done_check / binding rows are reused after
it, so a restart outside a safe point only reruns the check that was in flight. `reviews_running`
counts paid review calls in flight; a restart repeats such a call.

**Media adapter.** Removed as a component: it is a stdio MCP server that Kilo spawns itself. An
old `[components.media]` table is dropped from `client.toml` on load (the previous file is kept
as `client.toml.before-migration`). The Doctor checks that `kilo.jsonc` has a `foundry-media`
entry whose script exists and that `FOUNDRY_KEY` reaches Kilo (entry environment, the Kilo
component's secrets, the user environment, which is passed on for this adapter, or the adapter's `foundry-media.json`). When none of
those has it but the entry runs a launcher script that loads the key itself (for example
`config/workstation/start_media_adapter.ps1`, which reads the DPAPI file
`~/.foundry-coordinator/media-credential.xml`), the Doctor runs the launcher's own check mode
(`-Check` for a PowerShell `[switch]$Check`, `--check` otherwise) and trusts its exit code: pass
is ok, fail is red, a timeout or a self-loading launcher with no check mode is a warning. The
launcher's output is never shown and the key is never read. With no key anywhere the row is red.

**Owner agent** (v0.181.383). "Owner agent" on the status page, or `foundry-client owner-agent
[--dry-run] [--remove] [--kilo] [--opencode] [--router URL] [--path /mcp/owner]`, writes an agent called `owner` into
your own Kilo and OpenCode config (three entries, a backup first, the key only as
`{env:FOUNDRY_OWNER_KEY}`), and takes it out again. The command needs no running client.
See docs/OWNER.md.

**Kilo configuration.** "Apply role rules to kilo.jsonc" on the status page (or
`foundry-client apply-kilo-config`) runs `foundry-client coordinator kilo-config <project>
--apply`: the coordinator's generator backs the file up, rewrites only the agent permission
blocks, reads it back and restores the backup on any mismatch. The client also refuses a
`kilo.jsonc` that does not parse. Afterwards Kilo is reloaded with a safe-point restart.

**Requests from other programs.** Drop a JSON file in `<state_dir>/client-requests/`:

```json
{"action": "reload_kilo", "id": "abc", "force": false}
```

Actions: `reload_kilo` (safe-point restart of Kilo), `restart_rojo`, `restart_coordinator`
(safe point), `apply_kilo_config` (`project`, `dry_run`, `reload`). The client moves the file to
`processing/`, writes the answer to `results/<same name>` (`status`: `pending` with the reason
while it waits for a safe point, then `done` or `failed`, plus `message`), and archives the
request in `done/`.

**Router link.** The status page and `GET /api/observation` show whether `client.backend_url`
answers (`/health`, else `/api/version`), its version and whether it is still warming up.
`Manager.observation()` is the secret-free summary the relay sends upstream. The router opens its
port before MCP servers and probes are ready (`/health` reports `warming_up`).

**Updates.** The client looks at the GitHub releases of `client.update_repo` at start and every
`client.update_check_minutes` (default 60; before v0.181.257 a fixed 6 hours).

**Where releases come from (v0.181.361, `release_source.py`).** The client asks the router
(`GET /v1/foundry/release-source`) at each check, at Update now and in Setup. While the answer is
GitHub's default repository, nothing changes. When the router names a copy on the LAN's git server too
(Both, v0.181.363, [INSTALL_GIT_SERVER.md](INSTALL_GIT_SERVER.md) 7c):

- A LAN copy, or another GitHub repository, counts only when the list came over a channel the
  client can trust. Set **Router https address** and **certificate SHA-256** (Settings, Updates:
  `client.router_https`, `client.router_fingerprint`; the router shows the fingerprint under
  Access, Secrets, Transport). Setup and the workstation installers fill both when you enrol with the router's https
  address. Over that pinned address the client's router key goes with the request: the router gives
  the LAN copy's read-only account only to a caller with a key. From plain http such a
  list is ignored and the Updates card says so (also from a router on this same PC).
- The sources are asked in order. One that does not answer is a note, and the next one is used.
  With the LAN copy first, GitHub's newest release still counts when the two name different ones.
  When both answer, the tag must be the same commit on both, else nothing is changed and an alert
  names the two commits. A git server that shows another certificate than the pinned one stops
  the update; it never counts as "did not answer". An automatic update stopped by
  another certificate, by different commits (both an alert at once) or by a source that did not
  answer (an alert after a day) is tried again after 6 hours. A bad signature, or a tag that is
  not on main, is an alert at once and is not tried again by itself. Update now always tries.
- From v0.181.365 on a release must be signed by the release key (docs/RELEASE_SIGNING.md), from GitHub
  too. The LAN copy alone is enough only with that signature. A fork named in `client.update_repo` is not
  signed by it, so the client cannot update from one.
- The last trusted list is kept in `release-sources.json` in the client's settings folder for when
  the router is down. `client.update_repo`, changed by hand in client.toml, wins over the list.

**Updating the stack (v0.181.257, `selfupdate.py`).** The status page's Updates card has
**Update now**, and `client.auto_update` (Settings, Updates; off by default) starts the same
update when the check finds a release newer than the deploy checkout (`workspace.deploy`)
holds. One update:

1. **Checks** the release, changing nothing: it fetches the tags (from every release source, see
   above); the tag must be on
   `origin/main` and name its own release in `foundry_router/__init__.py`; it must be newer
   than what the checkout holds; there must be no modified tracked files; and the checkout
   must hold no file the release would throw away. A file is a local change when its content
   at HEAD appears nowhere in the release's history. A deploy snapshot that copies main's
   files passes; one that kept its own copy of a file is refused, with the file named. The old
   HEAD is kept as `refs/foundry/pre-update/<id>`.
2. **Makes a gap:** every project is paused in safe mode (actor `client-update`), so no new
   sprint session starts. It waits until nothing of the coordinator's is working (the
   client's safe point: sessions, Lead and repair work, the Studio gate runner), no Lead
   upgrade is open and the upgrade supervisor holds no lock.
   `client.update_gap_max_minutes` (default 60) caps the wait. After that the pauses are
   released and the update fails; an automatic one tries again at the next check.
3. **Installs:** an online backup of `coordinator.sqlite` (old ones go with
   `client.clean_update_backups`, off as delivered: [STORAGE.md](STORAGE.md), "Clean-ups"), then
   `git checkout --detach <tag>`. When the release changed `pyproject.toml` or
   `requirements.txt`, it also runs `pip install -e <checkout>[client]` in the venv. A rollback
   installs the old release's requirements again.
4. **Restarts the coordinator** and waits for a heartbeat from the new process naming the
   new release.
5. **Restarts the upgrade supervisor.**
6. **Restarts the client:** it checks that the new code imports and takes this machine's
   settings, then starts a fresh client, which adopts every running component. On Linux under
   the service, the update first gives the unit this release's restart rules, and the client
   ends with exit code 75 so systemd starts the new one. The new client must answer on its own
   page within 90 seconds. If it does not, a small helper ends it, puts the old checkout back
   and starts the old client, which undoes the rest.
7. **Resumes** its own pauses (a pause someone else set is never cleared), once the new client
   runs. Before v0.181.372 the pauses were cleared before the client restarted, so a client
   that did not start could no longer be undone with the database.

If a step from 3 on fails, whatever the reason (a locked file, a database error, a restart that
failed), the update rolls back: the checkout returns to the old HEAD, also when its checkout was
cut off half way (the new release's files no index knows are removed), the database is restored
only if the new build migrated it, the coordinator restarts on the old code, and the pauses are
released. A check that could not reach a release source says nothing about the release and is
tried again later. Kilo, OpenCode, Rojo and Blender are never restarted. The router runs
on its own machine and is not updated by the client. The job is journaled in
`<state_dir>/client-update.json`, and the last ten updates are kept there, with each step's
log. A failed automatic update is not tried again for that release; **Update now** still can.
API: `GET /api/update`, `POST /api/update/apply {tag?}`, `POST /api/update/back {tag}` (see below),
`POST /api/update/cancel` (only while
checking or waiting for the gap).

**Back to the previous release (v0.181.432, `goback.py`).** The Updates card has a button **Back to
v...**. It goes to the release that was installed before the installed one, and only when this client's
own notes say so: the finished update that brought the release checkout's commit names it. It asks
first and says what changes and what stays; nothing starts it by itself. It is the same job as an
update, with the same checks of the release (sources, on main, signature), the same quiet moment,
backup, restarts, watch of the new client and the same way of undoing a half-made change. Besides:

- The older release must be the very commit that was installed here, signed, and v0.181.372 or later
  (an older client cannot finish the job).
- Before anything changes, the older release's own code is unpacked into a temporary folder. There it
  reads a copy of client.toml, copies of the router's project settings as the coordinator keeps them
  (`<state_dir>/config/<project>.json`) and, in place, the project profiles, and says which
  versions of the coordinator's tables it knows. Settings or a profile it does not accept (and the
  installed release does), or tables at a version it does not know, stop the way back. The job says which.
  It is asked again when the quiet moment is there.
- A project setting of the router's pages that the older release does not know stops it also when it was
  switched off again: "off" is stored, and the older release refuses the whole of the project's settings for
  a name it does not know and would run the project without them. On the Automation page press the round arrow
  beside it, which takes it out of the store, and deploy. Up to v0.181.428 the page shows no arrow for a stored
  value that equals the default: change the value, press the arrow that appears, and deploy.
- A Kilo or OpenCode config that still starts a program the older release does not have (the sessions'
  search of v0.181.428) stops it too: the older release would not take the entry out. Once the setting is
  back at its default, the coordinator takes it out within a few minutes.
- A project whose adapter the older release does not have (one that is not a game, before v0.181.432) stops it: that
  release would read its settings and then not start it. Finish or cancel its sprints, merge or stop its tracks, and
  take it out with `remove-project` ([OTHER_PROJECTS.md](OTHER_PROJECTS.md)); its settings file can be put back later.
- Settings it only does not know stay in the file and do nothing meanwhile; the job names them.
- The database stays, with everything done since. The copy from before the update is never put back by
  this job. (A change of the tables that no version number tells is not seen.)
- Afterwards automatic updates leave out the release that was left, and the newest one there is at that
  moment (it is asked for again; the job says when there was no answer). A later release is installed as `client.auto_update` says. **Update now** takes any newer one.
- The router is not touched. Slots follow the workstation before their next gate, as after an update.
- The older files are written over the newer ones first, and only then are the ones it does not have deleted,
  so a power cut in between rarely leaves a client that cannot start. If it does not start after one,
  put the newer release back by hand, in the release checkout:
  `git checkout --force --detach refs/foundry/pre-update/<id>` (the job id is in `<state_dir>/client-update.json`;
  delete `.git/index.lock` first if git names it), then start the client. It undoes or finishes the rest.

When the button is not there, the card says why. The steps below are the way by hand.

**Rolling back an update.** **Update now** only moves forward: with an older
tag answers "not newer", or that the release is older than the first signed one. An update that fails
goes back by itself and needs no signature for it. To go back by hand (slots and the router:
[RELEASE_SIGNING.md](RELEASE_SIGNING.md), "Going back"), turn `client.auto_update` off first, then:

0. Set project settings the older release does not know back to their default on the Automation page (the
   round arrow; switching them off is not enough. No arrow there: change the value first, then it appears) and deploy. From v0.181.428 to an older one these are
   `automation.session_search` and `automation.memory_choice`. Else the older release starts
   those projects without any setting from the router, until such a revision is deployed.
   A project that is not a game does not run before v0.181.432: take it out first (`remove-project`).
1. Pause the projects (control center) and wait until no session is working.
2. Stop the coordinator through the client (`POST /api/components/coordinator/stop` on the
   client API, or its settings page). Never run
   `git checkout` in the deploy checkout while it runs.
3. In the deploy checkout: `git checkout --detach refs/foundry/pre-update/<id>` (the job id is
   in `<state_dir>/client-update.json`) or `git checkout --detach v<previous>`.
4. Only if the newer build migrated the database: copy
   `<state_dir>/update_backups/<id>/coordinator.sqlite` back over the live one.
5. Restart the client (it adopts what still runs and starts the coordinator on the old code),
   then resume the projects.

Upgrade order: the router first, then the workstation (INSTALL_ROUTER.md, section 5).

**Linux.** `foundry-client install-service` writes `~/.config/systemd/user/foundry-client.service`
(`run --headless`) and enables it; run `loginctl enable-linger $USER` once to start it at boot.
The unit restarts the client when it fails (`Restart=on-failure`) and when it ends with code 75
(`RestartForceExitStatus=75`), which is how **Restart client** and an update start the new client
under the service (v0.181.372). An
update gives a unit written by an older release these lines and keeps its other lines.
Inside an AppImage, start-at-logon uses the AppImage file (`$APPIMAGE`), not the temporary
mount path.

## Packaging (phase 2)

- **Windows:** PyInstaller one-dir build, then an Inno Setup installer `FoundryClientSetup-<ver>.exe`.
  It adds a Start menu entry, an optional start-at-logon, and an uninstaller. Its last page
  starts the client with the **Setup wizard** (`FoundryClient run --setup`).
- **Linux:** PyInstaller one-dir build, then `appimagetool` (release 1.9.1, checked against its
  published SHA-256) to build `FoundryClient-<ver>-x86_64.AppImage`. It ships a `.desktop` file
  and an icon; its first run opens the Setup wizard.
- The bundle carries `install/components.toml` and `install/pins.env` (the provisioner's list).
- **CI:** a GitHub Actions workflow builds both on a `v*` tag (windows-latest and ubuntu-22.04),
  smoke-runs `foundry-client provision --check-pins` and `provision --plan --dry-run` on each
  bundle, and attaches them to the release with `SHA256SUMS` (the self-replacing installers'
  checksums: `install/workstation.sh`, `install/workstation.ps1`, `install/pins.env`,
  `install/components.toml`, `contrib/studio-slot/proxmox/setup-host.sh`).

### An installed client is a manager (B1, v0.181.300)

A PyInstaller build cannot run a newer release's code from its own bundle. So whenever the
release checkout (`workspace.deploy`) has a Python environment, the coordinator, the upgrade
supervisor and the kilo.jsonc generator run **that checkout's** code from it
(`<venv>/python -m foundry_client ...`, working folder = the checkout), and **Update now** moves
them. The venv is `workspace.venv` (Settings → Workspace), else `<root>/venv` beside the checkout
(the workstation layout), else the checkout's own `.venv` / `venv`. Without one, Update now
refuses and says to run Setup (or the workstation installer) once. Heartbeats report the
checkout's version (`client_version`, what Fleet compares) and the tray app's own as
`manager_version`; the router keeps both. A source install (`pip install -e`) runs its own
Python as before. On Linux, PyInstaller's `LD_LIBRARY_PATH` (the bundle's libraries) is not
passed on: the venv's Python, Kilo, OpenCode, git and npm get the original back
(`LD_LIBRARY_PATH_ORIG`).

## Using it

### Install

- **Windows:** run `FoundryClientSetup-<ver>.exe` from the GitHub release. It installs per user
  and needs no admin rights. "Start Foundry Client when I sign in" is an optional tick box.
- **Linux:** download `FoundryClient-<ver>-x86_64.AppImage`, make it executable with `chmod +x`,
  then run it.
- **From source:** `pip install -e ".[client]"`, then `foundry-client run`.

### First run

The first run starts nothing and opens the **Setup** tab: the workstation's GUI installer
(router + one-time code, components, live progress, doctor; docs/INSTALL_WORKSTATION.md). The
**Components** tab installs, repairs or removes one tool at a time later. Setup's routes are
`/api/setup*` and `/api/provision/*` (`foundry_client/setup_api.py`, the client token like every
`/api` route); the tools come from `foundry_client/provision/` (`foundry-client provision`).
On a PC that already runs Foundry, Setup says what runs there and ticks nothing; the server asks for
a clear "set up anyway" (409 without it). What the rows mean, and why a tool in use is not changed:
docs/INSTALL_WORKSTATION.md, "What a row says". What is read for it stands in `provision/here.py`.
Remove takes away only what Foundry installed (its install record), and **Remove anyway** is
there for a tool that was on the PC before. `setup/enrolment.json` keeps no key, no deploy key and
no Studio slot code: only the slot's name.

By hand instead of Setup:

1. Set the Foundry router URL, the game folder, the coordinator profiles folder and, optionally,
   the release checkout for the upgrade supervisor.
2. Choose which components to run.
3. On the Secrets tab, enter the Kilo server password and the coordinator key. On Windows you can
   instead click **Import from the old PowerShell launcher files**, which reads the DPAPI files
   the old scripts saved.
4. Save. The components you switched on start in order: Kilo, then the coordinator, then the
   supervisor (an enabled, stopped component one of them waits for starts with it). Since
   v0.181.350 a save starts nothing that was enabled already: one stopped by hand, or after
   `foundry-client run --no-start`, stays stopped, and the save's note names it (start it on
   Status).

### Tray

- **Icon colour:** green when everything runs, amber while something starts or waits for a safe
  point, red when something failed, grey when nothing is enabled.
- **Menu:**
  - open settings;
  - each component's state;
  - restart the Kilo server or the coordinator at a safe point;
  - restart everything now;
  - open the Foundry control center or the Automation page;
  - open the logs folder;
  - start at logon;
  - quit, which stops the stack.

### Commands

`foundry-client status`, `foundry-client restart kilo [--force] [--wait]`,
`foundry-client install-autostart`, `foundry-client import-legacy-secrets`,
`foundry-client doctor`, `foundry-client apply-kilo-config [--dry-run]`,
`foundry-client install-service` / `remove-service` (Linux `systemd --user`).

### Start at boot (Windows)

`install-autostart` (or `--at-logon`) writes the Startup-folder entry: the stack starts when
you sign in. `install-autostart --at-boot [--user DOMAIN\name]` instead creates the Task
Scheduler task `FoundryClient-Boot`: at startup (1 min delay), whether or not anyone is signed
in, it runs `pythonw -m foundry_client run --headless` in the checkout it was installed from
(run it from the deploy checkout). It runs as you, without the 72 h run limit, at normal
priority, restarting on failure. `schtasks /RP *` makes **Windows** ask for your password
once in the console; Foundry never takes or stores it. If schtasks answers "Access is denied",
run it from a terminal started with *Run as administrator*. The sign-in entry is removed (a
second start would only open the settings page). `remove-autostart` removes both;
`status` and `doctor` say which mode is installed (boot, logon, boot+logon, off). A task
that runs without a sign-in has no desktop: no tray icon, and Studio windows it opens are
not visible.

### Migrating this workstation

1. Run `foundry-stack.ps1 stop -All` and `foundry-stack.ps1 remove-autostart`, and disable the
   `FoundryRojo` task.
2. Install the client and import the secrets.
3. Enable the components.

Components that are already running are adopted, not started twice.

## Router relay (`relay.py`, v0.134.0)

The client reports the stack to the router and carries out the stack actions the operator chat
files there, so "restart Kilo" works from the Automation page even when the coordinator is down.

- **Heartbeat** every 15 s: `POST /v1/foundry/telemetry/heartbeat` with source kind `client`,
  feature `stack_control` and each component's state. The router shows the stack in the chat's
  context and alerts when the client goes silent.
- **Claim** every 3 s: `POST /v1/foundry/control/claim {source_kind: "client"}` returns the
  pending `client_restart {component, force}` and `client_reload_kilo_config` actions. The
  client applies them through its own manager (safe-point restarts stay safe-point restarts)
  and reports `applied` / `rejected` / `failed` with the resulting state. The router never
  reaches into the workstation and never sees the client's local API token.

### Router key for the relay

1. In Foundry, Access → Clients & keys, make a key with the **operator** scope (the same
   preset the control-center sign-in uses). The relay only ever heart-beats as a client and
   claims `client_*` actions with it; the router refuses anything else from an operator key on
   these routes.
2. On the workstation, open the client's Settings page → Secrets and store it as
   **FOUNDRY_CLIENT_KEY** (the keyring name `client.router_key` points at; change that setting
   to use another name). Headless: `FOUNDRY_CLIENT_SECRET_FOUNDRY_CLIENT_KEY=<key>` in the
   environment.
3. Restart the client. Without a key the client logs "relay: no router key" and runs without
   the relay; with the coordinator's `orchestration` key present it falls back to that.
4. `client.relay_enabled = false` in `client.toml` turns the relay off.

## When the router is down (`router_watch.py`, v0.181.407)

A router that is down cannot say so. The client asks it every 30 seconds; after
`router_down.minutes` (10) without an answer, and one more question, it tells you, once, and
again when the router is back. Time the PC slept does not count, and a restarted client tells
nothing twice. On a slot (`lane.enabled`) it stays silent: the workstation does it.

The message goes to the first of these that takes it:

1. **The router's ntfy.** The router hands its address and a token that can only write there
   to the client with a heartbeat, so the relay above must be on. Nothing to set.
2. **E-mail** (`router_down.mail`, off by default). Type the mail settings on Settings, "Router
   down", and the password on Secrets as **ROUTER_DOWN_MAIL_PASSWORD**. It is kept only in the
   system's own credential store; where secrets are kept in a file, e-mail is not offered.
3. **A notification on this PC**, once, while ntfy and e-mail are tried again.

"Send a test" on the same page tries each. When the PC is off as well, nobody notices.

## Claude Code's sessions as training data (`claude_sessions.py`, v0.181.435)

Settings, "Claude Code sessions", off by default. Every `claude_sessions.every_hours` (6) a
process of its own at low priority reads the session files nothing was written to for
`quiet_hours` (24), for about `minutes` (10) or `mb` (300), and sends them to the router with the
stored key named in `key`. The files are only read. Each step that did something, or was refused,
is one line in the events, and so is what stayed on this PC because it could not be cleaned or
read. When this PC's stored secrets cannot be read, nothing is sent. The secrets the client
keeps are blanked by their value, others where their form gives them away. Switching it off ends a running step. What is sent and kept:
docs/TRAINING_DATA.md.

## Studio MCP relay (`mcp_relay.py`, v0.181.344)

On a Windows slot the coordinator's commands arrive over ssh with no desktop (as the admin
account for upkeep; v0.181.347, D60: as the non-admin lanes account for the gate and the lanes),
while Studio runs in another account's desktop session (D59). So the client, which runs
in Studio's session, starts Studio's MCP servers and passes their input and output through a
socket on 127.0.0.1 (D58).

- **Settings** (page section "Studio MCP relay (a Windows slot)"): `studio.mcp_relay` (off by
  default), `studio.mcp_relay_port` (0 = a free port), `studio.mcp_relay_file` (empty = the
  slot's `C:/Foundry/studio-slot/relay/mcp-relay.json` on Windows, where the gate and the
  wrappers look; `~/.config/foundry-client/mcp-relay.json` elsewhere). Saving switches the relay
  on, off or to the new port or file at once. A relay that cannot start (a port in use, a file
  that cannot be written) is named in the save's answer and in `GET /api/status` (`mcp_relay`),
  and is tried again every 30 s while the setting is on.
- **The relay file** holds the port and a fresh token, written at each start and removed on a
  clean stop. Whoever can read it can use Studio's MCP servers. The client writes it in a
  folder of its own that it makes private first (on Windows: only its own account,
  administrators and SYSTEM, no inherited permissions; on Linux mode 700), gives the file the
  same permissions, then moves it into place; a file it cannot make private is not written
  and the relay does not start. Whoever can write the folder can still remove or replace the file, so
  on a slot the folder itself is to be writable only by the Studio account and administrators
  (the slot installer does that in the next release).
- **The tools it lets through** (v0.181.352, D64): one list for every session (`TOOLS` in
  `mcp_relay.py`, a code constant, each tool's reason written beside it): the gate's tools and the
  lanes'. A `tools/call` of any other tool is answered by the relay as an error
  (`isError`, "not allowed on this slot") and never reaches the server; a `tools/list` answer
  shows only the listed tools, and the `initialize` answer offers only tools and logging and names
  the list. Only `initialize`, `ping`, `tools/list`, `tools/call`, `logging/setLevel`,
  notifications and answers to the server's own requests pass; `resources/list`,
  `resources/templates/list` and `prompts/list` get empty lists from the relay; any other method
  gets "method not allowed" (-32601). The session is read line by line (MCP over stdio); the
  relay forwards what it parsed (never the raw line) and drops a line that is not strict JSON
  (duplicate keys, NaN, nesting too deep), a batch, or an id that is not a string or a safe
  integer. An argument naming a file must be a plain drive path inside the slot's game copy
  (`C:/Foundry/studio-slot/work/<SLOT_GAME>`), checked as text first, then with no link on the way;
  no listed tool takes one. A message over 16 MiB from the caller or 96 MiB from the server ends
  the session (logged). At most 5 refusals a session are logged; all are counted:
  `GET /api/status` (`mcp_relay.tools_refused`, `refused_tools`) and the relay's `ping`
  (`foundry-slot status` prints them as `relay-tools: ...` for the coordinator).
  `connect --profile lane` asks for the lanes' tighter list (context only, not a security line:
  the gate and the lanes share the lanes account).
- **The connector**: `python -m foundry_client.mcp_relay connect official|community [--file F] [--profile lane]`
  (the standard library and `foundry_platform` only). It sends one line naming the server and the token, then passes bytes
  both ways. It exits 2 when there is no relay file, the relay does not answer, or it is refused.
  `FOUNDRY_MCP_RELAY_FILE` names another file.
- **Commands are fixed**: `official` is Studio's own `%LOCALAPPDATA%\Roblox\mcp.bat` of the
  account running the client; `community` is the pinned `@chrrxs/robloxstudio-mcp`. A caller
  names only which one. At most 8 sessions at once, and at most 16 connections still sending
  their first line, which has 10 seconds in all. When the caller's side closes, the server gets
  end of input and 5 seconds to exit, then its whole process tree is ended (also a child that
  outlived it); on Windows the
  tree is held in a job object, so it also ends when the client exits or is killed. A server
  that exits closes the socket; its exit code and the end of its error output go to the
  client's events.
- **The Studio reopen** (v0.181.345, D49 W2): `python -m foundry_client.mcp_relay reopen
  [--slot-env F] [--task T]`, the Windows slot's `studio-reopen`, sends one request with the
  place from the slot's router settings (`~/.config/foundry-slot/slot.env`: STUDIO_OPEN,
  ROJO_NEVER_PLACE_IDS). The client runs its own Studio reopen (Studio auto-reopen above),
  forced: when Studio asks to save it is ended (`taskkill /T /F`), its auto-recovery copies
  are removed, and a reopen already done never answers it (a forced reopen still running for
  the same place does; while another reopen runs it is refused, saying which). The request's
  never-open places add to the client's own `never_place_ids`, never replace them. It
  answers one line when the job has ended (at most 25 minutes, a Studio update included); exit
  0 Studio is back, 1 it was not (the line says why), 2 refused or no relay. At most 2 requests
  run at once; one whose caller has gone stops waiting (the reopen goes on). Only place ids are taken from the request; the client's own settings apply
  otherwise (auto_reopen must be on).
- **The reader** (`studio.mcp_relay_reader`, v0.181.345): one more account, by SID, that may
  read the relay file. A Windows slot's installer sets the lanes account (v0.181.347, D60; the
  admin account before), which runs the gate's checkout and the lanes' Kilo, which starts the
  connector itself.
- **`foundry-client start <component>` / `stop <component>`** (v0.181.345): start or stop one
  component until the client restarts (a Windows slot's checkout stops Rojo for a game that
  pushes its scripts).
- **The ping** (v0.181.346, D49 W3): `python -m foundry_client.mcp_relay ping` asks the client
  whether it runs its relay; the answer names its release (a client older than v0.181.346
  refuses the request, which counts as running). A ping is never refused for running reopens.
  Exit 0 it answered, 2 no relay, refused or no answer. The Windows slot's `foundry-slot doctor`
  asks it first.
- **The Luau probe** (v0.181.346): `python -m foundry_client.mcp_relay luau --code C [--server
  community|official] [--wait-ms N] [--timeout S]` opens one relay session to a Studio MCP
  server, initializes it, waits N ms for Studio's plugin (default 8000), calls `execute_luau`
  and prints the answer's text. Exit 0 Studio answered, 1 it did not or answered an error, 2 no
  relay or refused. The doctor reads the open place, HTTP and the Roblox account with it.
- **`foundry-client set-rojo-project <path>`** (v0.181.346): the folder (or project file) the
  client's Rojo serves (`components.rojo.project`), through the running client (its settings
  follow at once) or, only when nothing listens on its port, in the settings file (only that key;
  the file's other settings are left as they are). A client that is slow or refuses the caller
  is an error. Rojo serves it from its next (re)start. Through the running client it is a
  settings save. Since v0.181.350 a save starts only a component it switches on (enabled from
  false to true); a stopped component that was enabled already stays stopped, also Rojo after
  a reseed and Kilo or OpenCode stopped by hand. A Windows slot's reseed to another game
  points Rojo at that game's copy: v0.181.347 (D60) there Rojo is the lanes account's client's,
  and the next checkout (run as that account, the slot marked moved) points it at the new game;
  the reseed, run as the admin account, never reaches that client.

## Troubleshooting

The install guide on the router's Client tab and the operator chat's install help render
this section (and Install / First run / Router key / Tray / Commands / Migrating above)
straight from this file — fix it here, not there.

- **The client does not appear on the router's Client tab (no heartbeat).** The relay
  needs a router key with the **operator** scope (Foundry → Access → Clients & keys) stored
  as **FOUNDRY_CLIENT_KEY** on the client's Settings → Secrets page (headless:
  `FOUNDRY_CLIENT_SECRET_FOUNDRY_CLIENT_KEY=<key>` in the environment). Without one the
  client logs `relay: no router key` and runs without the relay. Also check that
  `client.backend_url` points at the router (the status page shows whether it answers) and
  that `client.relay_enabled` is not `false` in `client.toml`. Restart the client after
  adding the key; it heart-beats every 15 s, and the router marks it silent when heartbeats
  stop for longer than the source expiry window.
- **A key that heart-beats but is refused.** The relay only ever heart-beats as source kind
  `client` and claims `client_*` actions; a key with the wrong scope is refused on these
  routes. Make the key from the operator preset, not inference.
- **A restart that never happens.** Kilo server and coordinator restarts wait for a safe
  point (no live session in the coordinator DB). After
  `client.safe_restart_max_wait_minutes` (default 60) the status page shows a warning; the
  restart is never forced on its own. Force one deliberately with
  `foundry-client restart kilo --force` or the tray's "restart everything now".
- **Where logs live.** Each component writes a rotating log to
  `<client.state_dir>/client-logs/<component>.log` (state_dir defaults to
  `~/.foundry-coordinator`); the tray menu's "open the logs folder" opens it. The client's
  own settings live in `client.toml`: `%APPDATA%\FoundryClient` on Windows,
  `~/.config/foundry-client` on Linux.
- **Rojo restarted but Studio stopped syncing.** Studio's Rojo plugin must be reconnected
  by hand after a Rojo restart; the client notices the new session id and says so on the
  status page.
- **Version mismatch.** The router's Client tab flags a client older or newer than the
  router. Update with the Updates card's **Update now** (a source checkout), or by installing
  the release that matches the router (an installed build; the tab links it). The client
  also shows its own update banner when a newer release exists.

## Services and MCP probing (Team Lead piece 5)

A sprint declares what it needs (`studio`, `blender`, `audio`, `images`, `gpu`, `backend`; a
`## Needs` block in its plan, or the track analysis). Before it starts, the coordinator checks the
services those needs map to and, when one is down, the sprint waits ("waiting for rojo", retried
with a 30 s .. 10 min backoff, no attempt used). The map lives in `foundry_automation/service_map.py`:

| Need | Services | Provided by |
|---|---|---|
| `studio` | `rojo`, `robloxstudio-mcp`, `kilo` | client components (Rojo, Kilo); the MCP is spawned by Kilo |
| `blender` | `blender-mcp` | external; the add-on socket (default 9876) must be connected in Blender |
| `audio` | `Media_Gen` (music, BGM, SFX, speech, dialogue; replaced acestep-music, stable-audio, kokoro-tts and chatterbox-tts on 2026-10-27) | external (TrueNAS `http://192.168.0.206:8190/mcp`) |
| `images` | `Media_Gen` or `foundry-media` (the ChatGPT image adapter; either one; the local comfy-mcp was replaced by Media_Gen) | external; a sprint that needs 2D assets first asks the operator (`[automation] media_gen_images`, default `ask`: they come from ChatGPT for now) |
| `gpu` | `local-model` (the router's backend `/health`) | backend |
| `backend` | `router` | backend |

**MCP probing.** Every heartbeat (cached 30 s) carries `mcp` (the servers in the workstation's
`kilo.jsonc` merged over the global `~/.config/kilo/kilo.jsonc`) and `services` (the registry as
this client sees it). The probe is cheap and is not an MCP handshake: a local command's binary or
script exists (looking through `cmd /c` and `powershell -File`), a remote URL's host and port
accept a connection, Blender's socket port is open. A stub like `{"enabled": false}` is resolved
against the global config; a server defined nowhere reports `unknown`, which never blocks a
sprint. `GET /api/mcp` on the client's local API shows the same data.

**Optional managed components**, off by default and with no program set: `blender`,
`acestep-music`, `stable-audio`, `kokoro-tts`, `chatterbox-tts` (`path`, `args`, `cwd`, `env`,
`port`). Use them only for programs that run on this workstation. The four audio components
are legacy (Media_Gen on TrueNAS replaced those servers and is probed, not managed).

**Media_Gen per sprint.** A coordinator session sees only the Media_Gen tools its sprint
needs: the audio family (`generate_music`, `generate_bgm`, `generate_sfx`,
`generate_speech`, `generate_dialogue`, `register_voice`, `list_voices`) and the job tools
for `audio`; the image family only after the operator chose Media_Gen for a sprint's 2D
assets; video tools and the personal-only `generate_song_personal` never. Reviewers get
none. Tracks switch the Media_Gen server on in their `kilo.jsonc` for `audio` or `images`. Blender has no health check (its socket opens only after
"Connect" in its side panel), so a started Blender is never restarted as unhealthy.

**Verbs.** `client_restart` accepts these component names; `client_service_enable {component,
enabled}` saves the setting and starts or stops the component (refused when enabling without a
program path); a coordinator file request `start_service` (`detail.component`) starts a stopped
enabled component or restarts an unhealthy one, and never switches a disabled one on.

## Phases

1. `foundry_client` running from source on this workstation, replacing `foundry-stack.ps1`.
2. Packages and CI.
3. Foundry GUI integration (v0.134.0): the client heart-beats to the router and claims stack
   actions; the operator chat's `restart_kilo`, `restart_coordinator`, `restart_rojo` and
   `reload_kilo_config` reach it directly, not through the coordinator.
