# Installing a workstation (Windows and Linux)

The **workstation** runs the coordinator, the Kilo server (or OpenCode's), the game checkout,
Blender for asset sprints, and the Foundry Client that starts and watches them. This guide puts
one on a Windows PC, a Linux desktop, a Linux server or a Proxmox LXC, and covers moving the work
over from the old workstation, and back. The Linux design and its decisions are in
[plans/LINUX_WORKSTATION_PLAN.md](plans/LINUX_WORKSTATION_PLAN.md).

Only one workstation runs a game's sprints at a time. A new one starts on **standby** while
another one holds the game, so installing never takes the work away from your current PC.
You move it with **Make active** (below) when you are ready.

There are two ways in, and they do the same steps from the same list of tools
(`install/components.toml`):

| | Windows | Linux desktop | Linux server / LXC (no desktop) |
|---|---|---|---|
| **GUI** (Setup wizard) | `FoundryClientSetup-<ver>.exe` | `FoundryClient-<ver>-x86_64.AppImage` | - |
| **Terminal** | `install/workstation.ps1` | `install/workstation.sh` | `install/workstation.sh` |

## The GUI installer (Setup wizard, v0.181.300)

1. Do **Before you start** below (the router side: clone settings, Add a workstation, the code).
2. Get the package from the router's GitHub release (the same version as the router):
   - **Windows:** run `FoundryClientSetup-<ver>.exe`. It installs per user (no administrator
     rights) and its last page, **Start Foundry Client and open Setup**, is ticked.
   - **Linux desktop:** `chmod +x FoundryClient-<ver>-x86_64.AppImage`, then run it. The first run
     opens Setup by itself.

   Later, Setup is the **Setup** tab of the client page (tray → Open settings), or
   `FoundryClient run --setup`.
3. **Step 1, Router:** the router address (e.g. `http://192.168.0.10:11435`), the one-time code,
   and the folder for Foundry's files (Windows `C:\Foundry`; Linux `~/foundry` for a desktop
   user). Write `http://` or `https://` with it; a DNS name alone counts as `https://`. Your DNS name with a trusted certificate (`https://foundry.example.com`) asks nothing
   more. The router's own `https://<router>:11436` first shows its certificate's fingerprint: check
   it against Access → Secrets → Transport on the router, then press Enrol again. If your DNS name
   shows one, stop: something is wrong there. The keys go straight into
   the client's secret store (Windows Credential Manager, the Linux keyring, or a mode-600 file);
   the page never shows them.
4. **Step 2, Components:** a list of every tool with what is installed on this PC and at which
   version. What Foundry needs is ticked: **Kilo** or **OpenCode** as the project uses (both when
   the router does not say), Rojo ticked but optional. Untick what you do not want. Items marked
   **administrator** are installed for every user of the PC.
5. **Step 3, Install:** live progress per step. Windows asks **once** for administrator rights
   (a short elevated helper that does only the machine-wide steps: Node, PowerShell 7, Git and
   Python if missing); a Linux desktop asks for your password through pkexec for its machine-wide
   steps. Everything per-user (Kilo, OpenCode, the Studio MCP server and plugin, rokit and the
   game's tools, Blender on Windows) runs as you. After the tools: Foundry at the router's version
   in `<folder>/app`, its Python environment `<folder>/venv` (an installed client runs the
   coordinator from it, so **Update now** moves it), the game clone, `project.toml` and
   `kilo.jsonc`, then the stack starts. **Stop after this step** stops cleanly between steps;
   running Setup again picks up where it stopped (what is in place is kept).
6. **Step 4, Check:** this PC's platform checks and anything still missing, with a link where it
   is something you install yourself (Roblox Studio).

### The Components tab

The same list any time, with **Install**, **Repair** (install again even if it looks fine) and
**Remove** per tool, and the same live progress.

Remove only takes away what Foundry itself installed. Every install or repair the provisioner
makes is recorded, with the version that was there before it, in `installed.json`:

- Windows: `%ProgramData%\Foundry\provision` (machine-wide tools) and
  `%LOCALAPPDATA%\Foundry\provision` (per-user tools).
- Linux: `/var/lib/foundry/provision` and `~/.local/state/foundry/provision`.

A tool marked **by Foundry** has a Remove button. A tool that was on the PC before has
**Remove anyway** instead: it asks first, and other programs may use it. A tool Foundry only
updated stays too, unless you press Remove anyway. Some things are never removed, forced or not:

- Git and Python on Windows;
- system packages (apt);
- any path a dpkg or rpm package owns (a repair never empties it either);
- Roblox Studio;
- the game's own tools (rokit.toml).

### What a row says (v0.181.435)

A check only looks: it installs, downloads and starts nothing, and it never runs `npx`.
`foundry-client provision` without options says the same as the page.

| State | Meaning |
|---|---|
| installed | there, and good for this release; a small note when the version is not the tested one |
| other version | there, but older than this release was tested with, or another line of it |
| there, version not known | there, but its version cannot be told; Foundry leaves it alone |
| two copies | two Studio plugins that do the same: the row says which one to delete |
| could not check | it did not answer, or a file could not be read: neither "fine" nor "missing" |
| not installed | found in none of the places |

- **Where it looks:** the PATH, the place the client's settings name (`components.<tool>.path`),
  Foundry's own folder and the usual folder of the tool's own installer, for example
  `C:\Program Files\Blender Foundation\Blender 4.5`.
  A path in the settings decides: when that program is the wrong one, change the path first.
- **Node.js:** 22 or newer is good, with npm (Kilo, OpenCode and the Studio MCP server need it). A
  fresh install takes the pinned 22; a newer Node stays.
- **Blender:** any 4.5 is good.
- **Kilo and OpenCode:** updating Foundry does not update them. The row shows the installed and the
  tested version, and **Update** is pressed by a person. Kilo may change its database when it is
  updated: stop it and copy `kilo.db` first. Foundry makes no copy of it.
- **A tool in use:** while the coordinator, the Kilo server or the OpenCode server runs on this
  PC, a tool that is here is not updated or removed. Stop them on the Status page first. The page,
  the command, its administrator helper and the Linux installer ask the same place. When it cannot be
  told what runs (the client's settings cannot be read, or a program is in the state "error"), they
  refuse too, and say why. On a new PC nothing runs yet, so nothing is refused.
  An installer that runs again on a working PC does not stop Foundry. Its last words name each tool that
  stayed as it was. To change them on Linux: stop the service with the command those last words show,
  then the installer with `--repair`, which starts the service again. On Windows: **Stop** on the Status
  page, the installer with `-Repair`, then **Start**. Uninstalling Foundry ends before anything is deleted
  when a tool is still in use, unless you choose to keep the tools.
- **Studio MCP server:** the row shows the version that is really started, and by whom: the
  coordinator, and Kilo and OpenCode as their settings files say (only this version is taken from
  those files). `npx -y <package>@<version>` counts, no installed package is needed. The plugin is
  compared with that version. Server and plugin of different versions refuse each other. What
  another program, such as Claude Code, starts is not read. An installer's own run always installs
  the server. When it is not known which version is started, no plugin is judged or copied. An update of
  the server replaces the plugin that is there in the same run; when one of them cannot be changed,
  neither is. An installer's run does the same with a plugin under the server's file name that Foundry did
  not put there, and says so in a line. On Linux the server is changed by the step that runs as root, which
  does not see your plugins folder: when your own step then cannot change the plugin, the run's last words
  name it.
- **Roblox Studio open:** it takes a changed plugin only when it starts. The question before the change says
  that it must be closed and opened again. Foundry looks only whether Studio runs, and never closes it.
- **Rojo Studio plugin:** `Rojo.rbxm` and `RojoManagedPlugin.rbxm` (the name Rojo itself uses) both
  count. Repair writes over the one that is there, so there is never a second one. Remove takes away
  only the file Foundry put there itself (its name and content are in the install record). A plugin from
  Roblox's Creator Store is not in that folder and is not seen.
- **luau-lsp** is optional. Without it there is no type check of the game's Luau.

On a PC that already runs Foundry (a coordinator has worked there), the Setup page says so first,
with the version, the folder and the projects. **Set up anyway** in the same folder does that setup
again; with another folder it makes a second copy that this client's settings do not use, and nothing
is ticked. A setup that failed in one tool comes back with its failed steps; the same button goes on.

### Components

| Component | Windows | Linux | Pin |
|---|---|---|---|
| Git | winget `Git.Git` 2.56.1.2 (admin) | apt | `GIT_WINDOWS_VERSION` |
| Python 3.12 | winget `Python.Python.3.12` 3.12.10 (admin) | apt python3 (3.11+) | `PYTHON_WINDOWS_VERSION` |
| Node.js 22 or newer | winget `OpenJS.NodeJS.22` 22.21.0 (admin) | nodejs.org tarball, SHA-256 (root) | `NODE_VERSION`, `NODE_SHA256` |
| PowerShell 7 | winget `Microsoft.PowerShell` 7.6.9.0 (admin) | GitHub tarball, SHA-256 (root) | `PWSH_VERSION`, `PWSH_SHA256` |
| Kilo CLI / OpenCode CLI | npm, registry integrity checked (per user) | npm (root) | `KILO_*`, `OPENCODE_*` |
| Studio MCP server | npm `@chrrxs/robloxstudio-mcp` 3.6.0, integrity (every robloxstudio-mcp on one Studio must be this version: HTTP 426 otherwise) | same | `MCP_VERSION`, `MCP_INTEGRITY` |
| Studio MCP plugin | copied from the server package into `%LOCALAPPDATA%\Roblox\Plugins` | into Vinegar's Studio prefix (after Studio ran once) | with the server |
| luau-lsp | GitHub zip, SHA-256, `%LOCALAPPDATA%\Foundry\tools` | `/usr/local/bin` | `LUAU_LSP_*` |
| Roblox Studio | detected only: install it from create.roblox.com | detected in Vinegar's prefix: vinegarhq.org | - |
| rokit | GitHub zip, SHA-256, `rokit self-install` (per user) | `/usr/local/bin` | `ROKIT_*` |
| Rojo, selene, StyLua | `rokit install` in the game (its `rokit.toml`) | same | the game's rokit.toml |
| Rojo Studio plugin | `Rojo.rbxm` from the rojo release, SHA-256 (over the one that is there) | Vinegar prefix | `ROJO_VERSION`, `ROJO_PLUGIN_SHA256` |
| Blender 4.5 LTS | download.blender.org zip, SHA-256, tools folder | tarball, SHA-256, `/opt/blender` | `BLENDER_*` |

`install/pins.env` holds every pin; `foundry-client provision --check-pins` (and
`tests/test_components_manifest.py`) checks the manifest against it. A value that cannot be
verified is written `"unpinned"` and installs with a warning; none is today.

### From a terminal: `foundry-client provision`

```text
foundry-client provision                          what is installed (detect only)
foundry-client provision --plan --dry-run         what an install would do, nothing runs
foundry-client provision --apply --components default,-blender,+rojo
foundry-client provision --apply --repair --components kilo
foundry-client provision --uninstall --components blender
foundry-client provision --uninstall --components node --force-remove node   (one Foundry did not install)
foundry-client provision --apply --json           one JSON progress event per line
```

`--enrollment FILE` takes Kilo / OpenCode from an enrolment answer; `--game DIR` lets the game's
rokit.toml tools install. On Linux without a desktop the machine-wide steps print the exact
`sudo foundry-client provision ...` line to run, or run the whole command as root.

An uninstall runs the per-user steps first (Kilo and the other npm tools leave while Node is
still there), then the machine-wide ones. The elevated helper's plan folder is yours (0700). Its
events file (0600) is opened without following links. On Linux an AppImage helper unpacks itself
into a fresh folder of root's, never a fixed /tmp path.

### Removing Foundry from a PC

- **Windows:** `powershell -ExecutionPolicy Bypass -File workstation.ps1 -Uninstall -State keep|delete -Game keep|delete`
  (quit the client first), then Settings → Apps → Foundry Client → Uninstall for the app itself.
- **Linux:** `bash workstation.sh --uninstall --keep-state|--delete-state --keep-game|--delete-game`.

Both scripts:

- need the two choices spelled out (nothing is assumed);
- refuse a root that is empty, a drive or filesystem root, a system folder or a home folder;
- refuse a root without `config\` or `app\.git` in it (not a Foundry root);
- list every folder they will delete before the typed confirmation (`-Yes` / `--yes` skips the
  confirmation).

Then they stop the client and remove the tools Foundry installed. As above, Git, Python, anything
that was there before and system packages stay. Next they remove the release and its venv, then
the state and the game as chosen. The router is not told: revoke the workstation on Access →
Machines.

## Before you start

1. **The router is v0.176.0 or newer.** Workstation enrollment and the one-active check came in
   that release.
2. **The game's clone settings** are set on Automation → Settings → Workspace:
   - `workspace.clone_url`: where the game is cloned from, e.g.
     `git@github.com:you/AnimalUprising.git` or an https URL.
   - `workspace.repo_key_secret` (private repos): the name of a secret in the game's group on
     Access → Secrets. It holds either an ssh **deploy key** (the private half; add the public half
     to the repo as a read/write deploy key) or an https **token**. The workstation gets it once,
     at enrollment, and stores it only for its own `foundry` user. The secret store must be
     unlocked.
   - `workspace.branch`: the work branch, as today.
3. **Add the workstation** on Access → Machines → **Add a workstation**:
   - a name, e.g. `ws-linux`;
   - the game;
   - the machine's static IP;
   - **"a Studio for main sprints here"**: on for a machine that will run main sprints. Linux has
     no native Studio, so it runs in the Studio slot container on the same machine, as a slot
     named `<name>-studio`. Give it the main checkout's TEST place, never LIVE.

   You get a one-time **enrollment code** and the exact commands to run.

## Install

### A Proxmox LXC, in one go

In the Proxmox **host** shell:

```bash
curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/v<router version>/install/create-workstation-lxc.sh
bash create-workstation-lxc.sh
```

It asks for the container id, IP, sizes, the router address and the code, then makes the LXC and
runs the workstation installer inside it. From v0.181.356 on it checks the router's release
number (a release number only) and the `workstation.sh` it downloads against the release's
`SHA256SUMS` before it makes the container, by the rule below. It is in `SHA256SUMS` itself
from v0.181.356 on: compare `sha256sum create-workstation-lxc.sh` with its line of
`https://github.com/Vipast82/foundry-router/releases/download/v<router version>/SHA256SUMS`
to check the copy you downloaded. A `workstation.sh` beside it is used, unchecked and with a
warning, only when it is a root-owned file (not a link) in root-owned folders no other account
can write (a sticky folder higher up is allowed); otherwise it is ignored and the release's copy is
downloaded and checked.
- **Sizes (D-L4):** 8 cores, 32 GB, 120 GB. With 16 GB, multiplayer playtests stay MANUAL.
- **The iGPU:** it can pass the iGPU in. That helps Studio's view and Blender's viewport; Cycles
  stays on the CPU.

### A Linux PC, or an LXC you made yourself

Debian 13 or Ubuntu 24.04. An LXC needs `nesting=1,keyctl=1` for the Studio container. As root:

```bash
apt-get update -qq && apt-get install -y -qq curl
curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/v<router version>/install/workstation.sh
bash workstation.sh --router http://<router>:11435
```

The router's own copy of the installer runs if this one differs from the router's release (it
fetches `install/workstation.sh` at the router's tag first and checks it against the release's
`SHA256SUMS`: a mismatch stops before anything changes). The `pins.env` that comes with it is
checked against the same file before that installer reads it.

From v0.181.300 on, every release publishes `SHA256SUMS`. If it cannot be read (network, rate
limit, a release still being built), the installer stops. Two ways past it:

- `FOUNDRY_SETUP_SHA256=<hex>` pins the installer's hash by hand (from v0.181.365 on, Foundry's own code
  still needs the signed `SHA256SUMS` after that);
- `FOUNDRY_ALLOW_UNVERIFIED=1` runs it unchecked, with a loud warning.

From v0.181.365 on, `SHA256SUMS` must also be signed by the release key (docs/RELEASE_SIGNING.md). The
check needs `ssh-keygen` from OpenSSH 8.1 or newer (`apt install openssh-client`; Windows 11 and Git for
Windows have it). A signature that does not verify always stops. An installer of v0.181.365 or later stops
at a router that runs an older release: upgrade the router first, or use that release's own installer
(RELEASE_SIGNING.md, "Going back").

An enrolment code works once, so the signature is checked before the code is used. After a stop there, run
the same command again later with the same code.

An installer before v0.181.365 at a router older than v0.181.300 finds no `SHA256SUMS`: a warning, and it
runs (`setup-host.sh` follows the same rule).

Foundry's own code comes from GitHub. From v0.181.363 on, when the router's release source is **Both**
(Fleet → Setup → Releases, [INSTALL_GIT_SERVER.md](INSTALL_GIT_SERVER.md) 7c), it is read from GitHub and
from the copy on the LAN git server, and the installer stops when the two differ. This needs the router's
https address: `--router https://<router>:11436 --fingerprint <SHA-256>`, or your DNS name with a trusted
certificate and no fingerprint ([INSTALL_ROUTER.md](INSTALL_ROUTER.md), section 6). A machine
enrolled over http uses GitHub only, until it is repaired once with that address. A repair with no
address uses the https address the machine knows, while that answers. When the client that runs here is
older than v0.181.363, run the installer once more after it has updated (it says so).

To move a workstation from a pinned address to your DNS name: `--repair --router https://foundry.example.com
--fingerprint none` (Windows: `-Repair -Router ... -Fingerprint none`). It forgets the fingerprint and changes the
address in the client's settings and in the projects' files.

`--tools-only` (image builds) installs git, Python and the tools and stops; it takes the
provisioner from `--source DIR`, the checkout the script is in, or `/opt/foundry-install/src`.

### What the installer does

1. **Packages:** git and Python (apt) and a `foundry` user; after enrolment and the clone, the
   tools from the release's `install/components.toml` (`foundry-client provision`: Node 22, Kilo
   and / or OpenCode, PowerShell 7, the Studio MCP server, luau-lsp, rokit and the game's tools,
   Blender 4.5 LTS, the slots' build), every download checked against its pinned SHA-256 and
   every npm package against the registry's integrity. `--components` picks them, as above.
   Everything lives under `/srv/foundry`:
   - `app/`: the Foundry release, also the deploy checkout;
   - `venv/`: Python for the client and coordinator;
   - `game/<id>/`: the game checkout (one per project);
   - `state/`: the coordinator's state;
   - `config/`: the media adapter's settings.
2. **Enrollment:** it trades the code for four keys of its own:
   - `<name>` (coordinator);
   - `<name>-kilo` (Kilo and the media adapter);
   - `<name>-relay` (the operator relay);
   - `<name>-opencode` (OpenCode, for a project whose coding client is OpenCode).

   They are stored in a mode-600 file of the `foundry` user (D-L5, `client.secret_store = file`),
   never printed. Revoking the workstation on Machines turns all of them off.
3. **Settings:** it clones the game and writes `client.toml`, the coordinator's `project.toml`
   (from the release's example with this machine's paths; a project with no example of its own
   starts from the generic template, `foundry_coordinator/projects/_template`), and a first
   `kilo.jsonc`. When another workstation holds the game's whole history, this clone takes all
   commits and today's files only, and git fetches an old file when it is opened; `--full-copy`
   (Windows: `-FullCopy`; in the setup wizard: "Copy the game's whole history") takes everything. Fleet names the machine with the full copy. That first `kilo.jsonc` holds the router's provider block, the implementer model and the
   media adapter. When the project's `[client] kind` is `opencode` (Automation → Settings →
   Client), it also writes `opencode.jsonc` (the coordinator's `agent-config`) and turns the
   OpenCode server on (`components.opencode`). Values the router holds still come from the router.
4. **Import:** with `--import FILE`, it brings over the work from the old workstation (below).
5. **A Studio here:** it runs the Studio slot installer (`setup-host.sh`) for `<name>-studio`. The
   build takes 20-40 minutes the first time. It then prints the VNC address for the one-time
   Studio sign-in.
6. **The service:** it installs the Foundry Client as a systemd service, which starts at boot with
   no sign-in. It then writes Kilo's role rules into `kilo.jsonc` and runs `doctor`. The unit
   starts the client again when it fails or ends with code 75, which is how **Restart client** and
   an update start the new client (v0.181.372). A machine on an older release gets these lines
   from its second update on: the first update to v0.181.372 runs the old client's update code.
   After that first one, check that the client runs (`systemctl --user status foundry-client` as
   the `foundry` user) and start it if it does not.

**What root runs** (v0.181.366). The checkout (`/srv/foundry/app`), its Python
(`/srv/foundry/venv`) and the installer's work folder belong to the `foundry` user, and the coding
agents run as that user. So the installer, as root, never runs a file from them, and writes in
that user's folders only as that user (no link there is followed as root).
- Root clones its own copy of the release into `/usr/local/lib/foundry-workstation/src` (root's
  only) and checks that its commit is the one the release's signed `SHA256SUMS` names. The
  machine-wide tools, their uninstall, the Studio slot installer and the `foundry-workstation`
  command come from that copy, on the system `python3`. The game's own tools are still installed
  as the `foundry` user.
- On a new install that copy is made before the code is used: when it cannot be made or checked,
  the installer stops and the code still works. On a repair or an update it is a warning, the
  steps from it are skipped, and the run ends with a `NOT DONE` line: run the installer again with
  `--repair` later (or `foundry-workstation repair`, once that is installed). The copy comes from
  GitHub only, so with **Both** in effect and GitHub down those steps are skipped.
- Root keeps its own record of the router this machine was enrolled with
  (`/usr/local/lib/foundry-workstation/router.env`). A repair, an update and a code for another
  project use it, not the address in the `foundry` user's `client.toml`. A machine installed
  before v0.181.366 has no record yet: a repair still runs with the client's address, but sends
  no code there and runs no Studio slot installer for it. Run the installer once with
  `--router` (and `--fingerprint` for https) to make the record.
- On a machine that has its `/srv/foundry` folder already, the installer does not hand over to
  a release before v0.181.366, and it never takes root's copy from one (their scripts run that
  user's files as root). A router that runs an older release stops it there: update the router
  first. A new machine still takes the router's older release, as before.
- `foundry-workstation status`, run as root, does not run the `foundry` user's Python when that
  user is gone.
- When the Studio slot installer did not run, the warning names its download line. Run that
  copy as root, not the one in `/srv/foundry/app`.

Useful afterwards (as root):

```bash
runuser -l foundry -c '/srv/foundry/venv/bin/python -m foundry_client status'
```

```bash
runuser -l foundry -c '/srv/foundry/venv/bin/python -m foundry_client doctor'
```

The client's settings page listens on 127.0.0.1:47811 of the workstation. Reach it with
`ssh -L 47811:127.0.0.1:47811 foundry@<ip>`, then open http://localhost:47811/.

**Blender:** asset sprints run Blender headless (`blender -b`). That needs no desktop. With
`blender.pool`, a `local` worker on this machine uses `/opt/blender/blender`, or
`blender.local_exe` if set. The asset library is not copied by the installer. Copy your
`C:\Roblox\AssetLibrary` to e.g. `/srv/foundry/AssetLibrary` (owned by `foundry`), then set
`blender.library` to it when this workstation becomes active.

## One command: `foundry-workstation` (v0.181.313)

Once installed, one command does every step on either system (`install/foundry-workstation.ps1`
on Windows, `install/foundry-workstation.sh` on Linux; the installer puts it on your PATH as
`<Root>\bin\foundry-workstation.cmd` or `/usr/local/bin/foundry-workstation`):

| Command | What it does |
|---|---|
| `foundry-workstation install` | a new workstation: the router address and a one-time code (Access → Machines → Add a workstation, with the system chosen there) |
| `foundry-workstation update` | the router's release and settings, the tools left as they are (no code) |
| `foundry-workstation repair` | everything checked again, tools included (no code) |
| `foundry-workstation status` | the Foundry Client, its components, the router, this machine against the recommended specs (the Client also measures it by itself, two minutes after its start and once a day; Fleet shows how old the reading is), and the platform check |
| `foundry-workstation uninstall` | the installer's uninstall, with its own questions (also `--uninstall`) |

Other options pass through to the installer unchanged (`-Router`, `--root`, `--components`,
`--install-anyway`, ...).

### A Linux workstation has no Studio

A Roblox game's main sprints run their Studio checks on a slot: the project's `[studio]
main_slot` (Add a workstation with **Studio** makes `<name>-studio` beside it). On a Linux
workstation the coordinator holds every main sprint with **needs a Studio** while `main_slot` is
empty, or names a slot that is not enabled yet. When the main Studio is a slot, the coordinator
also holds the workstation-only sprints (`[automation] workstation_only_sprints`: VFX timing,
owner playtests) with **needs a Windows Studio**: slots run at about 36 fps and have no real
screen. Each hold puts one item in the Inbox, and lifts by itself when its reason goes away.
Tracks bound to their own slots and Windows workstations with their own Studio are not held.

## Running it again: repair and upgrade (no code)

An enrolled workstation needs **no code**. Run the installer again and press Enter at the code
question (or pass `--repair`): it reads its settings from the router again with its own
coordinator key (`GET /v1/foundry/control/workstation-enrollment`) and

- keeps its keys, the Kilo and OpenCode server passwords, `project.toml`, `kilo.jsonc` and every
  `client.toml` value you changed (only unset or default values are filled in);
- upgrades Foundry to the router's release. While the client runs, the checkout is moved the
  client's own way (the same job as Client page → **Update**: at a gap in the work, the
  coordinator and the client restarted, rolled back on a failure), never by a checkout under a
  running coordinator. With the client stopped, the installer checks the tag out itself.

A **code** is only for a first install or a deliberate re-enrolment: **New code** on Access →
Machines (or `--reenrol` to be asked for one) makes fresh keys, and the installer then restarts
the running client (`systemctl --user restart foundry-client`) so nothing keeps a revoked key.

## Several projects on one workstation

1. On Access → Machines → **Add a workstation**, give the enrolled workstation's **name** and the
   other project. The machine row then lists both projects, and its code **adds** the project:
   the workstation's keys stay as they are and now cover both projects (the first project keeps
   working). **New code** stays the full re-enrolment, with fresh keys for every project.
2. Run the installer on that workstation with the code. It clones the second game into
   `/srv/foundry/game/<id>`, writes its `project.toml` and `kilo.jsonc` (and `opencode.jsonc` when
   that project uses OpenCode), and adds it to `client.toml`:

   ```toml
   [workspace]                       # the default project: as before
   project = "animaluprising"
   game = "/srv/foundry/game/animaluprising"

   [workspace.projects.animaluprising]
   game = "/srv/foundry/game/animaluprising"
   kilo_config = "/srv/foundry/game/animaluprising/kilo.jsonc"

   [workspace.projects.othergame]
   game = "/srv/foundry/game/othergame"
   kilo_config = "/srv/foundry/game/othergame/kilo.jsonc"
   ```

   An older `client.toml` without `[workspace.projects]` reads exactly as before.
3. Each project still has one active workstation (Make active on Machines, per project).

## A Windows workstation from a terminal

The GUI installer above is the easy way. The same from PowerShell, **as yourself** (not "Run as
administrator": the machine-wide steps ask once; per-user tools and the keys must land in your
own profile). Access → Machines shows this line with the router's address (choose system: Windows
when adding the workstation):

```powershell
irm https://raw.githubusercontent.com/Vipast82/foundry-router/v<router version>/install/workstation.ps1 -OutFile workstation.ps1
powershell -ExecutionPolicy Bypass -File workstation.ps1 -Router http://<router>:11435
```

- An https router: `-Router https://<router>:11436 -Fingerprint <SHA-256 from Access → Secrets → Transport>`,
  or `-Router https://foundry.example.com` alone when your DNS name has a trusted certificate.
- It installs Git and Python 3.12 with winget when missing (at `install\pins.env`'s versions),
  then the same Python steps as on Linux (`workstation apply` / `profile`) under `C:\Foundry`
  (`-Root`), then the tools with `foundry-client provision` (`-Components`, as above). Keys go to
  Windows Credential Manager (`-SecretStore`).
- The router's own copy of the script runs when this one differs. It and its `pins.env` are
  checked against the release's `SHA256SUMS` first, the same rule as on Linux: a mismatch stops.
  From v0.181.300, an unreadable `SHA256SUMS` stops too, unless `FOUNDRY_SETUP_SHA256` or
  `FOUNDRY_ALLOW_UNVERIFIED=1` is set. From v0.181.365 it must be signed, as on Linux.
- Foundry's own code: from GitHub, or from both sources when the router says so, as on Linux.
- `-Import FILE` brings over an export; `-AtBoot` starts the client at boot (Task Scheduler; Windows
  asks for the account's password itself) instead of at sign-in.
- It ends with `apply-kilo-config` (once the client answers) and `doctor`. Run again without a
  code to repair / upgrade, as on Linux (`-Repair`, `-Reenrol`, `-Project`); `-Uninstall` above.

## Moving the work over (Export / Import)

On the **old** workstation:
1. Wait until no sprint session is running.
2. Stop the coordinator: Foundry Client → Status → Coordinator → Stop.
3. Commit or stash any change in the game checkout and in each track worktree. The export refuses
   uncommitted changes to tracked files and lists them.
4. Export (Windows):
   ```powershell
   py -3 -m foundry_client workstation export --out C:\Users\<you>\move.fwx
   ```
   It asks for a passphrase of 12+ characters. The file holds:
   - the coordinator's state (its database, settings cache, build journal, evidence, prep patches);
   - the local `project.toml`;
   - every `kilo.jsonc`;
   - a git bundle of the commits that are only on this PC, with every local branch's tip, so track
     branches travel even if never pushed.

   It holds no keys and no logs.
5. **The old PC steps down.** The export switches its coordinator off in `client.toml` and hands
   the game over on the router. Pass `--keep-active` to do neither (for a test run).

On the **new** workstation, after the install:

```bash
pct push <ctid> move.fwx /root/move.fwx      # from the Proxmox host, for an LXC
bash /root/workstation.sh --import-only /root/move.fwx
```

That stops the client, imports, and starts it again. Import:
- restores the state;
- rewrites the old paths to `/srv/foundry/...`, including inside the state database and JSON
  files;
- recreates the branches and the track worktrees;
- turns off the MCP servers in `kilo.jsonc` that only run on Windows, and lists them.

The Studio MCP servers come back once main sprints use the slot: set
Automation → Settings → `studio.main_slot` = `<name>-studio`.

`--import FILE` on a fresh install does the same in one run.

Then on Access → Machines → **Which workstation runs each game**:
- If the export handed the game over, the new workstation took it at its first check-in.
- Otherwise press **Make active** for it. The old one goes on standby within a minute.

## Moving back

The same in the other direction:
1. Export on the Linux workstation:
   ```bash
   runuser -l foundry -c '/srv/foundry/venv/bin/python -m foundry_client workstation export --out /tmp/move.fwx'
   ```
2. On the Windows PC: `py -3 -m foundry_client workstation import move.fwx --root C:/Roblox/ws`.
3. Point the client's Settings back at its folders.
4. Switch the coordinator on, and press Make active.

Keep the Windows PC as a standby workstation until the Linux one has run a week of sprints (D-L6).

## When something is off

- **"standby" on Machines for the workstation you want:** press Make active for it. The check is
  `workspace.single_workstation`, on by default. It fails open: an old router or one that can't be
  reached never stops sprints.
- **Enrollment says "this code is for a Studio slot":** the code came from "Add a Studio slot". Use
  "Add a workstation" instead.
- **The clone fails:** check `workspace.clone_url`. For a private repo, set
  `workspace.repo_key_secret`, make sure the secret store is unlocked, then run the installer again
  (no code needed: a repair with the game folder missing asks the router for the repo key once
  more).
- **`apply-kilo-config` failed:** run it as `foundry` once the client is up:
  ```bash
  /srv/foundry/venv/bin/python -m foundry_client apply-kilo-config
  ```
